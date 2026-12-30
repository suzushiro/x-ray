"""
Threads / 過去の投稿の深堀り。**ログインを使う。手で動かしたときだけ。**

  docker compose run --rm th-backfill ユーザー名               # 続きから
  docker compose run --rm th-backfill ユーザー名 --pages 30
  docker compose run --rm th-backfill ユーザー名 --tabs threads
  docker compose run --rm th-backfill --list                  # 進み具合

1ページは10件ほど。どこまで進んだかは1ページごとに覚えるので、
止めても、次に同じコマンドを打てば続きから始まる。
"""

import argparse
import sys
from datetime import datetime

import client
import common
import parse
import store
from th_scraper import JST

MAX_PAGES = 50


def day(ts):
    return datetime.fromtimestamp(ts, JST).strftime("%Y/%m/%d") if ts else "—"


def state(conn, target, tab):
    with conn:
        conn.execute("INSERT OR IGNORE INTO backfill (target, tab) VALUES (?,?)",
                     (target, tab))
    return conn.execute("SELECT * FROM backfill WHERE target=? AND tab=?",
                        (target, tab)).fetchone()


def keep(conn, target, tab, groups, user, cursor, media):
    """1ページ分を保存してから、進み具合を進める（逆だと中断時に穴があく）。"""
    items, posts, _ = parse.feed(groups, target, user["pk"])
    new = store.save(conn, target, items, posts)
    if media != "none":
        store.save_media(conn, list(posts), videos=media == "all")
    # リポストは「リポストした時刻」、ほかは投稿時刻。文脈の投稿は数えない
    at = [i["at"] for i in items if i["at"] and i["kind"] != "context"]
    old = min(at) if at else None
    with conn:
        conn.execute(
            "UPDATE backfill SET cursor=?, done=?, pages=pages+1, saved=saved+?,"
            " oldest=MIN(COALESCE(oldest, ?), COALESCE(?, oldest)), updated_at=?"
            " WHERE target=? AND tab=?",
            (cursor, int(not cursor), new, old, old, store.now(), target, tab))
    print(f"  [+] {tab}: 新規 {new}件 / ここまで {day(old)}", flush=True)


def dig(cl, conn, target, tabs, pages, media, restart=False):
    """戻り値は (使ったページ数, 失敗したタブの数)。"""
    used, bad, user = 0, 0, None
    for tab in tabs:
        st = state(conn, target, tab)
        if restart:
            with conn:
                conn.execute("UPDATE backfill SET cursor='', done=0, pages=0,"
                             " oldest=NULL WHERE target=? AND tab=?", (target, tab))
            st = state(conn, target, tab)
        if st["done"]:
            print(f"  [=] {tab}: 最後まで取得済み（{day(st['oldest'])} まで）")
            continue
        if used >= pages:
            break
        try:
            # 続きからでも画面は1度開く。問い合わせに要る合言葉がここにある
            r = cl.tab(target, tab, user)
            user = r["user"]
            if not user:
                raise client.ThreadsError("プロフィールが読めませんでした")
            if user["private"] and not r["groups"]:
                raise client.ThreadsError("非公開アカウントです")
            cursor = st["cursor"]
            if not cursor:
                groups, line = r["groups"], r["timeline"]
                if r["via"] == "page" and not (line and line[1]):
                    # 画面には「続きなし」と出ていても、画面用に切り詰めただけ
                    # かもしれない。4件で完了にしないよう、問い合わせで確かめる
                    g2, line, _ = cl.first(target, tab, user)
                    groups = groups + g2
                if line is None or line[1] is None:
                    raise client.ThreadsError(
                        f"続きの位置が読めませんでした（{r['diag']}）")
                cursor = line[1]
                keep(conn, target, tab, groups, user, cursor, media)
                used += 1
            while cursor and used < pages:
                groups, nxt = cl.more(target, tab, user, cursor)
                used += 1
                keep(conn, target, tab, groups, user, nxt, media)
                cursor = nxt
            if not cursor:
                print(f"  [=] {tab}: 最後まで取れました")
        except client.ThreadsError as e:
            store.log(conn, target, f"backfill:{tab}", "error", str(e))
            print(f"  [!] {tab}: {e}")
            if isinstance(e, client.Stop):
                raise
            bad += 1
            if isinstance(e, client.NotFound):
                break
    return used, bad


def show(conn):
    rows = conn.execute("SELECT * FROM backfill WHERE pages>0"
                        " ORDER BY target, tab").fetchall()
    for r in rows:
        print(f"  {r['target']:<30} {r['tab']:<8} {'完了' if r['done'] else '途中'}"
              f"  {r['pages']}ページ / 新規 {r['saved']}件 / {day(r['oldest'])} まで")
    if not rows:
        print("  まだありません")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Threads の過去の投稿を取る（要ログイン）")
    ap.add_argument("target", nargs="?", metavar="ユーザー名")
    ap.add_argument("--pages", type=int, default=15,
                    help=f"今回読むページ数（既定15・最大{MAX_PAGES}）")
    ap.add_argument("--tabs", default=",".join(client.TABS))
    ap.add_argument("--restart", action="store_true", help="最初からやり直す")
    ap.add_argument("--list", action="store_true", help="進み具合を見る")
    a = ap.parse_args(argv)
    if a.list:
        conn = store.connect()
        show(conn)
        conn.close()
        return 0
    target = (a.target or "").lstrip("@").lower()
    if not parse.USERNAME_RE.match(target):
        print("[!] ユーザー名を1人指定してください")
        return 2
    tabs = a.tabs.split(",")
    if set(tabs) - set(client.TABS) or not 1 <= a.pages <= MAX_PAGES:
        print(f"[!] --tabs は {','.join(client.TABS)}、--pages は 1〜{MAX_PAGES}")
        return 2
    try:
        with common.ready(login=True, sleep=(6.0, 14.0)) as (cl, conn):
            print(f"[*] @{target} を深堀りします（ログインあり・最大{a.pages}ページ）")
            used, bad = dig(cl, conn, target, tabs, a.pages,
                            common.media_mode(), a.restart)
            left = [t for t in tabs if not state(conn, target, t)["done"]]
            print(f"\n[*] 今回 {used}ページ（通信 {cl.requests}回）")
            if left:
                print(f"    残り: {', '.join(left)}。同じコマンドで続きから取れます")
            return 1 if bad else 0
    except client.Stop as e:
        common.stopped(e)
    except common.Refuse as e:
        print(f"[!] {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
