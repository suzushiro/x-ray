"""
Threads / 監視対象の一覧。

  docker compose run --rm th-targets list
  docker compose run --rm th-targets add ユーザー名 [ユーザー名...]
  docker compose run --rm th-targets remove ユーザー名     # 保存済みの投稿は残る
  docker compose run --rm th-targets pause|resume ユーザー名
  docker compose run --rm th-targets clear-rest           # 24時間の休みを取り消す
  docker compose run --rm th-import-ig                    # IG の監視対象を取り込む
"""

import os
import sqlite3
import sys
import time
from datetime import datetime

import parse
import store

IG_DIR = os.environ.get("IG_DATA", "/ig-data")


def clean(names):
    out = [n.strip().lstrip("@").lower() for n in names]
    bad = [n for n in out if not parse.USERNAME_RE.match(n)]
    if bad:
        raise ValueError(f"ユーザー名の形ではありません: {', '.join(bad)}")
    return list(dict.fromkeys(out))


def add(conn, names):
    n = 0
    with conn:
        for u in clean(names):
            n += conn.execute("INSERT OR IGNORE INTO targets (username, added_at)"
                              " VALUES (?,?)", (u, store.now())).rowcount
    return n


def copy_ig(conn, rows):
    """
    IG の監視対象を写す。戻り値は (追加した人数, カテゴリを入れた人数)。
    **Threads 側で付けたカテゴリは上書きしない**（空のときだけ入れる）。
    """
    new = add(conn, [r[0] for r in rows])
    cats = 0
    with conn:
        for name, c in rows:
            if c and c != "[]":
                cats += conn.execute(
                    "UPDATE targets SET categories=? WHERE username=?"
                    " AND categories='[]'", (c, name.lower())).rowcount
    return new, cats


def ig_targets(ig_dir=None):
    """
    IG の監視対象を [(名前, カテゴリのJSON)] で読む。**読むだけ。** 空のDBを作らないよう必ず mode=ro で開く。

    共同投稿の相手も accounts に行ができるので、is_target で絞る。
    IG 側は投稿を溜めている最中（WAL）で、読み取り専用のマウントだと
    ふつうに開けないことがある。そのときは immutable で開き直す。
    """
    d = ig_dir or IG_DIR
    err = None
    for name in ("ig_ray.db", "insta_ray.db"):
        p = os.path.join(d, name)
        if not os.path.exists(p):
            continue
        for q in ("mode=ro", "mode=ro&immutable=1"):
            try:
                c = sqlite3.connect(f"file:{p}?{q}", uri=True, timeout=10)
                try:
                    return [(r[0], r[1]) for r in c.execute(
                        "SELECT username, categories_json FROM accounts"
                        " WHERE is_target=1 AND is_enabled=1 ORDER BY username")]
                finally:
                    c.close()
            except sqlite3.Error as e:
                err = e
    raise ValueError("IG の監視対象を読めません"
                     + (f"（{err}）" if err else f"（{d} に DB がありません）"))


def _ago(iso):
    if not iso:
        return "まだ"
    h = (time.time() - datetime.fromisoformat(iso).timestamp()) / 3600
    return f"{h:.0f}時間前" if h >= 1 else "1時間以内"


def show(conn):
    rows = conn.execute("SELECT * FROM targets ORDER BY enabled DESC, username").fetchall()
    for r in rows:
        n = conn.execute("SELECT COUNT(*) FROM feed WHERE target=? AND"
                         " kind<>'context'", (r["username"],)).fetchone()[0]
        mark = "🔇" if r["muted"] else "✓" if r["enabled"] else "休"
        note = r["note"] or (r["last_error"] or "")
        print(f"  {mark} {r['username']:<30} {n:>5}件  最終取得 {_ago(r['last_ok'])}"
              + (f"  {note[:60]}" if note else ""))
    on = sum(r["enabled"] and not r["muted"] for r in rows)
    print(f"  計 {len(rows)}人（巡回中 {on}人）")
    for scope, what in (("all", "すべての取得"), ("login", "ログインを使う取得")):
        until = int(store.get_meta(conn, f"rest_{scope}", "0"))
        if until > time.time():
            print(f"  [!] {what}は休み中（あと {(until - time.time()) / 3600:.1f}時間）")


def main(argv):
    cmd, names = (argv[0] if argv else "list"), argv[1:]
    conn = store.connect()
    try:
        if cmd == "list":
            show(conn)
        elif cmd == "import-ig":
            rows = ig_targets()
            new, cats = copy_ig(conn, rows)
            print(f"[+] IG の監視対象 {len(rows)}人のうち、{new}人を追加、"
                  f"{cats}人にカテゴリを入れました")
            print("    Threads をやっていない人は、巡回が自動で休みにします")
        elif cmd == "clear-rest":
            store.clear_rest(conn, "all", "login")
            print("[+] 休みを取り消しました")
        elif cmd in ("add", "remove", "pause", "resume") and names:
            names = clean(names)
            if cmd == "add":
                print(f"[+] {add(conn, names)}人を追加しました")
                return 0
            sql = {"remove": "DELETE FROM targets WHERE username=?",
                   "pause": "UPDATE targets SET enabled=0, note='手動で休止'"
                            " WHERE username=?",
                   "resume": "UPDATE targets SET enabled=1, note='', missing=0"
                             " WHERE username=?"}[cmd]
            with conn:
                n = sum(conn.execute(sql, (u,)).rowcount for u in names)
            print(f"[{'+' if n == len(names) else '!'}] {n}/{len(names)}人を更新しました")
            return 0 if n == len(names) else 1
        else:
            print(__doc__)
            return 2
    except ValueError as e:
        print(f"[!] {e}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
