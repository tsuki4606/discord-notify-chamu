#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
監視する人を1人追加するヘルパー。

使い方（対話モード）:
  python3 add_creator.py
  → 名前・YouTube・X・Twitch を聞かれるので、あるものだけ答える（空Enterでスキップ）

使い方（1行モード）:
  python3 add_creator.py "名前" --youtube @handle --x x_handle --twitch twitch_login

追加した人は次回の bot.py 実行から対象になる。
追加した人の初回チェックは「既読化のみ」なので、過去分が一気に流れることはない。
"""

import argparse
import json
import os
import shutil
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(BASE, "creators.json")


def norm_x(h):
    if not h:
        return None
    return h.strip().lstrip("@")


def norm_yt(h):
    if not h:
        return None
    h = h.strip()
    return h if h.startswith("@") else "@" + h


def norm_twitch(h):
    if not h:
        return None
    return h.strip().lower()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name", nargs="?", help="名前")
    ap.add_argument("--youtube", help="YouTubeハンドル（@〜）")
    ap.add_argument("--x", dest="x", help="Xハンドル（@なしでも可）")
    ap.add_argument("--twitch", help="Twitchユーザー名")
    args = ap.parse_args()

    name = args.name
    yt, x, tw = args.youtube, args.x, args.twitch
    if not name:
        print("追加する人を入力してください（空Enter・分からない項目は空Enterでスキップ）")
        name = input("名前: ").strip()
        if not name:
            print("名前が空なので中止しました")
            return
        yt = input("YouTubeハンドル（@〜、なければ空Enter）: ").strip() or None
        x = input("Xハンドル（@〜、なければ空Enter）: ").strip() or None
        tw = input("Twitchユーザー名（なければ空Enter）: ").strip() or None

    import re
    slug_base = norm_x(x) or norm_yt(yt) or name
    slug = "WEBHOOK_" + re.sub(r"[^A-Za-z0-9]+", "_", slug_base).strip("_").upper()
    entry = {
        "name": name,
        "youtube_handle": norm_yt(yt),
        "youtube_channel_id": None,
        "twitch": norm_twitch(tw),
        "x_handle": norm_x(x),
        "webhook_env": slug,
    }
    if not any([entry["youtube_handle"], entry["twitch"], entry["x_handle"]]):
        print("YouTube / X / Twitch のどれも入っていません。中止しました")
        return

    with open(FILE, encoding="utf-8") as f:
        data = json.load(f)
    creators = data["creators"]
    for c in creators:
        if c["name"] == name:
            print(f"「{name}」は既に登録されています。中止しました")
            return
        if entry["x_handle"] and c.get("x_handle") == entry["x_handle"]:
            print(f"Xハンドル @{entry['x_handle']} は「{c['name']}」で登録済みです。中止しました")
            return
        if entry["youtube_handle"] and c.get("youtube_handle") == entry["youtube_handle"]:
            print(f"YouTube {entry['youtube_handle']} は「{c['name']}」で登録済みです。中止しました")
            return

    shutil.copy(FILE, FILE + ".bak")
    creators.append(entry)
    with open(FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    parts = []
    if entry["youtube_handle"]:
        parts.append(f"YouTube {entry['youtube_handle']}")
    if entry["x_handle"]:
        parts.append(f"X @{entry['x_handle']}")
    if entry["twitch"]:
        parts.append(f"Twitch {entry['twitch']}")
    print(f"追加しました: {name}（{' / '.join(parts)}） 合計 {len(creators)}人")
    print("次回の bot.py 実行から対象になります（初回は既読化のみ）")


if __name__ == "__main__":
    main()
