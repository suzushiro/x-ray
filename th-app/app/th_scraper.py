"""
Threads の取得テスト（v80-b1）。**手で動かすだけ。常駐しない。**

  docker compose run --rm th-scrape ユーザー名 --anon --diag   # まず様子を見る
  docker compose run --rm th-scrape ユーザー名 --diag          # ログインして様子を見る
  docker compose run --rm th-scrape ユーザー名                 # 保存する
  docker compose run --rm th-scrape ユーザー名 --media         # 画像と動画も保存
"""

import argparse
import fcntl
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import client
import net
import parse
import session
import store

MAX_TARGETS = 5         # テスト版の歯止め
JST = timezone(timedelta(hours=9))
LABEL = {"post": "投稿", "self": "続き", "reply": "返信", "repost": "リポスト",
         "context": "（返信先）"}


def show(items, posts):
    for i in items:
        p = posts[i["code"]]
        at = (datetime.fromtimestamp(i["at"], JST).strftime("%m/%d %H:%M")
              if i["at"] else "--/-- --:--")
        text = " ".join(p["text"].split())
        text = text[:36] + ("…" if len(text) > 36 else "")
        extra = "".join(f" [{k}{n}]" for k, n in Counter(
            {"image": "画像", "video": "動画"}[m["type"]] for m in p["media"]).items())
        if p["quote_code"]:
            extra += " [引用]"
        who = f"@{p['username']}: " if i["kind"] in ("repost", "context") else ""
        print(f"    {at} {LABEL[i['kind']]:　<5}{who}{text}{extra}")


def scrape(cl, conn, target, tabs, diag=False, media=False):
    """1アカウント分。失敗したタブの数を返す。Stop は呼び出し側まで上げる。"""
    print(f"\n== @{target} ==")
    user, bad = None, 0
    for tab in tabs:
        try:
            r = cl.tab(target, tab, user)
            user = r["user"]
            items, posts, other = parse.feed(r["groups"], target,
                                             (user or {}).get("pk", ""))
            mine = [i for i in items if i["kind"] != "context"]
            if diag:
                print(f"  [{tab}] 経路: {r['via']} / "
                      f"{json.dumps(r['diag'], ensure_ascii=False)}")
                print(f"    本人分: {dict(Counter(LABEL[i['kind']] for i in mine))}"
                      f" / 無関係で捨てたかたまり: {other}")
                show(items, posts)
                continue
            if user and user["private"] and not mine:
                raise client.ThreadsError("非公開アカウントです（フォローしていないと見えません）")
            if not mine and r["via"] == "page":
                # **0件を成功扱いしない。** 画面の形が変わっても同じ見た目になる
                raise client.ThreadsError(
                    "投稿が読めませんでした（" + json.dumps(
                        r["diag"], ensure_ascii=False) + "）")
            new = store.save(conn, target, items, posts)
            store.log(conn, target, tab, "ok", r["via"], len(mine), new)
            print(f"  [+] {tab}: {len(mine)}件（新規 {new}件）")
            show(items, posts)
            if media:
                ok, ng = store.save_media(conn, list(posts))
                print(f"    メディア: {ok}件保存" + (f" / {ng}件失敗" if ng else ""))
        except client.ThreadsError as e:
            if conn is not None:
                store.log(conn, target, tab, "error", str(e))
            print(f"  [!] {tab}: {e}")
            if isinstance(e, client.Stop):
                raise
            bad += 1
            if isinstance(e, client.NotFound):
                break           # 居ない人の残りのタブは見に行かない
    return bad


def run(a):
    targets = [t.lstrip("@") for t in a.targets]
    wrong = [t for t in targets if not parse.USERNAME_RE.match(t)]
    if wrong:
        print(f"[!] ユーザー名の形ではありません: {', '.join(wrong)}")
        return 2
    if len(targets) > MAX_TARGETS:
        print(f"[!] テスト版は一度に{MAX_TARGETS}人までです")
        return 2
    tabs = a.tabs.split(",")
    if set(tabs) - set(client.TABS):
        print(f"[!] --tabs は {','.join(client.TABS)} から選んでください")
        return 2

    if not os.access(session.DATA, os.W_OK):
        print("[!] th-data/ に書けません。サーバーで `mkdir -p th-data` をしてから、"
              "持ち主を自分にしてください")
        return 1
    cookies = None if a.anon else session.load()
    if not a.anon and not cookies:
        print("[!] ログイン情報がありません。th-import-cookies を先に実行するか、"
              "--anon を付けてください")
        return 1

    lock = open(os.path.join(session.DATA, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[!] 別の取得が動いています")
        return 1

    eg = net.check_egress()
    print(f"[{'+' if eg['ok'] else '!'}] 出口: {eg['reason']}")
    if not eg["ok"]:
        print("[!] 中止します")
        return 1

    cl = client.Client(cookies)
    conn = None if a.diag else store.connect()
    print("[*] " + ("ログインなし" if a.anon else "ログインあり")
          + ("・診断のみ（保存しません）" if a.diag else ""))
    bad = 0
    try:
        for t in targets:
            bad += scrape(cl, conn, t, tabs, a.diag, a.media)
    except client.Stop:
        print("\n[!] ここで打ち切りました。すぐ試し直さないでください")
        return 1
    finally:
        # サーバーが更新したクッキーを引き継ぐ。無効にされたときは上書きしない
        fresh = {k: v for k, v in cl.cookies().items() if k in session.NAMES}
        if cookies and fresh.get("sessionid"):
            session.save({**cookies, **fresh})
        if conn is not None:
            conn.close()
    print(f"\n[*] 終わり（通信 {cl.requests}回"
          + (f" / 失敗 {bad}件" if bad else "") + "）")
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Threads の取得テスト")
    ap.add_argument("targets", nargs="+", metavar="ユーザー名")
    ap.add_argument("--anon", action="store_true", help="ログインせずに見る")
    ap.add_argument("--diag", action="store_true", help="保存せず、取れ方だけ出す")
    ap.add_argument("--media", action="store_true", help="画像と動画も保存する")
    ap.add_argument("--tabs", default="threads,replies,reposts")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
