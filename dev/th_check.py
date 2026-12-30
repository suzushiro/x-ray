#!/usr/bin/env python3
"""
Threads のアーカイブを画面に混ぜる部分の検査（v80-b4）。

**DB は取得側の本物のコード（th-app の parse.py と store.py）で作る。**
こちらで似た表を手書きすると、取得側が列を変えたときに気づけない。
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
BASE = tempfile.mkdtemp(prefix="thweb")
TH = os.path.join(BASE, "th")
os.makedirs(TH)
os.environ.update({
    "DB_PATH": f"{BASE}/data.db", "IMAGES_DIR": f"{BASE}/images",
    "CACHE_DIR": f"{BASE}/cache", "TWITTER_COOKIES_FILE": f"{BASE}/c.txt",
    "ACCOUNTS_JSON_PATH": f"{BASE}/accounts.json", "TWSCRAPE_DB": f"{BASE}/pool.db",
    "IG_DB_PATH": f"{BASE}/ig/ig_ray.db", "IG_CACHE_DIR": f"{BASE}/ig/cache",
    "TH_DB_PATH": f"{TH}/threads.db", "TH_MEDIA_DIR": f"{TH}/media",
    "TUMBLR_CONSUMER_KEY": "k", "TUMBLR_CONSUMER_SECRET": "s"})
sys.path.insert(0, os.path.join(ROOT, "app"))
fails = []


def check(label, cond, detail=""):
    print(f"{'OK ' if cond else 'NG '} {label}{('  ' + str(detail)[:600]) if not cond else ''}")
    if not cond:
        fails.append(label)


BUILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import parse, store
def P(code, who="taro", text="", at=0, reply_to=None, share=None, **kw):
    p = {"pk": "9"+code, "code": code, "taken_at": 1790000000+at, "caption": {"text": text or code},
         "like_count": 3, "user": {"pk": {"taro":"10","hanako":"20","jiro":"30"}[who],
         "username": who, "full_name": who.title()},
         "text_post_app_info": {"is_reply": bool(reply_to), "repost_count": 2, "direct_reply_count": 1,
             "reply_to_author": {"username": reply_to} if reply_to else None, "share_info": share or {}}}
    p.update(kw); return p
def im(n): return {"image_versions2": {"candidates": [{"url": f"https://a.cdninstagram.com/{n}.jpg", "width": 9, "height": 9}]}}
VID = {**im("t"), "video_versions": [{"url": "https://a.cdninstagram.com/v.mp4"}]}
groups = [
  [P("P1", text="連投いち", at=10), P("P2", text="連投に", at=11, reply_to="taro"),
   P("P3", text="連投さん", at=12, reply_to="taro")],
  [P("M1", text="写真と動画", at=20, carousel_media=[im("a"), VID, im("b")])],
  [P("V1", text="動画だけ", at=21, **VID)],
  [P("Q1", text="引用した", at=30, share={"quoted_post": P("QQ", "hanako", "引用元の本文", **im("q"))})],
  [P("H1", "hanako", "質問です <b>", at=39), P("R1", text="答えです", at=40, reply_to="hanako")],
  [P("W1", at=50, share={"reposted_post": P("H2", "hanako", "元の投稿: コロン入り", at=-99999)})],
  [P("W2", at=51, share={"reposted_post": P("P1", text="連投いち", at=10)})]]
conn = store.connect()
items, posts, _ = parse.feed(groups, "taro", "10")
store.save(conn, "taro", items, posts)
items, posts, _ = parse.feed([[P("R1", text="答えです", at=40, reply_to="hanako")]], "taro", "10")
store.save(conn, "taro", items, posts)
j = [[P("W3", "jiro", at=60, share={"reposted_post": P("H2", "hanako", "元の投稿: コロン入り", at=-99999)})],
     [P("J1", "jiro", "じろうの投稿", at=61)]]
items, posts, _ = parse.feed(j, "jiro", "30"); store.save(conn, "jiro", items, posts)
os.makedirs(store.MEDIA_DIR, exist_ok=True)
for n in ("M1_1.jpg","M1_2.mp4","M1_2_thumb.jpg","QQ_1.jpg","avatar_taro.jpg","V1_1.mp4","V1_1_thumb.jpg"):
    open(os.path.join(store.MEDIA_DIR, n), "wb").write(b"X"*2000 + n.encode())
with conn:
    conn.execute("UPDATE posts SET local_media_json=? WHERE code='M1'", (json.dumps(
        [{"file":"M1_1.jpg"},{"file":"M1_2.mp4","thumb":"M1_2_thumb.jpg"},{}]),))
    conn.execute("UPDATE posts SET local_media_json=? WHERE code='V1'", (json.dumps(
        [{"file":"V1_1.mp4","thumb":"V1_1_thumb.jpg"}]),))
    conn.execute("UPDATE posts SET local_media_json=? WHERE code='QQ'", (json.dumps([{"file":"QQ_1.jpg"}]),))
    # 同じ投稿が「続き」と「返信」の両方のタブに出たとき
    conn.execute("INSERT INTO feed SELECT target, 'reply', code, thread, pos, parent, at,"
                 " first_seen FROM feed WHERE code IN ('P2','M1') AND kind<>'reply'")
    conn.execute("INSERT INTO targets (username, added_at, categories, full_name, avatar, last_ok)"
                 " VALUES ('taro', ?, '[\"art\"]', 'たろう', 'avatar_taro.jpg', ?)", (store.now(), store.now()))
    conn.execute("INSERT INTO targets (username, added_at, enabled, note) VALUES ('ghost', ?, 0,"
                 " '自動で休止: Threads に見つからない')", (store.now(),))
store.set_meta(conn, "last_run", time.time())
store.log(conn, "taro", "threads", "ok", "page", 4, 4)
conn.close()
'''


def build():
    r = subprocess.run([sys.executable, "-c", BUILD, os.path.join(ROOT, "th-app", "app")],
                       env={**os.environ, "TH_DATA": TH}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def ex(sql, *a):
    c = sqlite3.connect(f"{TH}/threads.db")
    with c:
        c.execute(sql, a)
    c.close()


with open(f"{BASE}/accounts.json", "w") as f:
    json.dump({"categories": ["art", "R18"], "accounts": []}, f)

import db  # noqa: E402
db.init_db()
import health  # noqa: E402
import sources  # noqa: E402
import th_bridge  # noqa: E402
import web  # noqa: E402

cl = web.app.test_client()


def get(url):
    web.nav_alert_expire()
    health.panel_expire()
    web._counts_cache.clear()
    r = cl.get(url)
    return r.get_data(as_text=True) if r.status_code == 200 else f"HTTP {r.status_code}"


def cards(h):
    """カードごとに切り分ける"""
    return re.split(r'(?=<div class="tweet(?: is-rt| self-reply)?">)', h)[1:]


print("== まだ使っていないとき ==")
h = get("/")
check("DB が無ければ画面に何も出さない", "Threads" not in h, h[:200])
check("管理とミュートにも出さない",
      'data-pane="th"' not in get("/manage") + get("/mutes"))
check("空の DB を作らない", not os.path.exists(f"{TH}/threads.db"))

build()
print("\n== タイムライン ==")
h = get("/?source=th")
cs = cards(h)
txt = re.sub(r"<[^>]+>|\s+", " ", h)
check("切り替えに出る", 'source=th"' in h and ">Threads</option>" in h)
for t in ("連投に", "写真と動画", "引用した", "答えです", "じろうの投稿"):
    check(f"「{t}」が1回だけ出る", h.count(f'<div class="tweet-content">{t}</div>') == 1,
          h.count(t))
check("3連投がどれも消えない（自己リプは1段しか描けない）",
      all(f'<div class="tweet-content">{t}</div>' in h
          for t in ("連投いち", "連投に", "連投さん")))
check("監視対象でない人の投稿は並ばない",
      '<div class="tweet-content">質問です' not in h)
rt = [c for c in cs if "をリポスト" in c]
check("リポストは人ごとに出る", len(rt) == 3, len(rt))
check("リポスト元のリンクは Threads へ",
      all("https://www.threads.com/@" in c and "x.com/" not in c for c in rt), rt[:1])
check("コロン入りの本文が欠けない",
      sum('<div class="tweet-content">元の投稿: コロン入り</div>' in c for c in rt) == 2)
check("X のアイコンサービスに問い合わせない", "https://unavatar" not in h)
check("リポストの時刻で並ぶ", txt.index("じろうの投稿") < txt.index("連投いち"))
q = next(c for c in cs if ">引用した<" in c)
check("引用元のカードが付く", "引用元の本文" in q and "/media/th/QQ_1.jpg" in q
      and "Threadsで見る" in q and "返信先" not in q, q)
r1 = next(c for c in cs if ">答えです<" in c)
check("返信には返信先が付く", "返信先" in r1 and "質問です &lt;b&gt;" in r1, r1)
m = next(c for c in cs if ">写真と動画<" in c)
check("画像は手元のもの・無ければ元のURL",
      '<img src="/media/th/M1_1.jpg"' in m and "a.cdninstagram.com/b.jpg" in m, m)
check("動画はその場で再生できる",
      'data-local="/media/th/M1_2.mp4"' in m and "video-open" in m
      and "/media/th/M1_2_thumb.jpg" in m, m)
check("削除ボタンの手がかりを渡さない", 'data-tid=""' in m)
check("アイコンと名前", "/media/th/avatar_taro.jpg" in m and "たろう" in m
      and "/user/th:taro" in m)
check("X のミュートを出さない", "'x')" not in "".join(cs))
h = get("/")
check("すべて、にも混ざる", "写真と動画" in h)
check("X だけ、には混ざらない", "写真と動画" not in get("/?source=x"))
h = get("/?source=th&category=art")
check("カテゴリで絞れる", "写真と動画" in h and "じろうの投稿" not in h)

print("\n== 他の画面 ==")
h = get("/gallery?source=th")
check("ギャラリーに画像が並ぶ", "/media/th/M1_1.jpg" in h)
check("動画だけの投稿は画像に混ざらない", "V1_1" not in h)
check("検索に出る", "写真と動画" in get("/search?q=写真と"))
h = get("/user/th:taro")
check("投稿主のページ", "たろう" in h and "写真と動画" in h and "src-th" in h, h[:300])
check("大文字でも開ける", "写真と動画" in get("/user/th:Taro"))
check("監視に無い人でも保存分は見られる", "じろうの投稿" in get("/user/th:jiro"))
check("居ない人は404", get("/user/th:nobody") == "HTTP 404")
d = (datetime.fromtimestamp(1790000000, timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d")
check("期間で絞れる", "写真と動画" not in get(f"/user/th:taro?from={d}"))
h = get("/status")
check("稼働状況に記録が出る", "@taro" in h and "Threads" in h)
check("ストレージに出る", "Threadsアーカイブ" in get("/storage"))
r = cl.get("/media/th/M1_2.mp4", headers={"Range": "bytes=0-9"})
check("動画は途中から読める（シークできる）", r.status_code == 206 and len(r.data) == 10,
      r.status_code)
open(f"{TH}/session.json", "w").write("SECRET")
for p in ("../session.json", "..%2fsession.json", "%2e%2e/session.json", "../threads.db"):
    r = cl.get("/media/th/" + p)
    check(f"置き場の外は出さない: {p}", r.status_code == 404 and b"SECRET" not in r.data)

print("\n== ブックマークと Tumblr ==")
for pid in ("th:M1", "th:taro~H2", "th:jiro~H2"):
    r = cl.post("/api/bookmark/toggle", data={"tweet_id": pid}).get_json()
    check(f"{pid} をブックマークできる", r.get("bookmarked") is True, r)
c = db.get_conn()
b = {r["tweet_id"]: dict(r) for r in c.execute("SELECT * FROM bookmarks")}
check("画像は X-Ray 側に写す",
      json.loads(b["th:M1"]["local_media_json"])[0] == "/images/th_M1_0.jpg"
      and os.path.exists(f"{BASE}/images/th_M1_0.jpg"), b["th:M1"]["local_media_json"])
h = get("/bookmarks")
check("ブックマーク一覧に出る", "写真と動画" in h and h.count("をリポスト") == 2)
with web.app.test_request_context():
    src = sources.by_name("th")
    p, url, who = src.post_media(web.db_ro(), web.db(), "th:M1", [0])
check("Tumblr に渡す実ファイル", [os.path.basename(x) for x in p] == ["M1_1.jpg"]
      and who == "th:taro" and "/post/M1" in url, (p, url, who))

print("\n== 監視対象とミュート ==")


def post(u, **kw):
    r = cl.post(u, data=kw)
    return r.status_code, r.get_json()


h = get("/manage")
check("管理画面に並ぶ", 'data-pane="th"' in h and "@taro" in h)
check("自動で休みになった理由が見える", "自動で休止: Threads に見つからない" in h)
check("足せる", post("/api/account/add", source="th", screen_name="@New.One",
                     categories="art")[0] == 200)
rows = sqlite3.connect(f"{TH}/threads.db").execute(
    "SELECT username, enabled, categories FROM targets").fetchall()
check("取得側と同じ形で入る", ("new.one", 1, '["art"]') in rows, rows)
check("二重に足せない", post("/api/account/add", source="th", screen_name="new.one")[0] == 400)
check("変な名前は断る", post("/api/account/add", source="th", screen_name="a/b")[0] == 400)
post("/api/account/add", source="th", screen_name="ghost")
g = sqlite3.connect(f"{TH}/threads.db").execute(
    "SELECT enabled, note, missing FROM targets WHERE username='ghost'").fetchone()
check("休みの人を足すと巡回に戻る", g == (1, "", 0), g)
check("ミュートできる", post("/api/mute", source="th", username="taro", muted="1")[1]["ok"])
h = get("/?source=th")
check("ミュートで一覧から消える", "写真と動画" not in h and "じろうの投稿" in h)
check("ミュート画面に出る", "@taro" in get("/mutes"))
check("投稿主のページには残る", "写真と動画" in get("/user/th:taro"))
post("/api/mute", source="th", username="taro", muted="0")
check("監視に無い人のミュートは理由を出して断る",
      "登録されていない" in post("/api/mute", source="th", username="nobody", muted="1")[1]["error"])
ex("UPDATE targets SET categories='[\"R18\"]' WHERE username='taro'")
check("R18 は「すべて」に出さない", "写真と動画" not in get("/")
      and "写真と動画" in get("/?category=R18"))
ex("UPDATE targets SET categories='[]' WHERE username='taro'")

print("\n== 異常の知らせ ==")


def alarm():
    h = get("/")
    return ("Threads: " in h, "nav-badge" in h, h)


check("元気なら出さない", alarm()[:2] == (False, False))
old = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
ex("UPDATE targets SET last_ok=?", old)
a = alarm()
check("9時間を超えて取れていなければ帯とバッジ", a[:2] == (True, True)
      and "10時間 取得できていません" in a[2])
ex("UPDATE targets SET last_ok=?", datetime.now(timezone.utc).isoformat())
ex("INSERT INTO meta VALUES ('rest_all', ?)", str(int(time.time()) + 7200))
a = alarm()
check("制限で休んでいるときも帯とバッジ", a[:2] == (True, True) and "休んでいます" in a[2])
ex("DELETE FROM meta")
ex("UPDATE targets SET last_ok=?", old)
check("巡回を動かしていないなら騒がない", alarm()[:2] == (False, False))

print("\n== 壊れ方 ==")
ex("ALTER TABLE targets DROP COLUMN categories")
h = get("/")
check("古いDBなら理由を出し、他は動く", "古い版" in h and "src-warn" in h, h[:200])
check("管理画面も落ちない", "読めません" in get("/manage"))
with open(f"{TH}/threads.db", "wb") as f:
    f.write(b"broken" * 999)
for s in ("-wal", "-shm"):
    if os.path.exists(f"{TH}/threads.db{s}"):
        os.remove(f"{TH}/threads.db{s}")
for u in ("/", "/gallery", "/status", "/storage", "/manage", "/mutes", "/search?q=a"):
    check(f"壊れたDBでも {u} は開く", not get(u).startswith("HTTP"), get(u)[:80])
with web.app.test_request_context():
    try:
        web.db_ro().execute("CREATE TABLE zz (a)")
        ok = False
    except sqlite3.Error:
        ok = True
check("表示用の接続は、繋ぎ損ねたあとも書き込めない", ok)

dc = open(os.path.join(ROOT, "docker-compose.yml"), encoding="utf-8").read()
w = dc.split("\n  web:\n", 1)[1].split("\n  # ====", 1)[0]
check("web に置き場を渡している",
      "./th-data:/th-data" in w and "TH_DB_PATH: /th-data/threads.db" in w
      and "TH_MEDIA_DIR: /th-data/media" in w)
check("th-data は git にあるが中身は上げない",
      os.path.exists(os.path.join(ROOT, "th-data", ".gitkeep"))
      and "/th-data/*" in open(os.path.join(ROOT, ".gitignore")).read())

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
