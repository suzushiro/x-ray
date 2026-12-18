"""検証専用: Tumblr直接投稿（OAuth1）。モックAPIサーバーに対して実HTTPで確認する。"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / ".." / "app"))

BASE = "/tmp/xtumblr"
os.environ.update({
    "DB_PATH": f"{BASE}/data.db", "IMAGES_DIR": f"{BASE}/images",
    "CACHE_DIR": f"{BASE}/cache", "TWITTER_COOKIES_FILE": f"{BASE}/c.txt",
    "ACCOUNTS_JSON_PATH": f"{BASE}/a.json", "PERSIST_CATEGORIES": "illustrator",
    "TUMBLR_ACCOUNTS_FILE": f"{BASE}/tumblr_accounts.json",
    "TUMBLR_CONSUMER_KEY": "ck_test", "TUMBLR_CONSUMER_SECRET": "cs_test",
})
# 前回の残骸があると「未設定なら is_configured=False」が落ちる。
# 毎回まっさらから始める（2回目以降の実行で偽の失敗を出さないため）。
import shutil
shutil.rmtree(BASE, ignore_errors=True)
for d in (BASE, f"{BASE}/images", f"{BASE}/cache"):
    os.makedirs(d, exist_ok=True)


fails = []


def check(label, cond, detail=""):
    print(f"{'OK ' if cond else 'NG '} {label}{('  ' + detail) if detail else ''}")
    if not cond:
        fails.append(label)


# ---- モックTumblr API -----------------------------------------------------
CALLS = []
# 要素を1つ積むと、次のPOSTを1回だけ失敗させる。
# 「投稿に失敗したときは覚えない」を確かめるために使う。
FAIL_NEXT = []


class MockAPI(BaseHTTPRequestHandler):
    def _json(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.endswith("/user/info"):
            CALLS.append({"path": self.path, "auth": self.headers.get("Authorization", ""),
                          "ua": self.headers.get("User-Agent", "")})
            return self._json(200, {"meta": {"status": 200},
                                    "response": {"user": {"blogs": [{"name": "mainblog"},
                                                                    {"name": "other"}]}}})
        self._json(404, {"meta": {"status": 404}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        rec = {"path": self.path, "auth": self.headers.get("Authorization", ""),
               "ua": self.headers.get("User-Agent", ""),
               "ctype": self.headers.get("Content-Type", ""), "body": body}
        CALLS.append(rec)
        if FAIL_NEXT:
            FAIL_NEXT.pop()
            return self._json(500, {"meta": {"status": 500, "msg": "Server Error"},
                                    "response": {"errors": ["テスト用の失敗"]}})
        if "/blog/failblog/post" in self.path:
            return self._json(400, {"meta": {"status": 400, "msg": "Bad Request"},
                                    "response": {"errors": ["画像が不正です"]}})
        self._json(201, {"meta": {"status": 201},
                         "response": {"id": 12345, "id_string": "12345"}})

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 5391), MockAPI)
threading.Thread(target=srv.serve_forever, daemon=True).start()

import tumblr_client
tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753"
    "de0000000c4944415408d763f8cfc0000003010100b5dcb0a20000000049454e44ae426082")

for n in ("a.jpg", "b.jpg"):
    with open(f"{BASE}/images/{n}", "wb") as f:
        f.write(PNG)

print("== アカウント設定の読み書き ==")
check("未設定なら is_configured=False", not tumblr_client.is_configured())

tumblr_client.save_accounts([
    {"label": "main", "blog": "mainblog", "token": "t1", "secret": "s1"},
    {"label": "sub", "blog": "subblog", "token": "t2", "secret": "s2"},
])
check("2アカウント読める", len(tumblr_client.load_accounts()) == 2)
check("設定済みになる", tumblr_client.is_configured())
check("パーミッションが600",
      oct(os.stat(os.environ["TUMBLR_ACCOUNTS_FILE"]).st_mode)[-3:] == "600")

pub = tumblr_client.public_accounts()
check("公開用にトークンを含めない",
      all("token" not in a and "secret" not in a for a in pub), str(pub))
check("labelで引ける", tumblr_client.find_account("sub")["blog"] == "subblog")
check("blog名でも引ける", tumblr_client.find_account("mainblog")["label"] == "main")
check("未指定なら先頭", tumblr_client.find_account("")["label"] == "main")
check("不明なlabelはNone", tumblr_client.find_account("nope") is None)

print("\n== 認証ヘッダ ==")
CALLS.clear()
v = tumblr_client.verify(tumblr_client.find_account("main"))
check("verify成功", v.get("ok"), str(v))
check("ブログ一覧を返す", v.get("blogs") == ["mainblog", "other"], str(v.get("blogs")))
check("OAuth1署名が付く", CALLS and CALLS[0]["auth"].startswith("OAuth "), CALLS[0]["auth"][:40])
check("HMAC-SHA1", "HMAC-SHA1" in CALLS[0]["auth"])
check("User-Agentが一定", CALLS[0]["ua"] == tumblr_client.USER_AGENT, CALLS[0]["ua"])

print("\n== 投稿 ==")
CALLS.clear()
acc = tumblr_client.find_account("main")
r = tumblr_client.create_photo_post(
    acc, [f"{BASE}/images/a.jpg", f"{BASE}/images/b.jpg"],
    caption="<a href='https://x.com/a/status/1'>@alice</a>",
    tags=["art", "test"], state="draft", source_url="https://x.com/a/status/1")
check("投稿成功", r.get("ok"), str(r))
check("post_idを返す", r.get("id") == "12345", str(r.get("id")))
body = CALLS[0]["body"]
check("multipartで送る", "multipart/form-data" in CALLS[0]["ctype"], CALLS[0]["ctype"])
check("画像2枚が data[0]/data[1]", b'name="data[0]"' in body and b'name="data[1]"' in body)
check("画像の実バイナリが乗る", PNG[:8] in body)
check("type=photo", b"photo" in body)
check("stateが渡る", b"draft" in body)
check("tagsがカンマ区切り", b"art,test" in body)
check("source_urlが渡る", b"https://x.com/a/status/1" in body)
check("正しいブログに投稿", "/blog/mainblog/post" in CALLS[0]["path"], CALLS[0]["path"])

print("\n== 異常系 ==")
r = tumblr_client.create_photo_post(acc, [])
check("画像0枚は失敗", not r.get("ok"), str(r))
r = tumblr_client.create_photo_post(acc, [f"{BASE}/images/nope.jpg"])
check("存在しない画像は失敗", not r.get("ok") and "見つかりません" in r.get("error", ""), str(r))
r = tumblr_client.create_photo_post(acc, [f"{BASE}/images/a.jpg"], state="bogus")
check("不正なstateは失敗", not r.get("ok"), str(r))
bad = {"label": "x", "blog": "failblog", "token": "t", "secret": "s"}
r = tumblr_client.create_photo_post(bad, [f"{BASE}/images/a.jpg"])
check("APIエラーを拾う", not r.get("ok") and "400" in r.get("error", ""), str(r))

print("\n== web エンドポイント ==")
import db
db.init_db()
conn = db.get_conn()
conn.execute("INSERT OR REPLACE INTO accounts (screen_name,display_name,categories)"
             " VALUES ('alice','Alice','[\"illustrator\"]')")
conn.execute("""INSERT OR REPLACE INTO tweets (tweet_id,screen_name,content,created_at,url,
             media_json,local_media_json,fetched_at)
             VALUES ('t1','alice','x','2026-01-01T00:00:00+00:00',
             'https://x.com/alice/status/t1',?,?,'x')""",
             (json.dumps(["https://p/a.jpg", "https://p/b.jpg"]),
              json.dumps(["/images/a.jpg", "/images/b.jpg"])))
conn.commit()
conn.close()

import web
web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"
c = web.app.test_client()

r = c.get("/api/tumblr/accounts").get_json()
check("アカウント一覧API", r.get("enabled") and len(r.get("accounts", [])) == 2, str(r))
check("一覧にトークンが無い",
      all("token" not in a for a in r.get("accounts", [])), str(r.get("accounts")))

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "sub",
                                     "caption": "@alice", "tags": "art",
                                     "state": "private"}).get_json()
check("投稿API成功", r.get("ok"), str(r))
check("枚数を返す", r.get("count") == 2, str(r))
check("指定アカウントに投稿", "/blog/subblog/post" in CALLS[0]["path"], CALLS[0]["path"])
check("キャプションが元投稿リンクになる",
      b"https://x.com/alice/status/t1" in CALLS[0]["body"])

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "indices": "1"}).get_json()
check("indices指定で1枚だけ", r.get("count") == 1, str(r))
check("data[1]は送られない", b'name="data[1]"' not in CALLS[0]["body"])

check("tweet_idなしは400",
      c.post("/api/tumblr/post", data={}).status_code == 400)
check("不明アカウントは400",
      c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "zzz"}).status_code == 400)
check("不正stateは400",
      c.post("/api/tumblr/post", data={"tweet_id": "t1", "state": "bogus"}).status_code == 400)
check("存在しない投稿は400",
      c.post("/api/tumblr/post", data={"tweet_id": "zzz"}).status_code == 400)

print("\n== タグ変換 ==")
check("ギャル→girl", web.map_tags(["ギャル"]) == ["girl"], str(web.map_tags(["ギャル"])))
check("他はそのまま", web.map_tags(["illustrator"]) == ["illustrator"])
check("混在", web.map_tags(["ギャル", "photographer"]) == ["girl", "photographer"],
      str(web.map_tags(["ギャル", "photographer"])))
check("空リスト", web.map_tags([]) == [])
check("Noneでも落ちない", web.map_tags(None) == [])

# 変換表は環境変数で差し替えられる。
#
# 変換表は presenters.py が import 時に読む。web を reload しても
# presenters は sys.modules から再利用されるので**古い値が残る**。
# 設定を持つモジュールから順に reload すること（これで一度落とした）。
import importlib


def _reload_with_env():
    importlib.reload(web.presenters)
    importlib.reload(web)
    web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"

os.environ["TUMBLR_TAG_MAP"] = '{"ギャル":"gal","R18":"nsfw","news":""}'
_reload_with_env()
check("環境変数で上書きできる", web.map_tags(["ギャル"]) == ["gal"], str(web.map_tags(["ギャル"])))
check("空文字指定でタグから除外", web.map_tags(["news", "art"]) == ["art"],
      str(web.map_tags(["news", "art"])))
check("変換後の重複を潰す", web.map_tags(["R18", "nsfw"]) == ["nsfw"],
      str(web.map_tags(["R18", "nsfw"])))

os.environ["TUMBLR_TAG_MAP"] = "これはJSONではない"
_reload_with_env()
check("不正なJSONでも既定値で動く", web.map_tags(["ギャル"]) == ["girl"],
      str(web.map_tags(["ギャル"])))

del os.environ["TUMBLR_TAG_MAP"]
_reload_with_env()
c = web.app.test_client()

print("\n== タグがボタンに埋まるか ==")
import base64 as _b64
conn = db.get_conn()
conn.execute("UPDATE accounts SET categories=? WHERE screen_name='alice'",
             (json.dumps(["ギャル", "illustrator"], ensure_ascii=False),))
conn.commit(); conn.close()
html2 = c.get("/").get_data(as_text=True)
import re as _re
m = _re.search(r'data-cats="([^"]*)"', html2)
check("data-cats がある", bool(m))
if m:
    decoded = json.loads(_b64.b64decode(m.group(1)).decode("latin1"))
    check("ギャルがgirlになっている", decoded == ["girl", "illustrator"], str(decoded))
    check("base64がASCIIのみ（atob安全）",
          all(ord(ch) < 128 for ch in m.group(1)))

print("\n== ブックマークからの投稿 ==")
conn = db.get_conn()
conn.execute("DELETE FROM bookmarks")
# (a) tweets にも存在する投稿
conn.execute("""INSERT INTO bookmarks (tweet_id,screen_name,display_name,content,
             created_at,url,media_json,local_media_json,categories,bookmarked_at)
             VALUES ('t1','alice','Alice','x','2026-01-01T00:00:00+00:00',
             'https://x.com/alice/status/t1',?,?,?,'x')""",
             (json.dumps(["https://p/a.jpg", "https://p/b.jpg"]),
              json.dumps(["/images/a.jpg", "/images/b.jpg"]),
              json.dumps(["illustrator"])))
# (b) tweets には無く、ブックマークにだけ残っている投稿
conn.execute("""INSERT INTO bookmarks (tweet_id,screen_name,display_name,content,
             created_at,url,media_json,local_media_json,categories,bookmarked_at)
             VALUES ('bmonly','bob','Bob','y','2026-01-01T00:00:00+00:00',
             'https://x.com/bob/status/bmonly',?,?,?,'x')""",
             (json.dumps(["https://p/a.jpg"]),
              json.dumps(["/images/a.jpg"]),
              json.dumps(["ギャル"])))
conn.commit()
conn.close()

bm = c.get("/bookmarks").get_data(as_text=True)
check("ブックマークにボタンが出る", bm.count('onclick="openTumblrShare') == 2,
      str(bm.count('onclick="openTumblrShare')))
check("投稿モーダルも出る", 'id="tmb"' in bm)

# タグ変換もトップページと同じように効く
import base64 as _b64, re as _re3
_cats = _re3.findall(r'data-cats="([^"]+)"', bm)
_decoded = [json.loads(_b64.b64decode(x).decode("latin1")) for x in _cats if x]
check("カテゴリがタグとして渡る", ["illustrator"] in _decoded, str(_decoded))
check("ブックマークでもギャル→girl変換", ["girl"] in _decoded, str(_decoded))

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "main"}).get_json()
check("ブックマーク済み投稿を投稿できる", r.get("ok") and r.get("count") == 2, str(r))

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "bmonly", "account": "sub"}).get_json()
check("tweetsに無い投稿でも投稿できる", r.get("ok") and r.get("count") == 1, str(r))
check("出典がブックマークのURLになる",
      b"https://x.com/bob/status/bmonly" in CALLS[0]["body"])

print("\n== UI ==")
html = c.get("/").get_data(as_text=True)
check("投稿先セレクトがある", 'id="tmb-account"' in html)
check("下書きトグルがある", 'id="tmb-draft"' in html)
check("投稿ボタンになっている", 'onclick="tmbPost()"' in html)
check("トグルでstateを切り替える", "checked ? 'draft' : 'published'" in html)
check("トグルでボタン文言が変わる", "tmbDraftToggled" in html and "下書きに保存" in html)

print("\n== API方式に固定 ==")
check("シェアツールを開く導線が無い", "widgets/share/tool" not in html)
check("tmbOpen が残っていない", "function tmbOpen" not in html)
check("実験トグルが残っていない", 'id="tmb-all"' not in html)
check("ボタンの条件が tumblr_enabled のみ",
      "share_enabled or tumblr_enabled" not in
      (HERE / ".." / "app" / "templates" / "_macros.html").read_text())

print("\n== 複数選択UI ==")
check("複数選択の器がある", "let tmbSel = []" in html)
check("全選択リンクがある", 'id="tmb-selall"' in html and "tmbToggleAll" in html)
check("選択順のバッジがある", "tmb-badge" in html and "String(at + 1)" in html)
check("既定は全選択", "tmbSel = imgs.map((_, i) => i)" in html)
check("0枚なら投稿できない", "disabled = tmbSel.length === 0" in html)
check("選んだ順にindicesを送る", "fd.set('indices', tmbSel.join(','))" in html)

print("\n== 自動下書き ==")
check("しきい値がテンプレートに渡る", 'data-draft-threshold="3"' in html, )
check("しきい値以上で下書きにする", "tmbSel.length >= th" in html)
check("手動操作を尊重する", "tmbDraftTouched" in html and "th <= 0 || tmbDraftTouched" in html)
check("自動時の説明が出る", "tmb-draft-auto" in html and "枚以上を選んだので下書き" in html)

# しきい値は環境変数で変えられる
os.environ["TUMBLR_DRAFT_THRESHOLD"] = "2"
importlib.reload(web)
web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"
check("しきい値を環境変数で変更できる", web.TUMBLR_DRAFT_THRESHOLD == 2,
      str(web.TUMBLR_DRAFT_THRESHOLD))
html2 = web.app.test_client().get("/").get_data(as_text=True)
check("変更がテンプレートに反映される", 'data-draft-threshold="2"' in html2)

os.environ["TUMBLR_DRAFT_THRESHOLD"] = "0"
importlib.reload(web)
web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"
check("0なら自動化しない設定にできる", web.TUMBLR_DRAFT_THRESHOLD == 0)

os.environ["TUMBLR_DRAFT_THRESHOLD"] = "abc"
importlib.reload(web)
web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"
check("不正値でも既定3で動く", web.TUMBLR_DRAFT_THRESHOLD == 3,
      str(web.TUMBLR_DRAFT_THRESHOLD))
del os.environ["TUMBLR_DRAFT_THRESHOLD"]
importlib.reload(web)
web.tumblr_client.API_BASE = "http://127.0.0.1:5391/v2"
c = web.app.test_client()

print("\n== indices の順序保持 ==")
CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "indices": "1,0"}).get_json()
check("2枚とも送られる", r.get("count") == 2, str(r))
body = CALLS[0]["body"]
# data[0] に2枚目(b.jpg)、data[1] に1枚目(a.jpg) が来るはず
i0 = body.index(b'name="data[0]"')
i1 = body.index(b'name="data[1]"')
seg0 = body[i0:i1]
check("選んだ順で添付される（1枚目に b.jpg）", b"b.jpg" in seg0, str(seg0[:120]))

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "indices": "0,0,1"}).get_json()
check("重複indicesを潰す", r.get("count") == 2, str(r))

check("空のindicesは400",
      c.post("/api/tumblr/post", data={"tweet_id": "t1", "indices": " , "}).status_code == 400)
check("範囲外indicesは弾く",
      c.post("/api/tumblr/post", data={"tweet_id": "t1", "indices": "99"}).status_code == 400)

print("\n== 下書き投稿 ==")
CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "state": "draft"}).get_json()
check("draftで投稿できる", r.get("ok") and r.get("state") == "draft", str(r))
check("draftが送られる", b"draft" in CALLS[0]["body"])
CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "state": "published"}).get_json()
check("publishedで投稿できる", r.get("ok") and r.get("state") == "published", str(r))
check("ボタンが描画される", html.count('onclick="openTumblrShare') == 1)
check("キャプション既定に@を付けない",
      "tmbCtx.defCaption = tmbCtx.handle" in html
      and "`@${tmbCtx.handle}`" not in html)

print("\n== キャプション／タグを投稿主ごとに覚える ==")
# 同じ人の投稿を上げるたびに同じ編集をやり直さずに済むようにするための保持。
# キーはXの投稿主。保存するのは本文だけで、元ポストへのリンクは毎回作り直す。
conn = db.get_conn()
conn.execute("DELETE FROM tumblr_presets")
conn.commit()
conn.close()

check("最初は何も覚えていない",
      c.get("/api/tumblr/presets").get_json().get("presets") == {},
      str(c.get("/api/tumblr/presets").get_json()))

CALLS.clear()
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "main",
                                     "caption": "Alice の絵", "tags": "art, girl"}).get_json()
check("投稿は成功する", r.get("ok"), str(r))
_p = c.get("/api/tumblr/presets").get_json()["presets"]
check("投稿主をキーに覚える", "alice" in _p, str(_p))
check("キャプション本文を覚える", _p.get("alice", {}).get("caption") == "Alice の絵", str(_p))
check("タグを覚える", _p.get("alice", {}).get("tags") == "art, girl", str(_p))

# ここが要点。保存するのは本文だけで、<a href> は覚えない。
# 覚えてしまうと次の投稿で別の投稿へのリンクが付いたまま出てきてしまう。
check("リンクは覚えない", "<a href" not in _p.get("alice", {}).get("caption", ""), str(_p))
check("投稿本体にはリンクが付く",
      b"https://x.com/alice/status/t1" in CALLS[0]["body"])

# 2回目は上書き
c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "main",
                                 "caption": "二度目", "tags": "b"})
_p = c.get("/api/tumblr/presets").get_json()["presets"]
check("投稿するたび上書きされる", _p["alice"]["caption"] == "二度目", str(_p))
check("行は増えない", len(_p) == 1, str(_p))

# 投稿主が違えば別枠。ブックマークにしか無い投稿でも投稿主で引ける。
c.post("/api/tumblr/post", data={"tweet_id": "bmonly", "account": "sub",
                                 "caption": "Bobの", "tags": "z"})
_p = c.get("/api/tumblr/presets").get_json()["presets"]
check("投稿主ごとに別で覚える",
      _p.get("alice", {}).get("caption") == "二度目"
      and _p.get("bob", {}).get("caption") == "Bobの", str(_p))

# 投稿に失敗した内容は覚えない（次回それが出てくると紛らわしい）
FAIL_NEXT.append(True)
r = c.post("/api/tumblr/post", data={"tweet_id": "t1", "account": "main",
                                     "caption": "失敗するやつ", "tags": "ng"}).get_json()
check("失敗時は ok=False", not r.get("ok"), str(r))
_p = c.get("/api/tumblr/presets").get_json()["presets"]
check("失敗した内容は覚えない", _p["alice"]["caption"] == "二度目", str(_p))

# 既定に戻す
r = c.post("/api/tumblr/preset/delete", data={"screen_name": "alice"}).get_json()
check("削除APIが成功する", r.get("ok"), str(r))
_p = c.get("/api/tumblr/presets").get_json()["presets"]
check("消すと覚えていない状態に戻る", "alice" not in _p, str(_p))
check("他の投稿主は消えない", "bob" in _p, str(_p))
check("screen_nameなしは400",
      c.post("/api/tumblr/preset/delete", data={}).status_code == 400)

print("\n== 覚えた内容の画面側 ==")
html = c.get("/").get_data(as_text=True)
check("ページ読み込み時に覚えた内容を読む", "tmbLoadPresets" in html)
check("開いた時点では通信しない（先読み済みを使う）",
      "tmbPresets[tmbCtx.pkey]" in html)
check("覚えていれば既定より優先する",
      "preset ? preset.caption : tmbCtx.defCaption" in html)
check("既定に戻す導線がある",
      'id="tmb-reset"' in html and "tmbResetPreset" in html)
check("投稿後に画面側も更新する", "data.saved_caption" in html)

print("\n== 閉じるのは閉じるつもりの操作だけ（v78） ==")
#
# 画像を開いた状態から投稿フォームを出すことが多く、ライトボックスを
# 閉じるつもりの Escape で**書きかけのキャプションごと消えていた**。
# 閉じるのは × / キャンセル / 投稿成功 の3つだけにする。
import re as _re

# Escape を受けているところを取り出して、閉じていないことを見る
_m = _re.search(r"if \(e\.key !== 'Escape'\) return;(.*?)\}, true\);",
                html, _re.S)
_esc = _m.group(1) if _m else ""
check("（下準備）Escape を受ける場所がある", bool(_m))
check("Escape では閉じない", "tmbClose" not in _esc, _esc.strip()[:60])
# ただし**飲み込む**こと。素通しすると裏のライトボックスだけが閉じる
check("Escape は裏に流さない",
      "stopPropagation" in _esc and "preventDefault" in _esc)

# tmbClose を呼んでいる場所が、意図した3つだけか
_calls = _re.findall(r"[^\n]*tmbClose[^\n]*", html)
_calls = [c.strip() for c in _calls
          if "function tmbClose" not in c and not c.startswith("//")]
check("閉じる導線は×・キャンセル・投稿成功の3つだけ", len(_calls) == 3,
      str(_calls))
check("×で閉じる", any('tmb-x' in c for c in _calls), str(_calls))
check("キャンセルで閉じる", any("tmb-cancel" in c for c in _calls), str(_calls))
check("投稿が通ったら閉じる",
      any("setTimeout" in c for c in _calls), str(_calls))
# 背景クリックでも閉じない
check("背景クリックでは閉じない", "wrap.addEventListener" in html
      and "stopPropagation" in html)
# 失敗したときは開いたまま（書いた内容を残す）
check("投稿に失敗したら開いたまま",
      "go.disabled = false;\n            return;" in html
      or "失敗: " in html and "tmbClose" not in html.split("失敗: ")[1][:200])

srv.shutdown()
print("\n" + ("=== 全て通過 ===" if not fails else f"=== 失敗 {len(fails)}件: {fails} ==="))
sys.exit(1 if fails else 0)
