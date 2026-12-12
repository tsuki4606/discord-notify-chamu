#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Discord通知Bot（試作品） - YouTube / Twitch / X → Discord Webhook

使い方:
  python3 bot.py --once          # 1回だけチェック（初回は「既読化」だけして通知しない）
  python3 bot.py --once --post   # 新着があれば実際に投稿する
  python3 bot.py                 # 常駐モード（間隔は下の INTERVALS）

Discordへの投稿先:
  環境変数 DISCORD_WEBHOOK_URL があればそこへ投稿。
  なければドライラン（投稿内容を画面に出すだけ）。

Twitch:
  環境変数 TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET があれば公式APIを使う。
  なければ DecAPI（ログイン・キー不要の公開サービス）で配信中かどうかだけ確認する。
  どちらも配信開始の検出用で、配信タイトルも付ける。

X:
  FxTwitter のプロフィールRSS（ログイン不要）を使う。
  404 が続くアカウントは creators.json の x_fallback を見て
  「この人は別担当（Martine等）」として扱い、エラーにしない。
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CREATORS_FILE = os.path.join(BASE, "creators.json")
STATE_FILE = os.path.join(BASE, "state.json")


def load_dotenv():
    """同じフォルダの .env があれば読み込む（KEY=VALUE 形式・標準機能のみ）。"""
    path = os.path.join(BASE, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


load_dotenv()

# チェック間隔（秒）: 常駐モード用
INTERVALS = {"youtube": 900, "twitch": 300, "x": 600}
# Xフィードが404のとき、異常扱いにするまでの連続失敗回数
X_FAIL_THRESHOLD = 3

UA = {"User-Agent": "discord-notify-bot/0.1 (prototype)"}

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


def http_get(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_post_json(url, payload, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={**UA, "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


# ---------- 状態管理（既読ID） ----------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {"seen": {}, "x_fail_counts": {}, "twitch_live": {}, "yt_channel_ids": {}}
    state.setdefault("yt_live_watch", {})
    state.setdefault("tracked", {})
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------- Discord投稿 ----------

class Poster:
    """投稿先は人ごとに切り替える。
    creators.json の webhook_env で指定した環境変数（.envの行）があればその人の専用Webhookへ、
    なければ共通の DISCORD_WEBHOOK_URL へ投稿する。どちらも無ければドライラン。
    URL自体は画面に一切出さない（出すのは環境変数名だけ）。"""

    @staticmethod
    def valid_webhook(url):
        # 見本のプレースホルダ（「ここに〜を貼る」等）や貼り間違いを
        # 投稿先として扱わない。DiscordのWebhook URLの形だけ有効にする。
        if not url:
            return None
        url = url.strip()
        if re.match(r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+", url):
            return url
        return None

    @classmethod
    def valid_webhooks(cls, value):
        # カンマ区切りで複数書けば、複数のサーバーへ同じ通知を送る。
        urls = []
        for part in (value or "").split(","):
            url = cls.valid_webhook(part)
            if url and url not in urls:
                urls.append(url)
        return urls

    def __init__(self, dry_run):
        self.force_dry = dry_run
        self.default_webhooks = self.valid_webhooks(os.environ.get("DISCORD_WEBHOOK_URL"))
        if not self.default_webhooks:
            print("[poster] DISCORD_WEBHOOK_URL 未設定（人ごとの専用Webhookがあればそちらは有効）")

    def webhooks_for(self, creator, platform=None):
        # 優先順位: 人×プラットフォーム専用 → 人専用 → 共通
        if creator and creator.get("webhook_env"):
            base = creator["webhook_env"]
            if platform:
                key = f"{base}_{platform.upper()}"
                urls = self.valid_webhooks(os.environ.get(key))
                if urls:
                    return urls, key
            urls = self.valid_webhooks(os.environ.get(base))
            if urls:
                return urls, base
        return self.default_webhooks, "DISCORD_WEBHOOK_URL（共通）"

    def post(self, text, creator=None, platform=None):
        urls, label = self.webhooks_for(creator, platform)
        if self.force_dry:
            who = f" → 投稿先: {label}（{len(urls)}件）" if creator else ""
            print(f"[dry-run]{who}\n{text}\n---")
            return True
        if not urls:
            # 投稿先がまだ無い（Webhook未登録・見本のまま等）ときは
            # 既読にせず保留する。後からWebhookを登録すれば、
            # その間に来た新着も次回にまとめて届く。
            print(f"[poster] 投稿先未設定のため保留（{label}）: {text.splitlines()[0][:60]}")
            return False
        ok = True
        for url in urls:
            try:
                http_post_json(url, {"content": text})
                print(f"[poster] 投稿した（{label}）: {text.splitlines()[0][:60]}")
            except Exception as e:
                print(f"[poster] 投稿失敗（{label}）: {e}")
                ok = False
        return ok


# ---------- YouTube ----------

def resolve_channel_id(creator, state):
    """ハンドルからチャンネルID(UC〜)を解決する。結果はstateにキャッシュ。"""
    handle = creator.get("youtube_handle")
    if not handle:
        return None
    if creator.get("youtube_channel_id"):
        return creator["youtube_channel_id"]
    if handle in state["yt_channel_ids"]:
        return state["yt_channel_ids"][handle]
    try:
        html = http_get(f"https://www.youtube.com/{handle}").decode("utf-8", "ignore")
        # ページ内の最初の channelId は他チャンネルのものが混ざるため、
        # そのチャンネル自身を指す canonical リンクから取る
        m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', html)
        if m:
            state["yt_channel_ids"][handle] = m.group(1)
            return m.group(1)
    except Exception as e:
        print(f"[youtube] {creator['name']}: チャンネルID解決に失敗 ({e})")
    return None



# ---------- 削除検知（YouTube / X） ----------
# フィードに載っている間だけ内容を覚えておき、消えたら個別に確認する。
# 誤報防止のため、2回連続で「消えている」と確認できたときだけ通知する。

TRACK_DAYS = 14          # 削除を見守る期間（日）
VERIFY_CAP = 5           # 1回のチェックで個別確認する上限（人・プラットフォームごと）


def track_items(state, key, items):
    """items: [(id, 内容テキスト, リンク)] を削除検知用に覚える。"""
    tracked = state.setdefault("tracked", {}).setdefault(key, {})
    now_iso = datetime.now(timezone.utc).isoformat()
    for item_id, text, link in items:
        if item_id not in tracked:
            tracked[item_id] = {"text": (text or "")[:300], "link": link,
                                "first_seen": now_iso}
        else:
            tracked[item_id].pop("missing_since", None)
    # 覚えすぎ防止: フィードに無い古いものから落とす（フィード内のものを落とすと
    # 次回「初見」として覚え直してしまうため）
    if len(tracked) > 150:
        current = {i for i, _t, _l in items}
        for old in sorted(tracked, key=lambda i: tracked[i]["first_seen"]):
            if len(tracked) <= 150:
                break
            if old not in current:
                del tracked[old]
    return tracked


def yt_is_gone(vid):
    """True=削除/非公開, False=存在する, None=不明"""
    try:
        html = http_get(f"https://www.youtube.com/watch?v={vid}").decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return True if e.code == 404 else None
    except Exception:
        return None
    if "This video is unavailable" in html or '"playabilityStatus":{"status":"ERROR"' in html:
        return True
    if f'"videoId":"{vid}"' in html:
        return False
    return None


def x_is_gone(handle, post_id):
    """True=削除/非公開, False=存在する, None=不明"""
    if not post_id or not str(post_id).isdigit():
        return None
    try:
        raw = http_get(f"https://api.fxtwitter.com/{handle}/status/{post_id}")
    except urllib.error.HTTPError as e:
        return True if e.code == 404 else None
    except Exception:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return True  # 存在しないポストはJSONでなくHTMLが返る（実測）
    if data.get("code") == 200 and data.get("tweet"):
        return False
    return True


def check_deletions(creator, state, poster, key, current_ids, platform, verify):
    tracked = state.setdefault("tracked", {}).setdefault(key, {})
    now = datetime.now(timezone.utc)
    confirmed = []
    verified = 0
    for item_id, info in list(tracked.items()):
        if item_id in current_ids:
            continue
        try:
            age_days = (now - datetime.fromisoformat(info["first_seen"])).days
        except Exception:
            age_days = 0
        if age_days > TRACK_DAYS:
            del tracked[item_id]
            continue
        if info.get("out_of_feed"):
            continue
        if verified >= VERIFY_CAP:
            continue
        verified += 1
        gone = verify(item_id)
        if gone is True:
            if "missing_since" in info:
                confirmed.append((item_id, info))
            else:
                info["missing_since"] = now.isoformat()
        elif gone is False:
            # 消えてはいない（フィードの表示枠から外れただけ）
            info.pop("missing_since", None)
            info["out_of_feed"] = True
    label = "動画/配信" if platform == "youtube" else "ポスト"
    posted = 0
    if len(confirmed) <= 3:
        for item_id, info in confirmed:
            if poster.post(
                f"🗑️ **{creator['name']}** の{label}が削除（または非公開）になりました\n"
                f"「{info['text']}」\n{info['link']}", creator, platform):
                del tracked[item_id]
                posted += 1
            # 投稿失敗時は覚えたままにして次回再試行する
    elif confirmed:
        lines = "\n".join(f"・「{info['text'][:80]}」 {info['link']}"
                          for _id, info in confirmed[:10])
        if poster.post(
            f"🗑️ **{creator['name']}** の{label}が{len(confirmed)}件、削除（または非公開）になりました\n{lines}",
            creator, platform):
            for item_id, _info in confirmed:
                tracked.pop(item_id, None)
            posted = len(confirmed)
    return posted


def fetch_yt_status(vid):
    """動画ページから配信状態を読む。失敗したら None（通常動画として扱う）。"""
    try:
        html = http_get(f"https://www.youtube.com/watch?v={vid}").decode("utf-8", "ignore")
    except Exception:
        return None
    def flag(name):
        return f'"{name}":true' in html
    def ts(name):
        m = re.search(rf'"{name}":"([^"]+)"', html)
        return m.group(1) if m else None
    return {
        "is_live_content": flag("isLiveContent"),
        "is_upcoming": flag("isUpcoming"),
        "is_live_now": flag("isLiveNow") or flag("isLive"),
        "start_ts": ts("startTimestamp"),
        "end_ts": ts("endTimestamp"),
    }


def fmt_jst(iso):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        from datetime import timedelta
        return (dt + timedelta(hours=9)).strftime("%m/%d %H:%M")
    except Exception:
        return iso


def process_yt_watch(creator, state, poster):
    """予約枠を見守り、配信が始まったら通知する。"""
    watch = state.setdefault("yt_live_watch", {})
    now = datetime.now(timezone.utc)
    started = 0
    for vid in [v for v, w in watch.items() if w.get("creator") == creator["name"]]:
        w = watch[vid]
        try:
            since = datetime.fromisoformat(w["since"])
        except Exception:
            since = now
        if (now - since).days >= 14:
            del watch[vid]  # 2週間始まらなければ中止された枠として忘れる
            continue
        status = fetch_yt_status(vid)
        if status is None:
            continue  # 取得失敗は次回に回す
        if w.get("live"):
            # 開始通知済み → 終了を見守る
            if status["end_ts"] or (not status["is_live_now"] and not status["is_upcoming"]):
                if poster.post(f"⚪ **{creator['name']}** の配信が終わりました\n{w['title']}\n{w['link']}",
                            creator, "youtube"):
                    del watch[vid]
                    started += 1
            continue
        if status["is_live_now"] and not status["is_upcoming"]:
            if poster.post(f"🔴 **{creator['name']}** の配信が始まりました\n{w['title']}\n{w['link']}",
                        creator, "youtube"):
                w["live"] = True  # 終了通知のため見守りを続ける
                started += 1
        elif status["end_ts"]:
            # チェックの合間に始まって終わっていた場合も1回だけ知らせる
            try:
                ended = datetime.fromisoformat(status["end_ts"].replace("Z", "+00:00"))
                recent = (now - ended).total_seconds() < 12 * 3600
            except Exception:
                recent = False
            if recent:
                if poster.post(f"🔴 **{creator['name']}** の配信が始まっていました（すでに終了している可能性があります）\n{w['title']}\n{w['link']}",
                            creator, "youtube"):
                    started += 1
                    del watch[vid]
                # 投稿失敗時は見守りを残して次回再試行する
            else:
                del watch[vid]
    return started


def check_youtube(creator, state, poster, first_run):
    cid = resolve_channel_id(creator, state)
    if not cid:
        return "skip"
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
    try:
        raw = http_get(url)
    except Exception as e:
        print(f"[youtube] {creator['name']}: フィード取得失敗 ({e})")
        return "error"
    try:
        root = ET.fromstring(raw)
    except Exception as e:
        print(f"[youtube] {creator['name']}: フィード解析失敗 ({e})")
        return "error"
    key = f"youtube:{cid}"
    if key not in state["seen"]:
        first_run = True  # このチャンネルは初見 → 既読化のみ（過去分を流さない）
    seen = set(state["seen"].get(key, []))
    new_items = []
    feed_items = []
    for entry in root.findall("atom:entry", NS):
        vid_el = entry.find("yt:videoId", NS)
        title_el = entry.find("atom:title", NS)
        link_el = entry.find("atom:link", NS)
        if vid_el is None:
            continue
        vid = vid_el.text
        title = title_el.text if title_el is not None else ""
        link = link_el.get("href") if link_el is not None else ""
        feed_items.append((vid, title, link))
        if vid not in seen:
            new_items.append((vid, title, link))
        seen.add(vid)
    track_items(state, key, feed_items)
    state["seen"][key] = sorted(seen)[-200:]
    watch = state.setdefault("yt_live_watch", {})
    now_iso = datetime.now(timezone.utc).isoformat()
    if first_run:
        # 既読化だけするが、直近の予約枠は開始通知のために見守りへ入れる
        for vid, title, link in new_items[:5]:
            status = fetch_yt_status(vid)
            if status and status["is_upcoming"] and not status["is_live_now"]:
                watch[vid] = {"creator": creator["name"], "title": title,
                              "link": link, "since": now_iso}
        return f"baseline({len(new_items)}件を既読化)"
    for vid, title, link in reversed(new_items):
        status = fetch_yt_status(vid)
        if status and status["is_upcoming"] and not status["is_live_now"]:
            when = f"（開始予定 {fmt_jst(status['start_ts'])}）" if status["start_ts"] else ""
            ok = poster.post(f"📅 **{creator['name']}** の配信予約枠が作られました{when}\n{title}\n{link}",
                        creator, "youtube")
            watch[vid] = {"creator": creator["name"], "title": title,
                          "link": link, "since": now_iso}
        elif status and status["is_live_now"] and not status["is_upcoming"]:
            ok = poster.post(f"🔴 **{creator['name']}** の配信が始まりました\n{title}\n{link}",
                        creator, "youtube")
            if ok:
                watch[vid] = {"creator": creator["name"], "title": title,
                              "link": link, "since": now_iso, "live": True}
        else:
            ok = poster.post(f"📺 **{creator['name']}** が新しい動画/配信を投稿しました\n{title}\n{link}",
                        creator, "youtube")
        if not ok:
            seen.discard(vid)  # 投稿失敗分は既読にせず次回再試行する
    state["seen"][key] = sorted(seen)[-200:]
    # 誤判定などで見守りから外れた予約枠も、フィードにある間は見守りへ戻す
    for vid, title, link in feed_items[:5]:
        if vid not in watch:
            status = fetch_yt_status(vid)
            if status and status["is_upcoming"]:
                watch[vid] = {"creator": creator["name"], "title": title,
                              "link": link, "since": now_iso}
    started = process_yt_watch(creator, state, poster)
    deleted = check_deletions(creator, state, poster, key,
                              {vid for vid, _t, _l in feed_items}, "youtube", yt_is_gone)
    note = ""
    if started:
        note += f"・配信開始{started}件"
    if deleted:
        note += f"・削除{deleted}件"
    return f"ok(新着{len(new_items)}件{note})"


# ---------- X (FxTwitter RSS) ----------

def check_x(creator, state, poster, first_run):
    handle = creator.get("x_handle")
    if not handle:
        return "skip"
    url = f"https://fxtwitter.com/{handle}/feed.xml"
    try:
        raw = http_get(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            cnt = state["x_fail_counts"].get(handle, 0) + 1
            state["x_fail_counts"][handle] = cnt
            if f"x:{handle}" in state["seen"]:
                # 一度でも取れたことがある人: 一時的な失敗として次回再試行
                return "404（一時的な取得失敗・次回再試行）"
            if creator.get("x_fallback"):
                return f"fallback({creator['x_fallback']}担当として扱う)"
            if cnt >= X_FAIL_THRESHOLD:
                return f"404が{cnt}回連続（要確認）"
            return f"404({cnt}回目・再試行待ち)"
        print(f"[x] {creator['name']}: HTTP {e.code}")
        return "error"
    except Exception as e:
        print(f"[x] {creator['name']}: 取得失敗 ({e})")
        return "error"
    state["x_fail_counts"][handle] = 0
    try:
        root = ET.fromstring(raw)
    except Exception as e:
        print(f"[x] {creator['name']}: フィード解析失敗 ({e})")
        return "error"
    channel = root.find("channel")
    if channel is None:
        print(f"[x] {creator['name']}: フィード形式が想定と違う")
        return "error"
    key = f"x:{handle}"
    if key not in state["seen"]:
        first_run = True  # このアカウントは初見 → 既読化のみ
    seen = set(state["seen"].get(key, []))
    new_items = []
    feed_items = []
    for item in channel.findall("item"):
        guid_el = item.find("guid")
        title_el = item.find("title")
        link_el = item.find("link")
        if guid_el is None:
            continue
        guid = guid_el.text
        title = title_el.text if title_el is not None else ""
        link = link_el.text if link_el is not None else ""
        m = re.search(r"status/(\d+)", link or guid or "")
        feed_items.append((m.group(1) if m else guid, title, link))
        if guid not in seen:
            new_items.append((guid, title, link))
        seen.add(guid)
    track_items(state, key, feed_items)
    state["seen"][key] = sorted(seen)[-300:]
    if first_run:
        return f"baseline({len(new_items)}件を既読化)"
    for guid, title, link in reversed(new_items):
        text = (title or "").strip()
        if len(text) > 180:
            text = text[:180] + "…"
        if not poster.post(f"𝕏 **{creator['name']}** がポストしました\n{text}\n{link}", creator, "x"):
            seen.discard(guid)  # 投稿失敗分は既読にせず次回再試行する
    state["seen"][key] = sorted(seen)[-300:]
    deleted = check_deletions(creator, state, poster, key,
                              {pid for pid, _t, _l in feed_items}, "x",
                              lambda pid: x_is_gone(handle, pid))
    return f"ok(新着{len(new_items)}件" + (f"・削除{deleted}件" if deleted else "") + ")"


# ---------- Twitch ----------

_twitch_token = {"value": None, "expires": 0}

def twitch_token():
    cid = os.environ.get("TWITCH_CLIENT_ID")
    secret = os.environ.get("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        return None
    if _twitch_token["value"] and time.time() < _twitch_token["expires"]:
        return _twitch_token["value"]
    data = (f"client_id={cid}&client_secret={secret}&grant_type=client_credentials").encode()
    req = urllib.request.Request("https://id.twitch.tv/oauth2/token", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        j = json.load(r)
    _twitch_token["value"] = j["access_token"]
    _twitch_token["expires"] = time.time() + j.get("expires_in", 3600) - 60
    return _twitch_token["value"]


def twitch_live_keyless(login):
    """DecAPIで配信中かどうかだけ確認する（ログイン・キー不要）。
    オフライン時は offline_msg の文字列がそのまま返る。
    配信中は配信時間（例: '1 hour, 2 minutes'）が返る。
    判定できない応答は例外にして、前回の状態を保ったまま次回再試行する。"""
    q = urllib.parse.urlencode({"channel": login, "offline_msg": "__OFFLINE__"})
    text = http_get(f"https://decapi.me/twitch/uptime?{q}").decode("utf-8", "replace").strip()
    if text == "__OFFLINE__":
        return False, ""
    low = text.lower()
    if not text or "error" in low or "not found" in low or "offline" in low:
        raise ValueError(f"判定できない応答: {text[:80]!r}")
    return True, text


def twitch_title_keyless(login):
    """DecAPIで配信タイトルを取得する（キー不要）。失敗したら空文字。"""
    try:
        text = http_get(f"https://decapi.me/twitch/title/{urllib.parse.quote(login)}").decode(
            "utf-8", "replace").strip()
    except Exception:
        return ""
    low = text.lower()
    if not text or "error" in low or "not found" in low:
        return ""
    return text[:200]


def check_twitch(creator, state, poster, first_run):
    login = creator.get("twitch")
    if not login:
        return "skip"
    title = ""
    try:
        token = twitch_token()
    except Exception as e:
        print(f"[twitch] {creator['name']}: 認証失敗 ({e})")
        return "error"
    if token:
        cid = os.environ["TWITCH_CLIENT_ID"]
        try:
            raw = http_get(f"https://api.twitch.tv/helix/streams?user_login={login}",
                           headers={"Client-Id": cid, "Authorization": f"Bearer {token}"})
        except Exception as e:
            print(f"[twitch] {creator['name']}: 取得失敗 ({e})")
            return "error"
        data = json.loads(raw).get("data", [])
        is_live = len(data) > 0
        if is_live:
            title = data[0].get("title", "")
    else:
        # キーが無ければキー不要の方法で確認する（二段階認証・アプリ登録不要）
        try:
            is_live, _uptime = twitch_live_keyless(login)
        except Exception as e:
            print(f"[twitch] {creator['name']}: 取得失敗 ({e})")
            return "error"
        if is_live:
            title = twitch_title_keyless(login)
    key = f"twitch:{login}"
    state.setdefault("twitch_live", {})
    titles = state.setdefault("twitch_title", {})
    was_live = state["twitch_live"].get(key, False)
    state["twitch_live"][key] = is_live
    if is_live and title:
        titles[key] = title
    if is_live and not was_live and not first_run:
        body = f"🔴 **{creator['name']}** がTwitchで配信開始しました\n"
        if title:
            body += f"{title}\n"
        body += f"https://www.twitch.tv/{login}"
        if poster.post(body, creator, "twitch"):
            return "ok(配信開始を通知)"
        state["twitch_live"][key] = False  # 投稿失敗分は次回再試行する
        return "error(投稿失敗・次回再試行)"
    if was_live and not is_live and not first_run:
        body = f"⚪ **{creator['name']}** のTwitch配信が終わりました\n"
        if titles.get(key):
            body += f"{titles[key]}\n"
        body += f"https://www.twitch.tv/{login}"
        if poster.post(body, creator, "twitch"):
            titles.pop(key, None)
            return "ok(配信終了を通知)"
        state["twitch_live"][key] = True  # 投稿失敗分は次回再試行する
        return "error(投稿失敗・次回再試行)"
    return "ok(配信中)" if is_live else "ok(オフライン)"


# ---------- メイン ----------

def run_once(post_enabled):
    with open(CREATORS_FILE, encoding="utf-8") as f:
        creators = json.load(f)["creators"]
    state = load_state()
    first_run = not os.path.exists(STATE_FILE)
    poster = Poster(dry_run=not post_enabled)
    print(f"=== チェック開始 {datetime.now(timezone.utc).isoformat()} "
          f"({'初回: 既読化のみ' if first_run else '通常'}) ===")
    results = []
    for c in creators:
        def safe(fn, label):
            try:
                return fn(c, state, poster, first_run)
            except Exception as e:
                print(f"[{label}] {c['name']}: 想定外のエラー ({e})。他は続行する")
                return "error"
        yt = safe(check_youtube, "youtube")
        tw = safe(check_twitch, "twitch")
        x = safe(check_x, "x")
        results.append((c["name"], yt, tw, x))
        print(f"- {c['name']}: YouTube={yt} / Twitch={tw} / X={x}")
    save_state(state)
    print("=== 終了（state.json 更新） ===")
    return results


def test_latest(creator, platform):
    """過去の最新ポスト/動画を、本番と同じ通知文でテスト送信する。"""
    poster = Poster(dry_run=False)
    if platform == "x":
        handle = creator.get("x_handle")
        if not handle:
            print("Xアカウントが登録されていません")
            return
        try:
            raw = http_get(f"https://fxtwitter.com/{handle}/feed.xml")
        except Exception as e:
            print(f"Xの取得に失敗しました（{e}）。少し待って再実行してください")
            return
        root = ET.fromstring(raw)
        item = root.find("channel/item")
        if item is None:
            print("ポストが見つかりませんでした")
            return
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        text = title.strip()
        if len(text) > 180:
            text = text[:180] + "…"
        poster.post(f"【テスト】𝕏 **{creator['name']}** がポストしました\n{text}\n{link}",
                    creator, "x")
    elif platform == "youtube":
        state = load_state()
        cid = resolve_channel_id(creator, state)
        if not cid:
            print("YouTubeチャンネルが見つかりませんでした")
            return
        try:
            raw = http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
        except Exception as e:
            print(f"YouTubeの取得に失敗しました（{e}）。少し待って再実行してください")
            return
        root = ET.fromstring(raw)
        entry = root.find("atom:entry", NS)
        if entry is None:
            print("動画が見つかりませんでした")
            return
        title = entry.findtext("atom:title", default="", namespaces=NS)
        link_el = entry.find("atom:link", NS)
        link = link_el.get("href") if link_el is not None else ""
        poster.post(f"【テスト】📺 **{creator['name']}** が新しい動画/配信を投稿しました\n{title}\n{link}",
                    creator, "youtube")
    else:
        print("--platform x か --platform youtube を指定してください")



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="1回だけチェックして終了")
    ap.add_argument("--post", action="store_true", help="実際にDiscordへ投稿する（Webhook設定時）")
    ap.add_argument("--test-post", metavar="名前",
                    help="指定した人の投稿先へテスト投稿を1件送る（人ごとのWebhook確認用）")
    ap.add_argument("--test-latest", metavar="名前",
                    help="過去の最新ポスト/動画を本番と同じ通知文でテスト送信する（--platform必須）")
    ap.add_argument("--platform", choices=["youtube", "twitch", "x"],
                    help="--test-post と一緒に使う: そのプラットフォーム専用の投稿先へ送る")
    args = ap.parse_args()
    if args.test_latest:
        with open(CREATORS_FILE, encoding="utf-8") as f:
            creators = json.load(f)["creators"]
        target = next((c for c in creators if c["name"] == args.test_latest), None)
        if not target:
            print(f"「{args.test_latest}」という名前の登録がありません")
            return
        test_latest(target, args.platform)
        return
    if args.test_post:
        with open(CREATORS_FILE, encoding="utf-8") as f:
            creators = json.load(f)["creators"]
        target = next((c for c in creators if c["name"] == args.test_post), None)
        if not target:
            print(f"「{args.test_post}」という名前の登録がありません")
            print("登録済み:", "、".join(c["name"] for c in creators))
            return
        poster = Poster(dry_run=False)
        plat_label = f"・{args.platform}" if args.platform else ""
        poster.post(f"✅ テスト投稿です（{target['name']}{plat_label} 用の通知チャンネルの確認）",
                    target, args.platform)
        return
    if args.once:
        run_once(post_enabled=args.post)
        return
    print("常駐モード開始（Ctrl+Cで終了）")
    last = {"youtube": 0, "twitch": 0, "x": 0}
    while True:
        # 簡易スケジューラ: 毎分起きて、間隔が来たものだけ実行する形は
        # 試作品では単純化し、全チェックを最短間隔(5分)で回す
        run_once(post_enabled=True)
        time.sleep(INTERVALS["twitch"])


if __name__ == "__main__":
    main()
