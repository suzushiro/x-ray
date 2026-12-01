"""
「巡回をやめても消さない」の検査（v66）。

v65までは監視をやめると保存済みの投稿ごと消えていた。
**見るために集めたものを、見るのをやめた拍子に失う**作りだったので、
行を残して is_target=0 にするだけに変えた。

ここで見張るのは、静かに壊れると取り返しがつかない順に:

 1. 止めても投稿・画像が残り、一覧・検索・投稿主のページから見えること
 2. 止めたら**本当に巡回対象から外れる**こと（残ったまま取り続けない）
 3. 戻せること（カテゴリを覚えたまま）
 4. 「完全に削除」は今までどおり消えること（別操作として残す）
"""
import json
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("ARCHIVE_CHECK_DIR") or tempfile.mkdtemp(prefix="archchk")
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

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


# ---- 下ごしらえ -------------------------------------------------------
json.dump({
    "categories": ["イラスト", "写真"],
    "accounts": [
        {"screen_name": "keeper", "display_name": "残す人", "categories": ["イラスト"]},
        {"screen_name": "quitter", "display_name": "やめる人",
         "categories": ["イラスト", "写真"]},
    ],
}, open(os.environ["ACCOUNTS_JSON_PATH"], "w"), ensure_ascii=False)

db.init_db()
db.seed_accounts()

conn = db.get_conn()
for i, who in enumerate(["keeper", "quitter", "quitter", "quitter"]):
    conn.execute(
        "INSERT INTO tweets (tweet_id, screen_name, content, created_at, url,"
        " media_json, local_media_json, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        (str(100 + i), who, f"{who} の投稿 {i} 砂漠",
         f"2026-11-0{i + 1}T10:00:00+00:00",
         f"https://x.com/{who}/status/{100 + i}",
         '["https://pbs.twimg.com/media/a.jpg"]', '["/images/a.jpg"]',
         "2026-11-20T00:00:00+00:00"))
conn.commit()
conn.close()

import scraper                                           # noqa: E402
import sources                                           # noqa: E402
import web                                               # noqa: E402

cl = web.app.test_client()
x = sources.by_name("x")


def ro():
    c = db.get_conn()
    return c


def tweet_count(who):
    c = db.get_conn()
    try:
        return c.execute("SELECT COUNT(*) FROM tweets WHERE screen_name=?",
                         (who,)).fetchone()[0]
    finally:
        c.close()


def stop(who):
    return cl.post("/api/account/delete",
                   data={"source": "x", "screen_name": who}).get_json()


# ---------------------------------------------------------------------
print("== [1] 止めても消えない ==")

check("止める前: 巡回対象は2人", sorted(scraper.get_all_screen_names())
      == ["keeper", "quitter"], str(scraper.get_all_screen_names()))
check("止める前: 投稿は3件", tweet_count("quitter") == 3)

r = stop("quitter")
check("巡回を止められる", r.get("ok"), str(r))

check("**投稿が消えていない**", tweet_count("quitter") == 3,
      f"{tweet_count('quitter')}件")
c = ro()
try:
    row = c.execute("SELECT is_target, archived_at, categories FROM accounts"
                    " WHERE screen_name='quitter'").fetchone()
finally:
    c.close()
check("行も消えていない", row is not None)
check("is_target が 0 になる", row and row["is_target"] == 0, str(row and row["is_target"]))
check("止めた時刻が残る", row and row["archived_at"], str(row and row["archived_at"]))
check("カテゴリを覚えている",
      row and json.loads(row["categories"]) == ["イラスト", "写真"],
      str(row and row["categories"]))
# 台帳(accounts.json)からは外さない。外すと表示名とカテゴリが失われ、
# 再開しても付け直しになる（v65の削除はこれを消していた）。
_js = json.load(open(os.environ["ACCOUNTS_JSON_PATH"]))
_ent = [a for a in _js["accounts"] if a["screen_name"] == "quitter"]
check("accounts.json には残す", len(_ent) == 1, str(_js["accounts"]))
check("台帳の表示名も残る", _ent and _ent[0]["display_name"] == "やめる人",
      str(_ent))
check("台帳のカテゴリも残る",
      _ent and _ent[0]["categories"] == ["イラスト", "写真"], str(_ent))

h = cl.get("/").get_data(as_text=True)
check("タイムラインに出る（Xはアーカイブも見える）", "quitter" in h)
hs = cl.get("/search?q=%E7%A0%82%E6%BC%A0").get_data(as_text=True)
check("検索で見つかる", "quitter" in hs)
hu = cl.get("/user/quitter")
check("投稿主のページが開く", hu.status_code == 200, str(hu.status_code))
check("投稿主のページに3件出る", hu.get_data(as_text=True).count("status/10") >= 3)

# ---------------------------------------------------------------------
print("\n== [2] 巡回からは外れる ==")

names = scraper.get_all_screen_names()
check("**巡回対象から外れる**", names == ["keeper"], str(names))
check("管理の一覧からは消える",
      "quitter" not in [a["handle"] for a in x.list_accounts(ro())])
arch = x.archived_accounts(ro())
check("アーカイブに並ぶ", [a["handle"] for a in arch] == ["quitter"], str(arch))
check("残っている件数が出る", arch and arch[0]["posts"] == 3,
      str(arch and arch[0]["posts"]))

hm = cl.get("/manage").get_data(as_text=True)
check("管理画面にアーカイブの節が出る", "アーカイブ" in hm)
check("再開のボタンが出る", "restoreAccount" in hm)
check("件数が出る", "3件 保存済み" in hm)

check("二重に止めると断る", not stop("quitter").get("ok"))
check("知らない相手は断る", not stop("nobody").get("ok"))

# ---------------------------------------------------------------------
print("\n== [3] 戻せる ==")

r = cl.post("/api/account/restore",
            data={"source": "x", "screen_name": "quitter"}).get_json()
check("再開できる", r.get("ok"), str(r))
check("巡回対象に戻る", sorted(scraper.get_all_screen_names())
      == ["keeper", "quitter"], str(scraper.get_all_screen_names()))
check("一覧に戻る", "quitter" in [a["handle"] for a in x.list_accounts(ro())])
check("アーカイブからは消える", x.archived_accounts(ro()) == [])
check("カテゴリは付け直さなくていい",
      [a["categories"] for a in x.list_accounts(ro())
       if a["handle"] == "quitter"] == [["イラスト", "写真"]])
check("投稿はそのまま", tweet_count("quitter") == 3)

# ---------------------------------------------------------------------
print("\n== [4] 完全削除は消える ==")

stop("quitter")
r = cl.post("/api/account/purge",
            data={"source": "x", "screen_name": "quitter"}).get_json()
check("完全削除できる", r.get("ok"), str(r))
check("投稿が消える", tweet_count("quitter") == 0, f"{tweet_count('quitter')}件")
c = ro()
try:
    left = c.execute("SELECT COUNT(*) FROM accounts"
                     " WHERE screen_name='quitter'").fetchone()[0]
finally:
    c.close()
check("行も消える", left == 0)
check("accounts.json からも消える",
      "quitter" not in open(os.environ["ACCOUNTS_JSON_PATH"]).read())
check("巻き添えがない", tweet_count("keeper") == 1, f"{tweet_count('keeper')}件")

# ---------------------------------------------------------------------
print("\n== [5] 古いDBでも止まらない ==")

# 列が無いDB（マイグレーション前）でも巡回は動く必要がある。
# ここで落ちると、見た目の都合で取得まで止まる。
old = os.path.join(BASE, "old.db")
oc = sqlite3.connect(old)
oc.execute("CREATE TABLE accounts (screen_name TEXT PRIMARY KEY,"
           " display_name TEXT, categories TEXT)")
oc.execute("INSERT INTO accounts VALUES ('legacy', '昔の人', '[]')")
oc.commit()
oc.close()

_orig = scraper.get_conn


def _old_conn():
    c = sqlite3.connect(old)
    c.row_factory = sqlite3.Row
    return c


scraper.get_conn = _old_conn
try:
    names = scraper.get_all_screen_names()
    check("is_target 列が無くても巡回対象を返す", names == ["legacy"], str(names))
except Exception as e:
    check("is_target 列が無くても巡回対象を返す", False, f"{type(e).__name__}: {e}")
finally:
    scraper.get_conn = _orig

# ---------------------------------------------------------------------
print("\n== [6] 能力の名乗り ==")

check("X はアーカイブできると名乗る", x.supports_archive is True)
check("X の効果は archive", x.remove_effect == "archive", x.remove_effect)
ig = sources.by_name("ig")
check("IG もアーカイブできると名乗る", ig.supports_archive is True)
check("IG の効果は hide（一覧からは消える）", ig.remove_effect == "hide",
      ig.remove_effect)

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
