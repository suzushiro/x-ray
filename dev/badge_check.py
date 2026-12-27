"""
狭い画面の稼働状態＝Status アイコンの赤バッジ（v70）の検査。

スマホではヘッダーの稼働バーを隠した。平常時は毎回同じことしか言わず、
本文より先に3行ぶん占めるため。そのかわり**異常のときだけ** Status の
アイコンに赤い丸を出す。

隠す以上、ここが唯一の合図になる。だから気にするのは2つ:

 1. **異常を取りこぼさないか。** 帯に出る条件と丸が出る条件が
    食い違うと、「画面は静かだが止まっている」に逆戻りする。
    帯の材料（stale / IG / 出口 / 連続エラー）を1つずつ作って、
    それぞれで丸が出ることを確かめる。

 2. **平常時に出さないか。** 常に赤いバッジは、無いのと同じになる。

CSS は「860px以下でヘッダーの帯を消す」が**生成物に入っているか**を見る。
app/assets/app.css ではなく配られる app/static/app.css を見ること
（直してビルドし忘れると、検査だけ通って画面は変わらない）。
"""
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("BADGE_CHECK_DIR") or tempfile.mkdtemp(prefix="badgechk")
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

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


def iso(dt):
    return dt.isoformat()


db.init_db()
conn = db.get_conn()
now = datetime.now(timezone.utc)


def clear():
    conn.execute("DELETE FROM scrape_log")
    conn.execute("DELETE FROM run_log")
    conn.execute("DELETE FROM tweets")
    conn.commit()


def ok_log(when):
    conn.execute(
        "INSERT INTO scrape_log (screen_name, status, message, run_at)"
        " VALUES ('a','ok','',?)", (iso(when),))
    conn.commit()


# ---------------------------------------------------------------------------
# [1] 平常時は出さない
# ---------------------------------------------------------------------------
print("\n[1] 平常時")
clear()
ok_log(now - timedelta(minutes=5))
check("直近で取れていれば丸は出ない", health.alert(conn) is None,
      str(health.alert(conn)))

# ---------------------------------------------------------------------------
# [2] 帯に出る異常は、全部 丸にも出る
# ---------------------------------------------------------------------------
print("\n[2] 異常のとき（帯と同じ材料）")

clear()
ok_log(now - timedelta(hours=24))
check("取得が止まっている → error", health.alert(conn) == "error",
      str(health.alert(conn)))

clear()
ok_log(now - timedelta(minutes=5))
for _ in range(2):
    conn.execute(
        "INSERT INTO scrape_log (screen_name, status, message, run_at)"
        " VALUES ('b','error','boom',?)", (iso(now - timedelta(minutes=10)),))
conn.commit()
check("連続でこけている垢がある → warn", health.alert(conn) == "warn",
      str(health.alert(conn)))

clear()
ok_log(now - timedelta(minutes=5))
conn.execute(
    "INSERT INTO run_log (kind, status, message, run_at) VALUES (?,?,?,?)",
    (health.EGRESS_KIND, "error", "回線が分離できていません",
     iso(now - timedelta(minutes=3))))
conn.commit()
check("回線分離で停止 → error", health.alert(conn) == "error",
      str(health.alert(conn)))

clear()
ok_log(now - timedelta(minutes=5))
conn.execute(
    "INSERT INTO run_log (kind, status, message, run_at) VALUES (?,?,?,?)",
    (health.EGRESS_KIND, "warn", "出口IPが変わりました",
     iso(now - timedelta(minutes=3))))
conn.commit()
check("出口IPが変わった → warn", health.alert(conn) == "warn",
      str(health.alert(conn)))

# IG側（Xが正常でも、IGの異常で丸は出る）
clear()
ok_log(now - timedelta(minutes=5))
check("IGが止まっている → error",
      health.alert(conn, ig_health={"stale": {"hours": 40}}) == "error")
check("IGのログイン失敗 → error",
      health.alert(conn, ig_health={"login": {"message": "x"}}) == "error")
check("IGの出口が怪しい → warn",
      health.alert(conn, ig_health={"egress": {"status": "egress_warn"}}) == "warn")
check("IGの出口が異常 → error",
      health.alert(conn, ig_health={"egress": {"status": "egress_error"}}) == "error")
check("IGが正常なら出さない",
      health.alert(conn, ig_health={"stale": None, "login": None,
                                    "egress": None}) is None)

# 垢の凍結・全滅（v79）
clear()
ok_log(now - timedelta(minutes=5))
for _name, _pool, _want in (
        ("垢が全部元気なら出さない", (2, 0, 0), None),
        ("一部が休止なだけなら出さない（v78までと同じ）", (1, 1, 0), None),
        ("凍結された垢がある → warn", (1, 0, 1), "warn"),
        ("使える垢が0件 → error", (0, 1, 1), "error"),
        ("1件も登録していない → 出さない", (0, 0, 0), None)):
    _l, _d, _b = _pool
    _got = health.alert(conn, pool={"live": _l, "dead": _d, "blocked": _b,
                                    "total": _l + _d + _b})
    check(_name, _got == _want, str(_got))
check("垢DBが読めないときは出さない", health.alert(conn, pool=None) is None)

# 重い方が勝つ。warn が先に立っても error に上書きされること
clear()
ok_log(now - timedelta(hours=24))          # error
for _ in range(2):
    conn.execute(
        "INSERT INTO scrape_log (screen_name, status, message, run_at)"
        " VALUES ('b','error','boom',?)", (iso(now - timedelta(minutes=10)),))
conn.commit()
check("warn と error が同時なら error", health.alert(conn) == "error",
      str(health.alert(conn)))

# 数えられなくても落ちない（表を壊して確かめる）
clear()
conn.execute("ALTER TABLE run_log RENAME TO run_log_x")
try:
    v = health.alert(conn)
    check("表が読めなくても例外を投げない", v in (None, "warn", "error"), str(v))
finally:
    conn.execute("ALTER TABLE run_log_x RENAME TO run_log")
    conn.commit()

# ---------------------------------------------------------------------------
# [3] 画面に実際に出るか
# ---------------------------------------------------------------------------
print("\n[3] 画面")
import web                                               # noqa: E402

cl = web.app.test_client()

clear()
ok_log(now - timedelta(minutes=5))
web.nav_alert_expire()
h = cl.get("/").get_data(as_text=True)
check("平常時はバッジが無い", "nav-badge" not in h)
check("平常時のヘッダーには帯が出る", "正常稼働中" in h)

clear()
ok_log(now - timedelta(hours=24))
web.nav_alert_expire()
h = cl.get("/").get_data(as_text=True)
check("異常時はバッジが出る", 'class="nav-badge' in h)
check("読み上げにも異常が伝わる", 'aria-label="Status — 異常あり"' in h)
check("バッジは Status の中にある",
      re.search(r'href="/status"[^>]*>.{0,400}?nav-badge', h, re.S) is not None)

# 垢DBを実物の形で置いて、帯・右カラム・丸がそろうか
def _pool_db(rows):
    p = sqlite3.connect(os.environ["TWSCRAPE_DB"])
    p.execute("CREATE TABLE IF NOT EXISTS accounts (username TEXT PRIMARY KEY,"
              " active BOOLEAN, restricted BOOLEAN, locks TEXT)")
    p.execute("DELETE FROM accounts")
    for i, (a, r, hrs) in enumerate(rows):
        p.execute("INSERT INTO accounts VALUES (?,?,?,"
                  "json_object('UserTweets', datetime('now', ?)))",
                  (f"u{i}", a, r, f"+{hrs} hours"))
    p.commit(); p.close()
    health.panel_expire(); web.nav_alert_expire()


clear()
ok_log(now - timedelta(minutes=5))
_pool_db([(1, 0, 0), (1, 1, 23)])
h = cl.get("/").get_data(as_text=True)
check("凍結が1件：帯・右カラム・丸に出る",
      "Xに凍結された垢が 1件" in h and "1件 凍結" in h and "nav-badge-warn" in h)
_pool_db([(1, 1, 23)])
h = cl.get("/").get_data(as_text=True)
check("全部凍結：帯に出て「正常稼働中」は消える",
      "使えるXアカウントがありません" in h and "正常稼働中" not in h
      and 'class="nav-badge' in h)
_pool_db([(1, 0, 0)])
h = cl.get("/").get_data(as_text=True)
check("元気なら何も出ない", "凍結" not in h and "nav-badge" not in h)
os.remove(os.environ["TWSCRAPE_DB"])
health.panel_expire()

_dc = open(os.path.join(HERE, "..", "docker-compose.yml"), encoding="utf-8").read()
_web = _dc.split("\n  web:\n", 1)[1].split("\n  ig-", 1)[0]
check("web に垢DBの場所を渡している（無いと枚数が出ない）",
      "TWSCRAPE_DB: /data/accounts_pool.db" in _web)

clear()
ok_log(now - timedelta(hours=24))
web.nav_alert_expire()

# ナビはどの画面にもあるので、バッジもどの画面にも出る
for path in ("/gallery", "/status", "/manage", "/mutes"):
    check(f"{path} にもバッジが出る",
          "nav-badge" in cl.get(path).get_data(as_text=True))

# 見張りが壊れても画面は出る（出さない側に倒す）
_orig = health.alert
health.alert = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
try:
    web.nav_alert_expire()
    r = cl.get("/")
    check("見張りが落ちても画面は出る", r.status_code == 200, str(r.status_code))
    check("落ちたときはバッジを出さない",
          "nav-badge" not in r.get_data(as_text=True))
finally:
    health.alert = _orig
    web.nav_alert_expire()

# 毎回数え直さない（無限スクロールで何度も描かれる）
calls = {"n": 0}


def counting(*a, **k):
    calls["n"] += 1
    return None


health.alert = counting
try:
    web.nav_alert_expire()
    for _ in range(5):
        cl.get("/")
    check("判定は使い回す（5回描いて1回だけ数える）", calls["n"] == 1,
          f"{calls['n']}回")
finally:
    health.alert = _orig
    web.nav_alert_expire()

# ---------------------------------------------------------------------------
# [4] CSS（配られる生成物を見る）
# ---------------------------------------------------------------------------
print("\n[4] CSS")
css = open(os.path.join(HERE, "..", "app", "static", "app.css"),
           encoding="utf-8").read()

check("狭い画面でヘッダーの帯を隠す", "header .health{display:none}" in css)
check("バッジの定義がある", ".nav-badge{" in css)
check("警告色のバッジもある", ".nav-badge-warn{" in css)

# 「860px以下」の塊の中に入っているか。外に出ていると広い画面でも消える
m = re.search(r"@media\s*\(max-width:\s*860px\)\s*\{(.+?)\n?\}\s*(?=@media|$)",
              css, re.S)
inside = m.group(1) if m else ""
check("帯を隠すのは 860px 以下のときだけ",
      "header .health{display:none}" in inside)

# ページ本文の警告（ミュート画面など）は消さない
check("本文の警告まで消していない",
      ".health{display:none}" not in inside.replace("header .health{display:none}", ""))

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
