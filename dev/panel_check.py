"""
右カラム（稼働状態）の検査。v64 で足した `health.panel()`。

ここで気にしているのは3つ。

 1. **数が合っているか。** 特に「今日」。保存時刻はUTCなので、
    素直に `date('now')` で切ると朝9時まで前日ぶんを数える。

 2. **欠けても落ちないか。** 画面の飾りなので、数えられない項目が
    あっても他が出てほしい。ここで例外を投げるとトップが500になる。

 3. **毎回数え直していないか。** 実寸（23万件）で測ると画像つきの
    件数だけで20msかかる。トップはいちばん開く画面なので、
    60秒は使い回す。使い回しが壊れると静かに遅くなる。
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("PANEL_CHECK_DIR") or tempfile.mkdtemp(prefix="panelchk")
for sub in ("images", "cache"):
    os.makedirs(os.path.join(BASE, sub), exist_ok=True)
os.environ.update({
    "DB_PATH": os.path.join(BASE, "data.db"),
    "IMAGES_DIR": os.path.join(BASE, "images"),
    "CACHE_DIR": os.path.join(BASE, "cache"),
    "TWITTER_COOKIES_FILE": os.path.join(BASE, "cookies.txt"),
    "ACCOUNTS_JSON_PATH": os.path.join(BASE, "accounts.json"),
    "TWSCRAPE_DB": os.path.join(BASE, "pool.db"),
})
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import db                                                # noqa: E402
import health                                            # noqa: E402

JST = timezone(timedelta(hours=9))
fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


db.init_db()
conn = db.get_conn()

now = datetime.now(timezone.utc)
jst_midnight = now.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)

# 日本時間の「今日」をまたぐ並び。境目の扱いを見るための並べ方。
rows = [
    # (id, 取得時刻, 画像つきか)            いつの扱いか
    ("1", jst_midnight + timedelta(minutes=10), True),    # 今日（UTCではまだ昨日）
    ("2", jst_midnight + timedelta(hours=3), False),      # 今日
    ("3", jst_midnight - timedelta(minutes=10), True),    # 昨日（境目の直前）
    ("4", jst_midnight - timedelta(days=2), True),        # 昨日より前
    ("5", jst_midnight - timedelta(days=9), False),       # ずっと前
]
for tid, when, has_media in rows:
    conn.execute(
        "INSERT INTO tweets (tweet_id, screen_name, content, created_at, url,"
        " media_json, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (tid, "someone", "本文", when.isoformat(), f"https://x.com/s/status/{tid}",
         '["https://x/a.jpg"]' if has_media else "[]",
         when.astimezone(timezone.utc).isoformat()))
conn.execute("INSERT INTO accounts (screen_name, display_name, categories)"
             " VALUES ('someone', 'だれか', '[]')")
conn.execute("INSERT INTO bookmarks (tweet_id) VALUES ('1')")
conn.commit()

# ---------------------------------------------------------------------
print("== [1] 数が合う ==")

health.panel_expire()
p = health.panel(conn, db_path=os.environ["DB_PATH"])

check("保存済み投稿", p["posts"] == 5, str(p["posts"]))
check("画像つき投稿", p["with_media"] == 3, str(p["with_media"]))
check("ブックマーク", p["bookmarks"] == 1, str(p["bookmarks"]))
check("監視アカウント", p["accounts"] == 1, str(p["accounts"]))

# 今日=日本時間。UTCで切ると「今日の0:10」(= UTCでは前日15:10) を落とす
check("今日ぶんは日本時間で数える", p["posts_today"] == 2, str(p["posts_today"]))
check("境目の直前は今日に入れない", p["posts_today"] != 3, str(p["posts_today"]))
check("今日の画像つき", p["media_today"] == 1, str(p["media_today"]))
check("空き容量が出る", p["disk"] and p["disk"]["total"] > 0, str(p["disk"]))

# ---------------------------------------------------------------------
print("\n== [2] twscrape のアカウント ==")

check("プールが無いときは None（0枚ではない）", p["pool"] is None, str(p["pool"]))

pool = sqlite3.connect(os.environ["TWSCRAPE_DB"])
pool.execute("CREATE TABLE accounts (username TEXT PRIMARY KEY, active BOOLEAN,"
             " error_msg TEXT)")
pool.executemany("INSERT INTO accounts VALUES (?,?,?)",
                 [("a", 1, None), ("b", 1, None), ("c", 0, "(32) ...")])
pool.commit()
pool.close()

health.panel_expire()
p = health.panel(conn, db_path=os.environ["DB_PATH"],
                 pool_path=os.environ["TWSCRAPE_DB"])
check("使える枚数", p["pool"] == {"live": 2, "total": 3, "dead": 1, "blocked": 0}, str(p["pool"]))

# 壊れたファイルを渡しても落ちない
broken = os.path.join(BASE, "broken.db")
open(broken, "w").write("これはSQLiteではない")
health.panel_expire()
p2 = health.panel(conn, db_path=os.environ["DB_PATH"], pool_path=broken)
check("読めないプールでも他は出る",
      p2["pool"] is None and p2["posts"] == 5, str(p2["pool"]))

# ---------------------------------------------------------------------
print("\n== [3] 欠けても落ちない ==")

# 表が足りないDB。1項目だけ None になり、残りは数えられるのが正しい
thin = sqlite3.connect(os.path.join(BASE, "thin.db"))
thin.row_factory = sqlite3.Row
thin.execute("CREATE TABLE tweets (tweet_id TEXT, media_json TEXT, fetched_at TEXT)")
thin.execute("INSERT INTO tweets VALUES ('1', '[]', ?)", (now.isoformat(),))
thin.commit()

health.panel_expire()
p3 = health.panel(thin, db_path=os.environ["DB_PATH"])
check("bookmarks が無くても例外にならない", p3["bookmarks"] is None, str(p3["bookmarks"]))
check("accounts が無くても例外にならない", p3["accounts"] is None, str(p3["accounts"]))
check("数えられる項目は数える", p3["posts"] == 1, str(p3["posts"]))
thin.close()

# ---------------------------------------------------------------------
print("\n== [4] 60秒は使い回す ==")


class CountingConn:
    """問い合わせの回数を数えるだけの薄い包み。"""

    def __init__(self, inner):
        self.inner = inner
        self.n = 0

    def execute(self, sql, args=()):
        self.n += 1
        return self.inner.execute(sql, args)


counting = CountingConn(conn)
health.panel_expire()
health.panel(counting, db_path=os.environ["DB_PATH"])
first = counting.n
check("1回目は数える", first > 0, str(first))

health.panel(counting, db_path=os.environ["DB_PATH"])
check("2回目は数え直さない", counting.n == first, f"{first} → {counting.n}")

health.panel_expire()
health.panel(counting, db_path=os.environ["DB_PATH"])
check("期限切れなら数え直す", counting.n > first, f"{first} → {counting.n}")

# 「直近1時間」は毎回の値。重い集計と一緒に使い回すと、
# 失敗が出ているのに画面は成功のまま、が最大60秒続く。
a = health.panel(counting, db_path=os.environ["DB_PATH"],
                 recent={"ok_count": 10, "error_count": 0})
b = health.panel(counting, db_path=os.environ["DB_PATH"],
                 recent={"ok_count": 11, "error_count": 2})
check("直近1時間は使い回さない",
      a["recent"]["ok_count"] == 10 and b["recent"]["error_count"] == 2,
      f"{a['recent']} / {b['recent']}")
check("重い集計のほうは使い回す", counting.n == first * 2, str(counting.n))

# ---------------------------------------------------------------------
print("\n== [5] 画面に出る ==")

conn.close()
import web                                               # noqa: E402

cl = web.app.test_client()
h = cl.get("/").get_data(as_text=True)

check("右カラムが出る", 'class="status-rail"' in h)
check("保存済み投稿が出る", "保存済み投稿" in h)
check("使える垢が出る", "使える垢" in h, "")
check("休止中の件数が出る", "休止中" in h)
check("ストレージ画面への導線がある", 'href="/storage"' in h)
check("状態画面への導線がある", 'href="/status"' in h)

# 右カラムはトップだけ。他の画面に出すとレイアウトが崩れる
for path in ("/gallery", "/storage", "/status", "/mutes"):
    check(f"{path} には出さない",
          'class="status-rail"' not in cl.get(path).get_data(as_text=True))

# 数えられないときも画面は出る
_orig = health.panel
health.panel = lambda *a, **k: None
try:
    r = cl.get("/")
    check("稼働状態が取れなくてもトップは出る", r.status_code == 200, str(r.status_code))
finally:
    health.panel = _orig

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
