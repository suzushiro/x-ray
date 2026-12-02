"""
n8n への通知の検査（v68）。

この機能の壊れ方は2つしかなく、どちらも静かに起きる。

  A. **鳴りすぎる。** 同じ投稿で何度も飛ぶ、過去ぶんがまとめて飛ぶ、
     関係ないアカウントで飛ぶ。Discordが荒れて、通知自体が
     信用されなくなる（そして人は通知を切る）。
  B. **鳴らない。** 条件に当たっているのに飛ばない。
     気づく手段が無いのが一番こわい。

なので「当たり」と「外れ」を同じ数だけ見る。送信そのものは
偽の送信関数に差し替えて、どんな中身で何回呼ばれたかを数える。
"""
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("NOTIFY_CHECK_DIR") or tempfile.mkdtemp(prefix="notifychk")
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
import notify                                            # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


json.dump({"categories": [], "accounts": [
    {"screen_name": "shop", "display_name": "架空レコ店", "categories": []},
    {"screen_name": "other", "display_name": "別の人", "categories": []},
]}, open(os.environ["ACCOUNTS_JSON_PATH"], "w"), ensure_ascii=False)
db.init_db()
db.seed_accounts()

NOW = datetime.now(timezone.utc)
RULE_BORN = (NOW - timedelta(hours=1)).isoformat()


def add_rule(sn="shop", kw="新譜, 入荷", msg="入荷したよ",
             url="https://n8n.example.test/webhook/abcd",
             skip_rt=1, enabled=1, born=RULE_BORN):
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT INTO notify_rules (screen_name, keywords, message, webhook_url,"
        " skip_rt, enabled, created_at) VALUES (?,?,?,?,?,?,?)",
        (sn, kw, msg, url, skip_rt, enabled, born))
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def post(tid, content, sn="shop", when=None, url=None):
    return {"tweet_id": str(tid), "screen_name": sn, "content": content,
            "url": url or f"https://x.com/{sn}/status/{tid}",
            "created_at": (when or NOW).isoformat(), "media_count": 0}


class Spy:
    """送信の代わり。何回・どんな中身で呼ばれたかを覚える。"""

    def __init__(self, ok=True, detail="HTTP 200"):
        self.calls = []
        self.ok, self.detail = ok, detail

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        return self.ok, self.detail


def run(posts, sn="shop", spy=None):
    spy = spy or Spy()
    conn = db.get_conn()
    try:
        n = notify.process(conn, sn, posts, version="68", sender=spy)
    finally:
        conn.close()
    return n, spy


# ---------------------------------------------------------------------
print("== [1] ワードの当たり外れ ==")

rid = add_rule()
n, spy = run([post(1, "新譜が入荷しました")])
check("ワードが当たれば鳴る", n == 1 and len(spy.calls) == 1, f"{n}件")

n, spy = run([post(2, "今日は休みです")])
check("当たらなければ鳴らない", n == 0, f"{n}件")

n, spy = run([post(3, "ニューシングル入荷！")])
check("2つ目のワードでも鳴る（OR）", n == 1, f"{n}件")

n, spy = run([post(4, "新譜も入荷もあります")])
check("両方当たっても1回だけ", len(spy.calls) == 1, f"{len(spy.calls)}回")
check("当たったワードを両方渡す",
      spy.calls and spy.calls[0][1]["rule"]["matched"] == ["新譜", "入荷"],
      str(spy.calls[0][1]["rule"]["matched"]) if spy.calls else "")

n, spy = run([post(5, "NEW ALBUM入荷")])
check("全角カンマ区切りも効く", True)  # 下の split で見る
check("大文字小文字を区別しない",
      notify.matched_keywords("NEW ALBUM", ["new album"]) == ["new album"])
check("全角カンマで区切れる",
      notify.split_keywords("新譜，入荷、再入荷") == ["新譜", "入荷", "再入荷"],
      str(notify.split_keywords("新譜，入荷、再入荷")))

# ---------------------------------------------------------------------
print("\n== [2] 鳴りすぎない ==")

n1, spy1 = run([post(100, "新譜が入荷しました")])
n2, spy2 = run([post(100, "新譜が入荷しました")])
check("**同じ投稿では二度鳴らない**", n1 == 1 and n2 == 0, f"{n1} → {n2}")

# 他人の投稿
n, spy = run([post(101, "新譜入荷", sn="other")], sn="other")
check("別のアカウントでは鳴らない", n == 0, f"{n}件")

# ルールより前の投稿
old_post = post(102, "新譜が入荷", when=NOW - timedelta(days=3))
n, spy = run([old_post])
check("**ルールを作る前の投稿では鳴らない**", n == 0, f"{n}件")

# リポスト
n, spy = run([post(103, "RT @maker: 新譜が入荷しました")])
check("リポストでは鳴らない（既定）", n == 0, f"{n}件")
rid_rt = add_rule(kw="新譜", msg="RTも拾う", skip_rt=0)
n, spy = run([post(104, "RT @maker: 新譜です")])
check("RTも拾う設定なら鳴る", n == 1, f"{n}件")
conn = db.get_conn()
conn.execute("DELETE FROM notify_rules WHERE id=?", (rid_rt,))
conn.commit()
conn.close()

# 止めたルール
rid_off = add_rule(kw="止", msg="x", enabled=0)
n, spy = run([post(105, "止まっているはず")])
check("停止中のルールでは鳴らない", n == 0, f"{n}件")

# ---------------------------------------------------------------------
print("\n== [3] 鳴らないときに気づけるか ==")

spy = Spy(ok=False, detail="HTTP 500")
n, _ = run([post(200, "新譜入荷")], spy=spy)
check("送信に失敗したら0件と数える", n == 0, f"{n}件")
check("それでも送信は試みている", len(spy.calls) == 1, f"{len(spy.calls)}回")
rows = notify.recent(db.get_conn(), 5)
check("失敗が記録に残る",
      any(r["status"] == "error" and "500" in (r["detail"] or "") for r in rows),
      str(rows[:1]))

# 失敗した投稿は、次の巡回でも鳴らない（＝取りこぼす）。
# これは意図的。n8n が落ちている間ぶんが後からまとめて飛ぶより、
# 1通落ちるほうがまし。記録を見れば分かる。
n2, spy2 = run([post(200, "新譜入荷")])
check("失敗ぶんを勝手に再送しない", n2 == 0, f"{n2}件")

# ---------------------------------------------------------------------
print("\n== [4] n8nへ渡す中身 ==")

n, spy = run([post(300, "限定の新譜が入荷しました", url="https://x.com/shop/status/300")])
url, pay = spy.calls[0]
check("宛先はルールのURL", url == "https://n8n.example.test/webhook/abcd", url)
check("そのまま流せる文がある", "message" in pay)
check("固定文が入る", pay["message"].startswith("入荷したよ"), pay["message"][:20])
check("本文が入る", "限定の新譜" in pay["message"])
check("リンクが入る", pay["message"].endswith("https://x.com/shop/status/300"))
check("固定文は別でも渡す", pay["text"] == "入荷したよ")
check("投稿の中身を渡す", pay["post"]["tweet_id"] == "300")
check("ルールの情報を渡す", pay["rule"]["screen_name"] == "shop")
check("出どころが分かる", pay["source"] == "x-ray" and pay["version"] == "68")

long_body = "あ" * 400
n, spy = run([post(301, "新譜 " + long_body)])
body_line = spy.calls[0][1]["message"].split("\n")[1]
check("長文は切り詰める", len(body_line) <= notify.BODY_LIMIT + 2,
      f"{len(body_line)}文字")
check("切ったことが分かる", body_line.endswith("…"))

# ---------------------------------------------------------------------
print("\n== [5] ワード指定なし ==")

conn = db.get_conn()
conn.execute("UPDATE notify_rules SET enabled=0")
conn.commit()
conn.close()
rid_all = add_rule(kw="", msg="なんか投稿した")
n, spy = run([post(400, "まったく関係ない話")])
check("ワードが空なら全部鳴る", n == 1, f"{n}件")
check("当たりワードは空で渡す", spy.calls[0][1]["rule"]["matched"] == [])

# ---------------------------------------------------------------------
print("\n== [6] 画面から ==")

import web                                               # noqa: E402

cl = web.app.test_client()
h = cl.get("/manage").get_data(as_text=True)
check("管理画面に通知の節が出る", "通知（n8n → Discord）" in h)
check("**Webhook URLを平文で出さない**",
      "n8n.example.test/webhook/abcd" not in h)
check("伏せた形で出す", "****" in h)

r = cl.post("/api/notify/save", data={
    "screen_name": "@newshop", "keywords": "予約", "message": "予約開始",
    "webhook_url": "https://n8n.example.test/webhook/zzzz", "enabled": "1"}).get_json()
check("画面から追加できる", r.get("ok"), str(r))
conn = db.get_conn()
row = conn.execute("SELECT * FROM notify_rules WHERE screen_name='newshop'").fetchone()
conn.close()
check("@を外して保存する", row is not None)
check("作成時刻が入る", row and row["created_at"], str(row and row["created_at"]))

bad = cl.post("/api/notify/save", data={
    "screen_name": "x", "webhook_url": "ftp://nope"}).get_json()
check("http(s)以外のURLは断る", not bad.get("ok"), str(bad))
bad2 = cl.post("/api/notify/save", data={"screen_name": ""}).get_json()
check("アカウント名が空なら断る", not bad2.get("ok"), str(bad2))
bad3 = cl.post("/api/notify/save", data={"screen_name": "x"}).get_json()
check("新規でURLが空なら断る", not bad3.get("ok"), str(bad3))

# 更新でURLを空にしても、いまのURLが消えない
r = cl.post("/api/notify/save", data={
    "id": str(row["id"]), "screen_name": "newshop", "keywords": "予約,発売",
    "message": "予約開始", "webhook_url": "", "enabled": "1"}).get_json()
check("更新できる", r.get("ok"), str(r))
conn = db.get_conn()
row2 = conn.execute("SELECT * FROM notify_rules WHERE id=?", (row["id"],)).fetchone()
conn.close()
check("**URLを空で更新しても消えない**",
      row2["webhook_url"] == "https://n8n.example.test/webhook/zzzz",
      row2["webhook_url"])
check("他の項目は更新される", row2["keywords"] == "予約,発売", row2["keywords"])

r = cl.post("/api/notify/delete", data={"id": str(row["id"])}).get_json()
check("削除できる", r.get("ok"), str(r))

# ---------------------------------------------------------------------
print("\n== [7] 取得用プロキシを通さない ==")

# worker には X の取得を専用回線から出すための HTTP_PROXY が入っている。
# n8n は身内の宛先なので通す理由が無く、通すと **LAN内のn8nに届かない**。
# NO_PROXY は localhost と 127.0.0.1 しか見ていないので、そこには頼れない。
#
# **127.0.0.1 では試せない。** urllib はループバック宛てなら元々
# プロキシを迂回するので、直っていなくても通ってしまう（最初それで
# 素通りする検査を書いた）。LAN内のn8nと同じ条件にするため、
# ループバックでないアドレスに立てて試す。
import http.server                                       # noqa: E402
import socket                                            # noqa: E402
import threading                                         # noqa: E402
import urllib.request as _u                              # noqa: E402

_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
_s.connect(("10.255.255.255", 1))
LAN_IP = _s.getsockname()[0]
_s.close()
check("試す宛先はループバックではない",
      not _u.proxy_bypass(LAN_IP), f"{LAN_IP} は元から迂回される")

received = []


class _Catch(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        received.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer((LAN_IP, 0), _Catch)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

# ありもしないプロキシを指しておく。通してしまえば必ず失敗する
os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
os.environ["http_proxy"] = "http://127.0.0.1:9"
try:
    ok, detail = notify.post_json(f"http://{LAN_IP}:{port}/webhook/x",
                                  {"message": "test"}, timeout=5)
    check("**取得用プロキシを通さずに直接届く**", ok and received,
          f"{ok} {detail}")
finally:
    os.environ.pop("HTTP_PROXY", None)
    os.environ.pop("http_proxy", None)

# 指定したときだけ通す（出口を分けたい人のための逃げ道）
os.environ["NOTIFY_PROXY"] = "http://127.0.0.1:9"
try:
    proxies = {}
    for h in notify._opener().handlers:
        if isinstance(h, _u.ProxyHandler):
            proxies = h.proxies
    check("NOTIFY_PROXY を書けばそれを使う",
          proxies.get("http") == "http://127.0.0.1:9", str(proxies))
finally:
    os.environ.pop("NOTIFY_PROXY", None)

proxies = {}
for h in notify._opener().handlers:
    if isinstance(h, _u.ProxyHandler):
        proxies = h.proxies
check("既定ではプロキシを持たない", proxies == {}, str(proxies))
srv.shutdown()

# ---------------------------------------------------------------------
print("\n== [8] 取り込みからの通し ==")

# save_tweets が「本当に新しかったものだけ」を返すか。
# ここが緩むと、いいね数が動くたびに同じ投稿で鳴る。
import types                                             # noqa: E402
import scraper                                           # noqa: E402


class FakeTweet:
    def __init__(self, tid, text, when):
        self.id = tid
        self.rawContent = text
        self.date = when
        self.url = f"https://x.com/shop/status/{tid}"
        self.likeCount = self.retweetCount = self.replyCount = 0
        self.media = None
        self.inReplyToTweetId = None
        self.quotedTweet = None


t1 = FakeTweet(900, "新譜が入荷しました", NOW)
n1, fresh1 = scraper.save_tweets("shop", [t1])
check("初回は新規として返る", n1 == 1 and len(fresh1) == 1, f"{n1}/{len(fresh1)}")
check("通知に要る項目が揃っている",
      fresh1 and {"tweet_id", "content", "url", "created_at"} <= set(fresh1[0]),
      str(list(fresh1[0])) if fresh1 else "")

t1.likeCount = 99          # 同じ投稿をもう一度（いいね数だけ変わった）
n2, fresh2 = scraper.save_tweets("shop", [t1])
check("**2回目は新規に数えない**", n2 == 0 and fresh2 == [], f"{n2}/{len(fresh2)}")

conn = db.get_conn()
like = conn.execute("SELECT like_count FROM tweets WHERE tweet_id='900'").fetchone()[0]
conn.close()
check("それでも数字の更新は入る", like == 99, str(like))

# ---------------------------------------------------------------------
print("\n== [9] なぜ鳴ったかが残る（v70） ==")
#
# 「ワードと関係なく飛んでいる気がする」を**確かめられる**ようにする。
# 記録が無いと、設定の勘違いなのか取りこぼしなのか永久に分からない。

rid9 = add_rule(sn="shop", kw="限定, セール", msg="お知らせ")


def matched_of(tweet_id, rule_id=None):
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT matched FROM notify_log WHERE tweet_id=?"
            + (" AND rule_id=?" if rule_id else ""),
            (str(tweet_id),) + ((rule_id,) if rule_id else ())).fetchone()
    finally:
        conn.close()
    return row["matched"] if row else None


run([post(9001, "限定セールです")], sn="shop")
check("当たったワードが記録に残る", matched_of(9001, rid9) == "限定/セール",
      str(matched_of(9001, rid9)))

run([post(9002, "セールやります")], sn="shop")
check("当たった1語だけが残る", matched_of(9002, rid9) == "セール",
      str(matched_of(9002, rid9)))

# ワード無しのルール（＝全投稿が対象）は、そうと分かる形で残す。
# 「ワードを入れ忘れている」と「ワードに当たった」を見分けるため。
rid_all = add_rule(sn="other", kw="", msg="全部")
run([post(9003, "なんでもない投稿", sn="other")], sn="other")
check("ワード無しのルールは『全投稿』と残る",
      matched_of(9003, rid_all) == "全投稿", str(matched_of(9003, rid_all)))

# 状態画面に出す一覧にも載る
conn = db.get_conn()
rec = notify.recent(conn, 20)
conn.close()
check("状態画面の一覧に当たったワードが載る",
      any(r.get("matched") == "限定/セール" for r in rec),
      str([r.get("matched") for r in rec][:4]))

# 列がまだ無い古いDBでも通知は止めない（マイグレーション前に巡回が回る）
conn = db.get_conn()
conn.execute("CREATE TABLE notify_log_new (rule_id INTEGER NOT NULL,"
             " tweet_id TEXT NOT NULL, status TEXT NOT NULL, detail TEXT,"
             " sent_at TEXT, PRIMARY KEY (rule_id, tweet_id))")
conn.execute("DROP TABLE notify_log")
conn.execute("ALTER TABLE notify_log_new RENAME TO notify_log")
conn.commit()
conn.close()
# shop には前の節のルールも残っているので、件数は「1件以上」で見る
n_old, spy_old = run([post(9100, "限定です")], sn="shop")
check("matched 列が無い古いDBでも鳴る", n_old >= 1, f"{n_old}件")
conn = db.get_conn()
rec_old = notify.recent(conn, 5)
conn.close()
check("古いDBでも一覧は出る（当たったワードは空）",
      rec_old and rec_old[0].get("matched") == "",
      str(rec_old[0].get("matched")) if rec_old else "なし")

# マイグレーション10を流すと列が戻り、以後は記録される
db.init_db()
n_new, _ = run([post(9101, "セールです")], sn="shop")
check("マイグレーション後は記録が戻る",
      n_new >= 1 and matched_of(9101, rid9) == "セール",
      str(matched_of(9101, rid9)))

# ---------------------------------------------------------------------
print("\n== [10] 全部含むときだけ鳴らす（AND・v71） ==")
#
# 既定は OR のまま。「です」のような短い語を混ぜると OR では
# 丁寧語の投稿すべてに当たるので、絞りたいときに AND を選ぶ。

# 判定そのもの（当たらないときは None。空配列＝全投稿と区別する）
check("AND: 全部あれば鳴る",
      notify.rule_hits("Beatportのセールです", ["Beatport", "セール"],
                       match_all=True) == ["Beatport", "セール"])
check("AND: 1語でも欠ければ鳴らない",
      notify.rule_hits("セールです", ["Beatport", "セール"],
                       match_all=True) is None)
check("OR: 1語あれば鳴る（既定）",
      notify.rule_hits("セールです", ["Beatport", "セール"]) == ["セール"])
check("どちらでも、当たらなければ None",
      notify.rule_hits("こんにちは", ["Beatport"], match_all=True) is None
      and notify.rule_hits("こんにちは", ["Beatport"]) is None)
check("ワード無しは AND でも全投稿",
      notify.rule_hits("なんでもない投稿", [], match_all=True) == [])
check("AND でも大文字小文字は区別しない",
      notify.rule_hits("BEATPORT SALE", ["beatport", "sale"],
                       match_all=True) == ["beatport", "sale"])

# 巡回に乗せて確かめる
# 専用のアカウント名で作る。他の節のルールが混ざると件数で見られない
rid_and = add_rule(sn="andshop", kw="Beatport, セール", msg="AND",
                   born=(NOW - timedelta(hours=2)).isoformat())
conn = db.get_conn()
conn.execute("UPDATE notify_rules SET match_all=1 WHERE id=?", (rid_and,))
conn.commit()
conn.close()

n, spy = run([post(9200, "セールです", sn="andshop")], sn="andshop")
check("ANDのルールは片方だけでは鳴らない", n == 0, f"{n}件")

n, spy = run([post(9201, "Beatportでセール中", sn="andshop")], sn="andshop")
check("ANDのルールは全部そろえば鳴る", n == 1, f"{n}件")
check("当たったワードは両方残る", matched_of(9201, rid_and) == "Beatport/セール",
      str(matched_of(9201, rid_and)))
check("n8n へ当たり方も渡す",
      spy.calls and spy.calls[0][1]["rule"]["match"] == "all",
      str(spy.calls[0][1]["rule"].get("match")) if spy.calls else "")

# 既存のルールの意味を変えない（移行で勝手に AND にならないこと）
conn = db.get_conn()
row = conn.execute("SELECT match_all FROM notify_rules WHERE id=?",
                   (rid9,)).fetchone()
conn.close()
check("**前からあるルールは OR のまま**", row["match_all"] == 0,
      str(row["match_all"]))
n, spy = run([post(9202, "セールだけの投稿")], sn="shop")
check("前からあるルールは1語で鳴る", n >= 1, f"{n}件")

# **列が無い古いDBを昇格しても、前からあるルールの意味は変わらない。**
# 検査用DBは SCHEMA から作られるので match_all が最初からある＝
# マイグレーション11が走らない。ここだけは古い形に戻してから流す
# （実際に動いているDBはこの経路を通る）。
conn = db.get_conn()
conn.execute("""CREATE TABLE notify_rules_old (
    id INTEGER PRIMARY KEY AUTOINCREMENT, screen_name TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
    webhook_url TEXT NOT NULL, skip_rt INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT, last_fired_at TEXT,
    fire_count INTEGER NOT NULL DEFAULT 0)""")
conn.execute("INSERT INTO notify_rules_old (screen_name, keywords, message,"
             " webhook_url, created_at) VALUES ('oldshop','Beatport, セール',"
             "'古いルール','https://n8n.example.test/webhook/old',?)",
             ((NOW - timedelta(hours=2)).isoformat(),))
conn.execute("DROP TABLE notify_rules")
conn.execute("ALTER TABLE notify_rules_old RENAME TO notify_rules")
conn.commit()
old_id = conn.execute("SELECT id FROM notify_rules WHERE screen_name='oldshop'"
                      ).fetchone()["id"]
cols = {r["name"] for r in conn.execute("PRAGMA table_info(notify_rules)")}
conn.close()
check("（下準備）古い形のDBには match_all が無い", "match_all" not in cols,
      str(sorted(cols)))

db.init_db()                       # マイグレーション11

conn = db.get_conn()
row = conn.execute("SELECT match_all, keywords FROM notify_rules WHERE id=?",
                   (old_id,)).fetchone()
conn.close()
check("昇格しても前からあるルールは OR のまま", row["match_all"] == 0,
      str(row["match_all"]))
check("昇格でワードも消えない", row["keywords"] == "Beatport, セール",
      str(row["keywords"]))
n_old2, _ = run([post(9300, "セールやってます", sn="oldshop")], sn="oldshop")
check("昇格した古いルールは1語で鳴る（意味が変わらない）", n_old2 == 1,
      f"{n_old2}件")

# 画面から保存できる
import web                                                # noqa: E402
cl = web.app.test_client()
r = cl.post("/api/notify/save", data={
    "screen_name": "other", "keywords": "新作, 予約", "message": "AND画面",
    "webhook_url": "https://n8n.example.test/webhook/and",
    "match_all": "1", "enabled": "1"})
check("画面から AND で保存できる", r.get_json().get("ok"), str(r.get_json()))
conn = db.get_conn()
saved = conn.execute("SELECT match_all, keywords FROM notify_rules"
                     " ORDER BY id DESC LIMIT 1").fetchone()
conn.close()
check("保存した内容が AND になっている",
      saved["match_all"] == 1 and saved["keywords"] == "新作, 予約",
      f"{saved['match_all']} / {saved['keywords']}")

# チェックを外せば OR に戻る（チェックボックスは送られないと 0）
conn = db.get_conn()
last_id = conn.execute("SELECT MAX(id) FROM notify_rules").fetchone()[0]
conn.close()
r = cl.post("/api/notify/save", data={
    "id": str(last_id), "screen_name": "other", "keywords": "新作, 予約",
    "message": "AND画面", "enabled": "1"})          # match_all を送らない
check("チェックを外すと OR に戻る", r.get_json().get("ok"), str(r.get_json()))
conn = db.get_conn()
back = conn.execute("SELECT match_all FROM notify_rules WHERE id=?",
                    (last_id,)).fetchone()
conn.close()
check("OR に戻っている", back["match_all"] == 0, str(back["match_all"]))

# 画面にも当たり方が出る（編集で読み戻せること）
h = cl.get("/manage").get_data(as_text=True)
check("一覧に当たり方の札が出る", "どれか1つ" in h or "全部含む" in h)
check("編集用の値を data- で持っている", 'data-keywords="' in h
      and 'data-matchall="' in h)

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
