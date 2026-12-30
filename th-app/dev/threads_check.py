#!/usr/bin/env python3
"""
Threads 取得（v80-b1）の検査。外には出ない。

threads.com のふりをする HTTPS サーバーを手元に立て、本物の curl_cffi で
叩く。応答だけ差し替えると、クッキーの付け外しや行き先の間違いを見逃すため。
**ここで通るのは「想定した形なら読める」ところまで。** 本物の Threads が
同じ形を返すかは `th-scrape --diag` で見るしかない。
"""

import contextlib
import io
import json
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="thcheck")
os.environ["TH_DATA"] = TMP
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "TH_EXPECT_EGRESS_IP"):
    os.environ.pop(_k, None)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

from curl_cffi import CurlOpt, requests  # noqa: E402
import backfill  # noqa: E402
import client  # noqa: E402
import cron  # noqa: E402
import net  # noqa: E402
import parse  # noqa: E402
import session  # noqa: E402
import store  # noqa: E402
import targets  # noqa: E402
import th_scraper  # noqa: E402

fails = []


def check(label, cond, detail=""):
    print(f"{'OK ' if cond else 'NG '} {label}{('  ' + str(detail)) if detail != '' and not cond else ''}")
    if not cond:
        fails.append(label)


# 偽サーバーの口。見本のURLにも入れるので先に決める
_sk = socket.socket(); _sk.bind(("127.0.0.1", 0)); PORT = _sk.getsockname()[1]; _sk.close()
HOSTS = ("www.threads.com", "a.cdninstagram.com", "b.fna.fbcdn.net", "evil.test",
         "static.cdninstagram.com")

# ---- 見本の投稿 -----------------------------------------------------------
def P(code, who="taro", text="", at=1790000000, reply_to=None, share=None, **kw):
    pk = {"taro": "10", "hanako": "20", "jiro": "30"}[who]
    p = {"pk": "9" + code, "code": code, "taken_at": at, "media_type": 19,
         "caption": {"text": text or code}, "like_count": 1,
         "user": {"pk": pk, "username": who, "full_name": who.title(),
                  "profile_pic_url": f"https://a.cdninstagram.com:{PORT}/icon.jpg"},
         "text_post_app_info": {
             "direct_reply_count": 0, "is_reply": bool(reply_to),
             "reply_to_author": {"username": reply_to} if reply_to else None,
             "share_info": share or {}}}
    p.update(kw)
    return p


def T(*posts):
    return {"thread_items": [{"post": p} for p in posts]}


IMG = {"image_versions2": {"candidates": [
    {"url": f"https://a.cdninstagram.com:{PORT}/s.jpg", "width": 100, "height": 100},
    {"url": f"https://a.cdninstagram.com:{PORT}/l.jpg?x=1", "width": 900, "height": 900}]}}
VID = {"image_versions2": IMG["image_versions2"],
       "video_versions": [{"url": f"https://a.cdninstagram.com:{PORT}/v.mp4?x=1"}]}
USER = {"pk": "10", "username": "taro", "full_name": "Taro", "biography": "",
        "follower_count": 5, "text_post_app_is_private": False}

THREADS = [
    T(P("P1", text="最初"), P("P2", text="続き", reply_to="taro")),
    T(P("P3", carousel_media=[IMG, VID])),
    T(P("P4", share={"quoted_post": P("Q1", "hanako", "引用元", **IMG)})),
    T(P("X1", "jiro", "おすすめ")),
]
REPLIES = [T(P("H1", "hanako", "質問"), P("R1", text="答え", reply_to="hanako"))]
REPOSTS = [T(P("W1", at=1790000999, share={"reposted_post": P("H2", "hanako", "元の投稿")}))]

print("== 投稿の読み取り ==")
items, posts, other = parse.feed(parse.groups({"a": [{"b": THREADS}]}), "Taro", "10")
kinds = {i["code"]: i["kind"] for i in items}
check("投稿・続き・引用つきを見分ける",
      kinds == {"P1": "post", "P2": "self", "P3": "post", "P4": "post"}, kinds)
check("監視対象と関係ない投稿は保存しない", other == 1 and "X1" not in posts)
check("続きは親とスレッドを覚える",
      [(i["thread"], i["parent"]) for i in items if i["code"] == "P2"] == [("P1", "P1")])
check("引用元の中身も残す",
      posts["P4"]["quote_code"] == "Q1" and posts["Q1"]["text"] == "引用元")
check("引用元はフィードに出さない", "Q1" not in kinds)
m = posts["P3"]["media"]
check("複数枚を順番どおり、一番大きい画像で取る",
      [x["type"] for x in m] == ["image", "video"] and "/l.jpg" in m[0]["url"], m)
check("動画は表紙も持つ", m[1]["thumb"].startswith("https://"))

items, posts, _ = parse.feed(parse.groups(REPLIES), "taro", "10")
check("返信は返信先とセットで残る",
      [(i["code"], i["kind"], i["parent"]) for i in items]
      == [("H1", "context", ""), ("R1", "reply", "H1")], items)
items, posts, _ = parse.feed(parse.groups(REPOSTS), "taro", "10")
check("リポストは元の投稿者のまま、リポスト時刻で残る",
      items[0]["kind"] == "repost" and posts["H2"]["username"] == "hanako"
      and items[0]["at"] == 1790000999 and "W1" not in posts, items)
renamed = P("N1"); renamed["user"]["username"] = "taro.new"
check("改名しても本人と分かる",
      parse.feed([[renamed]], "taro", "10")[0][0]["kind"] == "post")
gone = P("G1", "hanako"); gone["user"] = None
its = parse.feed([[gone, P("R2", reply_to="hanako")]], "taro", "10")[0]
check("返信先が消えていても落ちない", [i["code"] for i in its] == ["R2"], its)
check("ファイル名に使えないコードは受けない", parse.post(P("../x")) is None)

print("\n== クッキーの取り込み ==")
NS = "# Netscape HTTP Cookie File\n"
row = "{}\tTRUE\t/\tTRUE\t0\t{}\t{}\n".format
ck, _ = session.parse_cookies_txt(
    NS + "#HttpOnly_" + row(".threads.com", "sessionid", "SECRET-TH")
    + row(".threads.com", "csrftoken", "c") + row(".threads.com", "ad_x", "z")
    + row(".instagram.com", "sessionid", "SECRET-IG"))
check("HttpOnly の sessionid を拾う", ck.get("sessionid") == "SECRET-TH", list(ck))
check("要らないクッキーは持たない", set(ck) == {"sessionid", "csrftoken"})
for bad in ("instagram.com", "evil-threads.com", "threads.com.evil.test"):
    check(f"{bad} のものは使わない", session.parse_cookies_txt(
        row("." + bad, "sessionid", "x"))[0] == {})


def run(fn, *a):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*a)
    return rc, buf.getvalue()


with open(session.COOKIES_TXT, "w") as f:
    f.write(row(".instagram.com", "sessionid", "SECRET-IG"))
rc, out = run(session.main)
check("IGのクッキーしか無ければ、そう言って断る", rc == 1 and "Instagram" in out)
with open(session.COOKIES_TXT, "w") as f:
    f.write("\ufeff#HttpOnly_" + row(".threads.com", "sessionid", "SECRET-TH")
            + row(".threads.com", "ds_user_id", "77"))
rc, out = run(session.main)
check("取り込める・値は画面に出さない", rc == 0 and "SECRET" not in out, out)
check("セッションは自分だけが読める",
      os.stat(session.SESSION_FILE).st_mode & 0o777 == 0o600)

print("\n== 偽の threads.com を叩く ==")
if not shutil.which("openssl"):
    print("NG  openssl が無いのでここから先を検査できません")
    print("=== 失敗 1件: ['openssl が無い'] ===")
    sys.exit(1)
pem, key = os.path.join(TMP, "c.pem"), os.path.join(TMP, "k.pem")
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "2", "-subj", "/CN=threads.test", "-keyout", key,
                "-out", pem], check=True, capture_output=True)
S = {"mode": "ok", "hits": [], "bad_users": (), "docs": ()}
TOK = '["LSD",[],{"token":"LSD1"},1]["DTSGInitialData",[],{"token":"DT"},2]'


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="text/html", **h):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in h.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def html(self, data, extra=TOK, **h):
        self.reply(200, "<html>" + extra + '<script type="application/json" data-sjs>'
                   + json.dumps(data) + "</script></html>", **h)

    def note(self, body=""):
        S["hits"].append({"host": self.headers["Host"], "path": self.path,
                          "cookie": self.headers.get("Cookie", ""), "body": body})

    def do_GET(self):
        self.note()
        mode = S["mode"]
        if self.headers["Host"].startswith("static."):
            return self.reply(200, '__d("%s_threadsRelayOperation",[],(function(t,n,r)'
                              '{a.exports="777"}),null);' % client.MORE["threads"][0],
                              "application/x-javascript")
        if "threads.com" not in self.headers["Host"]:
            hop = {"vid302": f"https://b.fna.fbcdn.net:{PORT}/moved.mp4",
                   "videvil": f"https://evil.test:{PORT}/moved.mp4",
                   "vidhttp": f"http://b.fna.fbcdn.net:{PORT}/moved.mp4",
                   "vidloop": "/v.mp4?again"}.get(mode)
            if "v.mp4" in self.path and hop:
                return self.reply(302, Location=hop)
            if "moved.mp4" in self.path:
                return self.reply(200, b"MOVED", "video/mp4")
            if "v.mp4" in self.path:
                return self.reply(200, b"MOVIE", "video/mp4")
            if mode == "cdn_html":
                return self.reply(200, "<html>期限切れ</html>")
            return self.reply(200, b"IMAGE", "image/jpeg")
        if self.path.startswith("/login") or self.path == "/challenge/x":
            return self.reply(200, "login")
        if mode == "429":
            return self.reply(429)
        if S.get("ghost_mode") and self.path.startswith("/@ghost"):
            if S["ghost_mode"] == "login":
                return self.reply(302, Location="/login/?next=x")
            return self.html({"user": {**USER, "username": "ghost",
                                       "text_post_app_is_private": True}})
        if any(self.path.startswith("/@" + u) for u in S["bad_users"]):
            return self.html({"x": 1})
        if mode == "404":
            return self.reply(404)
        if mode == "login":
            return self.reply(302, Location="/login/?next=x")
        if mode == "challenge":
            return self.reply(302, Location="/challenge/x")
        if mode == "loop":
            return self.reply(302, Location=self.path)
        if mode == "dead":
            return self.html({}, Set_Cookie="sessionid=; Domain=.threads.com; Path=/;"
                             " Expires=Thu, 01 Jan 1970 00:00:00 GMT")
        tab = self.path.rsplit("/", 1)[-1]
        data = {"replies": REPLIES, "reposts": REPOSTS}.get(tab, THREADS)
        if mode == "private":
            return self.html({"user": {**USER, "text_post_app_is_private": True}})
        if mode == "empty":             # リポストを一度もしていない人など
            return self.html({"user": USER, "mediaData": {
                "edges": [], "page_info": {"has_next_page": False}}})
        if mode in ("deep", "cut", "nocursor"):
            pi = {"deep": {"has_next_page": True, "end_cursor": "C1"},
                  "cut": {"has_next_page": False},
                  "nocursor": {"has_next_page": True, "end_cursor": None}}[mode]
            js = f"https://static.cdninstagram.com:{PORT}/rsrc.php/v4/a.js?x=1"
            return self.html({"user": USER, "mediaData": {
                "edges": [{"node": THREADS[0]}], "page_info": pi}},
                extra=TOK + '"' + js.replace("/", "\\/") + '"')
        if mode == "only_reco":         # おすすめだけが埋まっている画面
            return self.html({"user": USER, "x": [THREADS[3]]})
        if mode == "preload":
            return self.html({"user": USER, "expectedPreloaders": [{
                "queryName": client.TABS["threads"][1], "queryID": "4242",
                "variables": {"userID": "10"}}]})
        if mode in ("gql", "gql_err", "gql_limit"):
            return self.html({"user": USER})
        if mode == "changed":
            return self.html({"nothing": 1}, extra="")
        self.html({"user": USER, "e": data},
                  Set_Cookie="rur=NEW; Domain=.threads.com; Path=/; Secure")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.note(body)
        if S["mode"] == "gql_err":
            return self.reply(200, json.dumps({"errors": [{"message": "execution error"}]}))
        if S["mode"] == "gql_limit":
            return self.reply(200, json.dumps({"errors": [
                {"message": "Please wait a few minutes before you try again."}]}))
        if S["mode"] in ("deep", "cut", "nocursor"):
            f = parse_qs(body)
            v = json.loads(f["variables"][0])
            if "after" not in v:                    # 最初の1ページ
                pi = ({"has_next_page": True, "end_cursor": "C1"}
                      if S["mode"] == "cut" else {})
                return self.reply(200, json.dumps({"data": {"mediaData": {
                    "edges": [{"node": THREADS[0]}], "page_info": pi}}}))
            if f["doc_id"][0] not in S["docs"]:
                return self.reply(200, json.dumps(
                    {"errors": [{"message": "execution error"}]}))
            n = int(v["after"][1:])                 # C1 → B1, C2 … C3 で終わり
            if S.get("break_at") == n:
                return self.reply(429)
            return self.reply(200, json.dumps({"data": {"mediaData": {
                "edges": [{"node": T(P(f"B{n}", at=1700000000 - n * 86400))}],
                "page_info": {} if S.get("lost") else {
                    "has_next_page": n < 3, "end_cursor": f"C{n + 1}"}}}}))
        self.reply(200, "for (;;);" + json.dumps({"data": {"mediaData": {"edges": [
            {"node": t} for t in THREADS]}}}))


srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(pem, key)
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()

_real_session = net.new_session


def fake_session(use_proxy=True):
    return requests.Session(
        impersonate="chrome", verify=False, trust_env=False, timeout=10,
        http_version="v1",
        curl_options={CurlOpt.RESOLVE: [f"{h}:{PORT}:127.0.0.1" for h in HOSTS]})


net.new_session = fake_session
client.BASE = f"https://www.threads.com:{PORT}"
_init = client.Client.__init__
client.Client.__init__ = lambda self, c=None, sleep=None: _init(self, c, (0, 0))


def go(mode, *argv):
    S["mode"], S["hits"] = mode, []
    clear()                     # 休みの検査は別にやる。ここでは持ち越さない
    return run(th_scraper.main, list(argv))


def clear():
    c = store.connect()
    store.clear_rest(c, "all", "login")
    c.close()


def ex(sql, *a):
    c = store.connect()
    with c:
        c.execute(sql, a)
    c.close()


def q(sql, *a):
    c = store.connect()
    try:
        return [tuple(r) for r in c.execute(sql, a)]
    finally:
        c.close()


rc, out = go("ok", "@taro", "--diag")
check("診断だけなら保存しない", rc == 0 and q(
    "SELECT (SELECT COUNT(*) FROM posts) + (SELECT COUNT(*) FROM feed)"
    " + (SELECT COUNT(*) FROM scrape_log)") == [(0,)], out)
check("診断に秘密の値を出さない",
      not any(w in out for w in ("SECRET", "LSD1", "DT\"")), out)

rc, out = go("ok", "--login", "taro")
check("3つのタブを1回ずつ見るだけで済む",
      rc == 0 and [h["path"] for h in S["hits"]]
      == ["/@taro", "/@taro/replies", "/@taro/reposts"], [h["path"] for h in S["hits"]])
check("ログインのクッキーを送る", all("SECRET-TH" in h["cookie"] for h in S["hits"]))
check("4種類とも保存される",
      dict(q("SELECT kind, COUNT(*) FROM feed GROUP BY kind"))
      == {"post": 3, "self": 1, "reply": 1, "context": 1, "repost": 1},
      q("SELECT kind, COUNT(*) FROM feed GROUP BY kind"))
check("サーバーが更新したクッキーを引き継ぐ", session.load().get("rur") == "NEW")
check("引き継いでも元の値は残る", session.load().get("ds_user_id") == "77")
n = q("SELECT COUNT(*) FROM posts")
rc, out = go("ok", "taro")
check("2回目は増えない", q("SELECT COUNT(*) FROM posts") == n and "新規 0件" in out)

rc, out = go("cdn_html", "taro", "--media", "--tabs", "threads")
check("画像でない応答は保存しない",
      not any(f.endswith("l.jpg") or f == "P3_1.jpg" for f in os.listdir(store.MEDIA_DIR)),
      os.listdir(store.MEDIA_DIR))
rc, out = go("ok", "taro", "--media", "--tabs", "threads")
check("画像・動画・表紙が残る",
      {"P3_1.jpg", "P3_2.mp4", "P3_2_thumb.jpg", "Q1_1.jpg"}
      <= set(os.listdir(store.MEDIA_DIR)), os.listdir(store.MEDIA_DIR))
cdn = [h for h in S["hits"] if "cdninstagram" in h["host"]]
check("CDN にはクッキーを渡さない", cdn and not any(h["cookie"] for h in cdn))
go("ok", "taro", "--media", "--tabs", "threads")
check("落としたものは落とし直さない",
      not [h for h in S["hits"] if "cdninstagram" in h["host"]])
for u in ("https://evil.test/a.jpg", "http://a.cdninstagram.com/a.jpg",
          "https://cdninstagram.com.evil.test/a.jpg"):
    try:
        store._fetch(None, u, os.path.join(TMP, "z"), "image/")
        ok = False
    except ValueError:
        ok = True
    except Exception:
        ok = False
    check(f"CDN 以外は踏まない: {u}", ok)

# 動画だけ配信元へ回される（v80-b1 の実機テストで全部落とせなかった）
MP4 = os.path.join(store.MEDIA_DIR, "P3_2.mp4")
for mode, word in (("videvil", "evil.test"), ("vidhttp", "http://"),
                   ("vidloop", "転送が多すぎる")):
    if os.path.exists(MP4):
        os.remove(MP4)
    rc, out = go(mode, "taro", "--media", "--tabs", "threads")
    check(f"{mode}: 追わずに理由を出す",
          not os.path.exists(MP4) and word in out
          and not [h for h in S["hits"] if "evil" in h["host"]]
          and len([h for h in S["hits"] if "v.mp4" in h["path"]]) <= 4, out)
rc, out = go("vid302", "taro", "--media", "--tabs", "threads")
check("前回落とせなかった動画を、転送先から落とす",
      os.path.exists(MP4) and open(MP4, "rb").read() == b"MOVED", out)
check("転送先にもクッキーを渡さない",
      [h["cookie"] for h in S["hits"] if "fbcdn" in h["host"]] == [""], S["hits"])

rc, out = go("gql", "--login", "taro", "--tabs", "threads", "--diag")
sent = parse_qs(S["hits"][-1]["body"])
check("画面に無ければ問い合わせで取る",
      rc == 0 and "graphql" in out and "'投稿': 3" in out, out)
check("予備の doc_id と本人の番号を使う",
      sent["doc_id"] == [client.TABS["threads"][2]]
      and json.loads(sent["variables"][0])["userID"] == "10"
      and sent["fb_dtsg"] == ["DT"] and sent["av"] == ["77"])
go("preload", "--login", "taro", "--tabs", "threads", "--diag")
check("ページに書かれた doc_id を優先する",
      parse_qs(S["hits"][-1]["body"])["doc_id"] == ["4242"])
rc, out = go("only_reco", "--login", "taro", "--tabs", "threads", "--diag")
check("おすすめだけの画面を「取れた」と間違えない", "経路: graphql" in out, out)

print("\n== 失敗のしかた ==")
for mode, word in (("429", "429"), ("login", "ログイン画面"),
                   ("challenge", "本人確認"), ("loop", "転送が"),
                   ("dead", "無効"),
                   ("gql_limit", "アクセス過多")):
    before = open(session.SESSION_FILE).read()
    rc, out = go(mode, "--login", "taro", "hanako")
    names = {h["path"] for h in S["hits"] if "/@" in h["path"]}
    check(f"{mode}: その場で全部やめる", rc == 1 and names == {"/@taro"}
          and word in out and "打ち切り" in out, (names, out))
    check(f"{mode}: セッションを壊さない",
          session.load()["sessionid"] == "SECRET-TH", before[:0])
rc, out = go("changed", "--login", "taro", "--tabs", "threads")
check("画面の形が変わったら失敗と言う", rc == 1 and "プロフィールが読めません" in out, out)
rc, out = go("gql_err", "--login", "taro", "--tabs", "threads")
check("doc_id が古いときはそう言う", rc == 1 and "doc_id" in out, out)
rc, out = go("private", "taro", "--tabs", "threads")
check("非公開アカウントだと分かる", rc == 1 and "非公開" in out, out)
rc, out = go("404", "taro")
check("居ない人は1回で諦める", rc == 1 and len(S["hits"]) == 1, S["hits"])
check("失敗が記録に残る", q("SELECT COUNT(*) FROM scrape_log WHERE status='error'")[0][0] >= 8)

rc, out = go("ok", "taro", "--tabs", "threads")
check("既定ではクッキーを送らない",
      rc == 0 and not any(h["cookie"] for h in S["hits"]), S["hits"])
rc, out = go("changed", "taro", "--tabs", "threads")
check("ログインなしの0件を成功にしない", rc == 1 and "見つかりません" in out, out)
rc, out = go("only_reco", "taro", "--tabs", "threads")
check("本人の投稿が無い画面を成功にしない", rc == 1 and "読めませんでした" in out, out)
rc, out = go("empty", "taro", "--tabs", "reposts")
check("本当に空のタブは失敗にしない", rc == 0 and "0件" in out, out)
S["hits"] = []
check("変なユーザー名は送らない", go("ok", "../x")[0] == 2 and not S["hits"])
check("一度に5人まで", go("ok", *["taro"] * 6)[0] == 2 and not S["hits"])

print("\n== 休み ==")
S["mode"], S["hits"] = "dead", []
clear(); rc, out = run(th_scraper.main, ["taro", "--login"])
check("ログインが死んだら、休むのはログインを使う取得だけ",
      [r[0] for r in q("SELECT key FROM meta WHERE key LIKE 'rest%'")] == ["rest_login"], out)
S["mode"], S["hits"] = "ok", []
rc, out = run(th_scraper.main, ["taro", "--login"])
check("休み中はログインで触らない", rc == 1 and not S["hits"] and "休み中" in out, out)
rc, out = run(th_scraper.main, ["taro"])
check("ログインなしは動き続ける", rc == 0 and len(S["hits"]) == 3, out)
with open(session.COOKIES_TXT, "w") as f:
    f.write("#HttpOnly_" + row(".threads.com", "sessionid", "SECRET-TH")
            + row(".threads.com", "ds_user_id", "77"))
run(session.main)
check("クッキーを入れ直すと休みが終わる", not q("SELECT 1 FROM meta WHERE key='rest_login'"))
S["mode"] = "429"
run(th_scraper.main, ["taro"])
S["mode"], S["hits"] = "ok", []
rc, out = run(th_scraper.main, ["taro"])
check("429のあとは全部休む", rc == 1 and not S["hits"], out)
clear()

print("\n== 監視対象 ==")
rc, out = run(targets.main, ["add", "@Taro", "hanako", "ghost"])
check("登録できる（大文字と@は揃える）",
      [r[0] for r in q("SELECT username FROM targets ORDER BY 1")]
      == ["ghost", "hanako", "taro"], out)
check("変な名前は断る", run(targets.main, ["add", "../x"])[0] == 1)
igd = os.path.join(TMP, "ig")
os.makedirs(igd)
targets.IG_DIR = igd
check("IGのDBが無ければ断る・空のDBを作らない",
      run(targets.main, ["import-ig"])[0] == 1 and os.listdir(igd) == [])
ic = sqlite3.connect(os.path.join(igd, "insta_ray.db"))
ic.execute("CREATE TABLE accounts (username TEXT, is_target INT, is_enabled INT,"
           " categories_json TEXT)")
ic.executemany("INSERT INTO accounts VALUES (?,?,?,?)",
               [("taro", 1, 1, '["art"]'), ("jiro", 1, 1, None),
                ("hanako", 1, 1, '["news"]'),
                ("coauthor", 0, 1, None), ("off", 1, 0, None)])
ic.commit()
ic.close()
ex("UPDATE targets SET categories='[\"gadget\"]' WHERE username='hanako'")
rc, out = run(targets.main, ["import-ig"])
check("IGの監視対象だけを取り込む・二重に登録しない",
      rc == 0 and {r[0] for r in q("SELECT username FROM targets")}
      == {"taro", "hanako", "ghost", "jiro"} and "1人を追加" in out, out)
check("カテゴリも写す・こちらで付けたものは変えない",
      dict(q("SELECT username, categories FROM targets"))
      == {"taro": '["art"]', "hanako": '["gadget"]', "ghost": "[]", "jiro": "[]"},
      q("SELECT username, categories FROM targets"))
run(targets.main, ["remove", "jiro"])
n = q("SELECT COUNT(*) FROM feed WHERE target='taro'")
run(targets.main, ["remove", "taro"])
check("外しても保存済みは残る",
      n[0][0] > 0 and q("SELECT COUNT(*) FROM feed WHERE target='taro'") == n)
run(targets.main, ["add", "taro"])
run(targets.main, ["pause", "hanako"])

# b3 の DB（列が少ない）を同じ中身で作り直す。途中で store を通すと表が
# 作り直されるので、素の接続で一気にやる
rc_ = sqlite3.connect(store.DB_PATH)
with rc_:
    rows_ = rc_.execute("SELECT username, enabled, added_at FROM targets").fetchall()
    rc_.execute("DROP TABLE targets")
    rc_.execute("CREATE TABLE targets (username TEXT PRIMARY KEY,"
                " enabled INTEGER NOT NULL DEFAULT 1, note TEXT NOT NULL DEFAULT '',"
                " missing INTEGER NOT NULL DEFAULT 0, last_ok TEXT, last_error TEXT,"
                " added_at TEXT NOT NULL)")
    rc_.executemany("INSERT INTO targets (username, enabled, added_at)"
                    " VALUES (?,?,?)", rows_)
rc_.close()
check("b3 で作った DB にも列が足される・中身は残る",
      q("SELECT username, enabled, categories, muted FROM targets ORDER BY 1")
      == [("ghost", 1, "[]", 0), ("hanako", 0, "[]", 0), ("taro", 1, "[]", 0)],
      q("SELECT * FROM targets"))

print("\n== 定期巡回 ==")


def cycle(mode, bad=()):
    S.update(mode=mode, hits=[], bad_users=bad)
    try:
        return run(cron.run_once)
    finally:
        S["bad_users"] = ()


os.environ["TH_MEDIA"] = "image"
shutil.rmtree(store.MEDIA_DIR)
(ok, total), out = cycle("ok", ("ghost",))
check("休止中の人は見に行かない", (ok, total) == (1, 2)
      and not [h for h in S["hits"] if "hanako" in h["path"]], out)
check("巡回はログインを使わない", S["hits"] and not any(
    w in h["cookie"] for h in S["hits"] for w in ("SECRET", "sessionid", "ds_user")))
check("アイコンと名前を覚える",
      q("SELECT full_name, avatar FROM targets WHERE username='taro'")
      == [("Taro", "avatar_taro.jpg")]
      and os.path.exists(os.path.join(store.MEDIA_DIR, "avatar_taro.jpg")),
      q("SELECT full_name, avatar FROM targets"))
cycle("ok", ("ghost",))
check("アイコンは毎回は取り直さない", not [h for h in S["hits"] if "icon" in h["path"]])
check("image なら動画本体は落とさず表紙だけ",
      {"P3_1.jpg", "P3_2_thumb.jpg"} <= set(os.listdir(store.MEDIA_DIR))
      and "P3_2.mp4" not in os.listdir(store.MEDIA_DIR), os.listdir(store.MEDIA_DIR))
os.environ["TH_MEDIA"] = "none"
check("居ない人には1回しか聞かない",
      len([h for h in S["hits"] if "ghost" in h["path"]]) == 1)
on = "SELECT username FROM targets WHERE enabled=1 ORDER BY 1"
for _ in range(4):
    cycle("changed")
check("全滅が続いても誰も休みにしない（相手側の変更かもしれない）",
      q(on) == [("ghost",), ("taro",)], q(on))
cycle("ok", ("ghost",))
cycle("ok", ("ghost",))
check("Threadsに居ない人は3回で休みになる", q(on) == [("taro",)], q(on))
for mode, word in (("login", "見つからない"), ("private", "非公開")):
    run(targets.main, ["resume", "ghost"])
    S["ghost_mode"] = mode
    for _ in range(3):
        cycle("ok")
    n = len([h for h in S["hits"] if "ghost" in h["path"]])
    note = q("SELECT note FROM targets WHERE username='ghost'")[0][0]
    check(f"{mode}: 1回だけ見て、3周で休みにする", n == 1 and word in note, (n, note))
S["ghost_mode"] = None
run(targets.main, ["add", "jiro"])
ex("UPDATE targets SET last_ok=? WHERE username='jiro'", store.now())
for _ in range(4):
    cycle("ok", ("jiro",))
check("一度でも取れた人は自動で休みにしない", ("jiro",) in q(on), q(on))
run(targets.main, ["remove", "jiro"])
rc, out = run(targets.main, ["list"])
check("一覧に理由が出る", "自動で休止" in out, out)

ex("DELETE FROM meta")
c = store.connect()
check("初回はすぐ始める", cron.wait_left(c) == 0)
store.set_meta(c, "last_run", time.time() - 60)
check("再起動しても間隔を守る", 10000 < cron.wait_left(c) < 10800, cron.wait_left(c))
store.set_meta(c, "last_run", 0)
store.rest(c, "all")
check("休み中は巡回しない", cron.wait_left(c) > 80000)
store.clear_rest(c, "all")
store.rest(c, "login")
check("ログイン側の休みは巡回に響かない", cron.wait_left(c) == 0)
c.close()
clear()
for v, want in (("60", 3600), ("あ", 10800), ("", 10800), ("7200", 7200)):
    os.environ["TH_INTERVAL"] = v
    check(f"TH_INTERVAL={v or '空'} → {want}秒", cron.interval() == want)

print("\n== 深堀り ==")


def dig(mode, *argv, **kw):
    S.update({"mode": mode, "hits": [], "break_at": None, "lost": False,
              "docs": (client.MORE["threads"][1],), **kw})
    return run(backfill.main, ["taro", "--tabs", "threads", *argv])


bf = "SELECT cursor, done, pages FROM backfill WHERE target='taro' AND tab='threads'"
rc, out = dig("deep", "--pages", "2")
check("ログインを使う",
      rc == 0 and S["hits"] and all("SECRET-TH" in h["cookie"] for h in S["hits"]), out)
check("途中で止まり、続きの位置を覚える", q(bf) == [("C2", 0, 2)], (q(bf), out))
rc, out = dig("deep", break_at=3)
check("429なら、取れた所までを覚えて打ち切る",
      rc == 1 and q(bf) == [("C3", 0, 3)] and "打ち切り" in out, (q(bf), out))
clear()
rc, out = dig("deep")
check("続きから最後まで取る", rc == 0 and q(bf) == [("", 1, 4)]
      and q("SELECT COUNT(*) FROM posts WHERE code IN ('B1','B2','B3')") == [(3,)],
      (q(bf), out))
check("どこまでさかのぼったか分かる", "2023/11/12" in run(backfill.main, ["--list"])[1],
      run(backfill.main, ["--list"])[1])
rc, out = dig("deep")
check("完了済みなら Threads に触らない", rc == 0 and not S["hits"], out)
rc, out = dig("cut", "--restart")
check("画面が「続きなし」でも数件で完了にしない",
      rc == 0 and q(bf) == [("", 1, 4)], (q(bf), out))
rc, out = dig("nocursor", "--restart")
check("終わりか分からないときは完了にしない", rc == 1 and q(bf)[0][1] == 0, (q(bf), out))
rc, out = dig("deep", "--restart", lost=True)
check("途中で続きの印が欠けても完了にしない",
      rc == 1 and q(bf)[0][:2] == ("C1", 0), (q(bf), out))
rc, out = dig("deep", "--restart", docs=("777",))
check("doc_id が変わっていたら探し直して続ける",
      rc == 0 and q(bf)[0][1] == 1 and "新しい doc_id" in out, (q(bf), out))
check("JS を探すときはクッキーを付けない",
      [h["cookie"] for h in S["hits"] if h["host"].startswith("static.")] == [""], S["hits"])
rc, out = dig("deep", "--restart", docs=())
check("見つけても通らなければ、続きの位置を保って失敗と言う",
      rc == 1 and "doc_id" in out and q(bf)[0][:2] == ("C1", 0), (q(bf), out))
os.rename(session.SESSION_FILE, session.SESSION_FILE + ".x")
rc, out = dig("deep")
check("ログイン情報が無ければ始めない", rc == 1 and not S["hits"], out)
os.rename(session.SESSION_FILE + ".x", session.SESSION_FILE)
check("ページ数の上限", dig("deep", "--pages", "51")[0] == 2)

print("\n== 出口 ==")
net.new_session = _real_session
_ip = net._ip


def egress(via, direct, expected="203.0.113.10", proxy="http://127.0.0.1:9"):
    os.environ["HTTPS_PROXY"] = proxy
    net._ip = lambda use_proxy=True: via if use_proxy else direct
    try:
        return net.check_egress(expected)["verdict"]
    finally:
        net._ip = _ip
        os.environ.pop("HTTPS_PROXY")


check("期待どおり", egress("203.0.113.10", None) == "match")
check("回線のIPが変わっただけなら続ける",
      egress("203.0.113.9", "198.51.100.1") == "proxy_ip_changed")
check("迂回は止める", egress("203.0.113.9", "203.0.113.9") == "bypassed")
check("判定できなければ止める", egress("203.0.113.9", None) == "undetermined")
check("IPが取れなければ止める", egress(None, None) == "unreachable")
check("プロキシ未設定は止める", egress("203.0.113.9", None, proxy="") == "no_proxy")

net.check_egress, _ce = (lambda expected=None: {
    "ok": False, "verdict": "bypassed", "reason": "迂回"}), net.check_egress
net.new_session = fake_session      # 通信はできる状態で、触らないことを見る
rc, out = go("ok", "taro")
check("迂回していたら Threads に触らない", rc == 1 and not S["hits"], out)
net.check_egress = _ce
rc, out = go("ok", "taro")
check("（下準備）迂回していなければ触る", len(S["hits"]) == 3, S["hits"])
net.new_session = _real_session

# 本物のセッションが、渡したプロキシを実際に通るか
seen = []


class PX(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "12")
        self.end_headers()
        self.wfile.write(b"203.0.113.10")


px = ThreadingHTTPServer(("127.0.0.1", 0), PX)
threading.Thread(target=px.serve_forever, daemon=True).start()
os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{px.server_port}"
net.IP_URL = "http://ip.test/"
check("設定したプロキシを実際に通る", net._ip() == "203.0.113.10" and len(seen) == 1, seen)
check("比較用の直接接続はプロキシを通らない", net._ip(False) is None and len(seen) == 1)
os.environ.pop("HTTPS_PROXY")

print("\n== 置き方 ==")
root = os.path.join(HERE, "..", "..")
dc = open(os.path.join(root, "docker-compose.yml"), encoding="utf-8").read()
base = dc.split("x-th-worker-base:", 1)[1].split("\nservices:", 1)[0]
check("既定では起動しない", 'profiles: ["th-tools"]' in base)
check("道具は常駐しない", 'restart: "no"' in base)
check("X・IG と同じ出口を使う",
      'HTTPS_PROXY: "${PROXY_URL:-}"' in base
      and 'TH_EXPECT_EGRESS_IP: "${EXPECTED_EGRESS_IP:-}"' in base)
check("X・IG のデータを触れない", base.count(":/") == 1 and "./th-data:/data" in base)
cr = dc.split("\n  th-cron:\n", 1)[1].split("\n  th-", 1)[0]
check("巡回は明示しないと始まらない", 'profiles: ["th-cron"]' in cr)
check("巡回は落ちても戻る", "restart: unless-stopped" in cr)
im = dc.split("\n  th-import-ig:\n", 1)[1].split("\n  th-", 1)[0]
check("IGのDBは読み取り専用で見せる", ":/ig-data:ro" in im)

srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)
print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
