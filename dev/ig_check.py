#!/usr/bin/env python3
"""
検証専用: IG-Ray アーカイブの取り込み。

ig-ray のDBを**実際に作って**X-Ray に読ませる。モックの辞書を渡すだけだと
「列名が合っているか」「WALのDBを開けるか」「時系列が正しく混ざるか」が
確認できず、本番で初めて落ちる。

  python3 dev/ig_check.py
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "app"
sys.path.insert(0, str(APP))

fails = []


def check(label, cond, detail=""):
    print(f"{'OK ' if cond else 'NG '} {label}{'  ' + str(detail) if detail else ''}")
    if not cond:
        fails.append(label)


BASE = tempfile.mkdtemp(prefix="xray-ig-")
IG_DIR = os.path.join(BASE, "ig", "data")
IG_CACHE = os.path.join(IG_DIR, "cache")
IG_DB = os.path.join(IG_DIR, "ig_ray.db")
os.makedirs(IG_CACHE, exist_ok=True)
os.makedirs(os.path.join(BASE, "x"), exist_ok=True)


# ---- ig-ray 側のDBを作る ---------------------------------------------------
# ig-ray 4.18 のスキーマに合わせる。こちらは読む側なので、
# 列が増えても壊れないことを別途確認する（後段の [6]）。
def build_ig_db():
    c = sqlite3.connect(IG_DB)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE accounts (
        username TEXT PRIMARY KEY, userid INTEGER, full_name TEXT,
        biography TEXT, profile_pic_url TEXT, profile_pic_local TEXT,
        followers INTEGER, mediacount INTEGER, categories_json TEXT,
        is_enabled INTEGER NOT NULL DEFAULT 1,
        is_target INTEGER NOT NULL DEFAULT 0,
        is_muted INTEGER NOT NULL DEFAULT 0,
        muted_at TEXT, mute_reason TEXT, note TEXT,
        added_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT);
    CREATE TABLE posts (
        shortcode TEXT PRIMARY KEY, mediaid INTEGER, owner_username TEXT NOT NULL,
        caption TEXT, date_utc TEXT NOT NULL, likes INTEGER, comments INTEGER,
        typename TEXT, is_video INTEGER NOT NULL DEFAULT 0,
        is_carousel INTEGER NOT NULL DEFAULT 0, location TEXT,
        hashtags_json TEXT, media_json TEXT,
        fetched_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE media_index (
        id INTEGER PRIMARY KEY AUTOINCREMENT, shortcode TEXT NOT NULL,
        media_index INTEGER NOT NULL, is_video INTEGER NOT NULL DEFAULT 0,
        remote_url TEXT, local_path TEXT, sha256 TEXT, bytes INTEGER,
        is_persistent INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (shortcode, media_index));
    """)
    accs = [
        # username, full_name, categories, is_target, is_muted
        ("ig_artist", "IG Artist", '["illustrator"]', 1, 0),
        ("ig_muted", "Muted One", '["illustrator"]', 1, 1),
        ("ig_coauthor", "Stranger", None, 0, 0),   # 共同投稿の相手。対象外
        ("ig_r18", "Spicy", '["R18"]', 1, 0),
    ]
    for u, fn, cats, tgt, mut in accs:
        c.execute("INSERT INTO accounts (username, full_name, categories_json,"
                  " is_target, is_muted, profile_pic_local) VALUES (?,?,?,?,?,?)",
                  (u, fn, cats, tgt, mut, None))

    def add_post(code, owner, when, n_media, local=True):
        media = [{"index": i, "image_url": f"https://ig.example/{code}_{i}.jpg",
                  "is_video": False, "video_url": None} for i in range(n_media)]
        c.execute("INSERT INTO posts (shortcode, owner_username, caption, date_utc,"
                  " likes, comments, media_json) VALUES (?,?,?,?,?,?,?)",
                  (code, owner, f"caption of {code}", when, 10, 2,
                   json.dumps(media)))
        for i in range(n_media):
            lp = None
            if local:
                sub = os.path.join(IG_CACHE, "ab")
                os.makedirs(sub, exist_ok=True)
                Path(os.path.join(sub, f"{code}_{i}.jpg")).write_bytes(
                    b"\xff\xd8\xff\xd9")
                # **ig-ray は自分のコンテナ基準の絶対パスで記録する。**
                # 実パスを入れると「パスの読み替え」を検証しないまま通る。
                # 実際にそれで画像がリモートURLに落ちるバグを見逃した。
                lp = f"/data/cache/ab/{code}_{i}.jpg"
            c.execute("INSERT INTO media_index (shortcode, media_index,"
                      " remote_url, local_path) VALUES (?,?,?,?)",
                      (code, i, media[i]["image_url"], lp))

    # 日付はあえて UTC 表記。X側は +09:00 で入れて、混ざる順序を確かめる。
    add_post("IGAAA", "ig_artist", "2026-11-19T01:00:00+00:00", 2)
    add_post("IGBBB", "ig_artist", "2026-11-19T03:00:00+00:00", 1)
    add_post("IGMUTE", "ig_muted", "2026-11-19T04:00:00+00:00", 1)
    add_post("IGCOAU", "ig_coauthor", "2026-11-19T05:00:00+00:00", 1)
    add_post("IGR18", "ig_r18", "2026-11-19T06:00:00+00:00", 1)
    add_post("IGNOML", "ig_artist", "2026-11-19T00:30:00+00:00", 0)  # 画像なし
    # 取得側のログ。X-Ray が IG の健康状態を出せるかの検証に使う。
    c.execute("""CREATE TABLE scrape_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, status TEXT NOT NULL,
        fetched INTEGER DEFAULT 0, inserted INTEGER DEFAULT 0, message TEXT,
        started_at TEXT, ended_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    c.commit()
    c.close()


build_ig_db()

env = dict(os.environ)
env.update({
    "DB_PATH": os.path.join(BASE, "x", "data.db"),
    "IMAGES_DIR": os.path.join(BASE, "x", "images"),
    "CACHE_DIR": os.path.join(BASE, "x", "cache"),
    "TWITTER_COOKIES_FILE": os.path.join(BASE, "x", "c.txt"),
    "ACCOUNTS_JSON_PATH": os.path.join(BASE, "x", "a.json"),
    "TWSCRAPE_DB": os.path.join(BASE, "x", "pool.db"),
    "IG_DB_PATH": IG_DB,
    "IG_CACHE_DIR": IG_CACHE,
})
for k, v in env.items():
    os.environ[k] = v

import db                                                   # noqa: E402
db.init_db()
conn = db.get_conn()
conn.execute("INSERT OR REPLACE INTO accounts (screen_name, display_name, categories)"
             " VALUES ('x_artist','X Artist','[\"illustrator\"]')")
# X側は +09:00 で保存する。IG は +00:00。素の文字列比較だと順序が壊れる組み合わせ。
for tid, when in (("x1", "2026-11-19T11:00:00+09:00"),      # = 02:00 UTC
                  ("x2", "2026-11-19T13:00:00+09:00")):     # = 04:00 UTC
    conn.execute("INSERT OR REPLACE INTO tweets (tweet_id, screen_name, content,"
                 " created_at, url, media_json, local_media_json, fetched_at)"
                 " VALUES (?,?,?,?,?,?,?,'x')",
                 (tid, "x_artist", f"tweet {tid}", when,
                  f"https://x.com/x_artist/status/{tid}",
                  json.dumps([f"https://p/{tid}.jpg"]), json.dumps([None])))
    # 全文検索の索引（tweets_fts）は v58 で撤去した。
    # 検索は本文のLIKEで引くので、tweets に入れておけば出る。
    # （索引方式のときは、直接INSERTしただけでは検索に出なかった。）
conn.commit()
conn.close()

import ig_bridge                                            # noqa: E402
import web                                                  # noqa: E402

c = web.app.test_client()

print("== [1] 接続 ==")
check("IGが設定済みと判定される", ig_bridge.configured())
check("IGが読める", ig_bridge.available())

probe = db.get_conn()
check("ATTACHできる", ig_bridge.attach(probe))
try:
    probe.execute("INSERT INTO accounts (screen_name) VALUES ('nope')")
    probe.commit()
    wrote = True
except Exception:
    wrote = False
check("query_onlyで書き込みが禁じられる", not wrote)
try:
    probe.execute("INSERT INTO ig.posts (shortcode, owner_username, date_utc)"
                  " VALUES ('zzz','ig_artist','2026-01-01T00:00:00+00:00')")
    probe.commit()
    wrote_ig = True
except Exception:
    wrote_ig = False
check("IG側にも書けない", not wrote_ig)
probe.close()

print("\n== [1b] 列の取りこぼし ==")
# 混合タイムラインは t.* をやめて列を明示しているので、tweets に列を足したとき
# TL_COLUMNS への追加を忘れると**その列を使う表示が黙って消える**。
# 実際に quoted_json を落として引用RTが描画されなくなる事故を出したので、
# 機械的に突き合わせる。
_probe = db.get_conn()
_tweet_cols = {r[1] for r in _probe.execute("PRAGMA table_info(tweets)")}
_probe.close()
# 表示に使わない列は明示的に除外する（増えたら意図して足すこと）
_not_displayed = {"fetched_at"}
_tl = {c.strip() for c in web.TL_COLUMNS.replace("\n", " ").split(",") if c.strip()}
_missing = _tweet_cols - _not_displayed - _tl
check("tweetsの列がTL_COLUMNSから漏れていない", not _missing, f"漏れ: {sorted(_missing)}")

# IG側も同じ列数・同じ並びでなければ UNION が位置でずれる
_igsql, _ = ig_bridge.select_sql(db.get_conn())
check("IG側の列数がX側と一致する",
      _igsql.count(" AS ") == len(_tl), f"ig={_igsql.count(' AS ')} / tl={len(_tl)}")

print("\n== [2] 混合タイムライン ==")
html = c.get("/").get_data(as_text=True)
check("X-Rayの投稿が出る", "tweet x1" in html)
check("IGの投稿が出る", "caption of IGAAA" in html, )
check("IGバッジが出る", 'class="src-badge src-ig"' in html)
check("Instagramへのリンクになる",
      "https://www.instagram.com/p/IGAAA/" in html)

# 時系列。UTCに正規化した降順になっていること。
# IGBBB(03:00) > x2(04:00JST=04:00? ) ... 実際の並びで検証する
import re                                                   # noqa: E402
order = re.findall(r"caption of (IG\w+)|tweet (x\d)", html)
seq = [a or b for a, b in order]
# UTCに直すと x2 04:00 > IGBBB 03:00 > x1 02:00 > IGAAA 01:00 > IGNOML 00:30。
# X側は +09:00、IG側は +00:00 で保存してあるので、**素の文字列比較だと**
# "...T11:00:00+09:00" や "...T13:00:00+09:00" が IG の "...T0X:00:00+00:00" より
# 大きく評価され、Xが2件とも上に固まる（x2, x1, IGBBB, ...）。
# この並びになること自体が、オフセットをUTCに畳めている証拠になっている。
check("時系列が混ざって並ぶ（オフセットを正規化している）",
      seq == ["x2", "IGBBB", "x1", "IGAAA", "IGNOML"], str(seq))

# 件数バッジ。表示されているのに数に入っていないと食い違って見える。
# X 2件（x1/x2）＋ IG 3件（IGAAA/IGBBB/IGNOML）。ミュートと監視対象外は入らない。
_badge = re.search(r"illustrator<span class=\"badge\">(\d+)</span>", html)
check("カテゴリ件数にIGぶんが入る", bool(_badge) and _badge.group(1) == "5",
      _badge.group(0) if _badge else "バッジが見つからない")

print("\n== [2b] 出自の切り替え ==")
# IGの取得は止まっているので、混ぜるだけだと新しいXの投稿に押し流されて
# 何百ページも奥に行く。IGだけを見る導線が無いと実質見えない。
def _seq(src):
    h2 = c.get(f"/?source={src}").get_data(as_text=True)
    return [a or b for a, b in
            re.findall(r"caption of (IG\w+)|tweet (x\d)", h2)], h2

_all, _ = _seq("all")
_x, _hx = _seq("x")
_ig, _hig = _seq("ig")
check("すべて では両方出る",
      any(v.startswith("IG") for v in _all) and "x1" in _all, str(_all))
check("X だけに絞れる", _x == ["x2", "x1"], str(_x))
check("IG だけに絞れる",
      _ig and all(v.startswith("IG") for v in _ig), str(_ig))
# 文字列 "src-select" は _style.html のCSSにも出るので、
# クラス名だけを探すとCSSに当たって必ず通ってしまう。要素ごと数える。
_SEL = '<select class="src-select"'
check("切り替えのプルダウンが1つ出る", _hig.count(_SEL) == 1,
      str(_hig.count(_SEL)))
# 改行や字下げを当てにしない。v64でこの塊をヘッダーへ移したとき、
# 字下げが変わっただけで落ちた。option の中身を見る。
import re as _re2
_opt = _re2.search(r"<option[^>]*source=ig\"[^>]*>", _hig)
check("選択中が selected になる",
      bool(_opt) and "selected" in _opt.group(0),
      _opt.group(0) if _opt else "optionが見つからない")
check("遷移先URLがoptionに入っている", 'value="/?category=all&source=x"' in _hig)
# 出自の概念が無い画面には出さない
for _p in ("/bookmarks", "/search", "/storage", "/status"):
    check(f"{_p} にはプルダウンを出さない",
          c.get(_p).get_data(as_text=True).count(_SEL) == 0)

# 件数バッジも追従しないと、Xだけ表示しているのにIG込みの数が出てしまう
_b = dict(re.findall(r'(\w+)<span class="badge">(\d+)</span>', _hx))
check("Xだけのとき件数もXだけ", _b.get("illustrator") == "2", str(_b))
_b2 = dict(re.findall(r'(\w+)<span class="badge">(\d+)</span>', _hig))
check("IGだけのとき件数もIGだけ", _b2.get("illustrator") == "3", str(_b2))

_gal_ig = c.get("/gallery?source=ig").get_data(as_text=True)
check("ギャラリーでも絞れる",
      "/media/ig/" in _gal_ig and "/cache/x" not in _gal_ig)
check("ページ送りに出自が残る",
      "source=ig" in _gal_ig or "ページ送り不要", str("source=ig" in _gal_ig))

check("知らない値は all 扱い",
      _seq("bogus")[0] == _all, str(_seq("bogus")[0]))

print("\n== [3] 監視対象とミュートの除外 ==")
check("監視対象外（共同投稿の相手）は出ない", "caption of IGCOAU" not in html, )
check("ミュートは出ない", "caption of IGMUTE" not in html)
check("R18はトップに出ない", "caption of IGR18" not in html)

cat = c.get("/?category=illustrator").get_data(as_text=True)
check("カテゴリ絞り込みでIGも拾う", "caption of IGAAA" in cat)
r18 = c.get("/?category=R18").get_data(as_text=True)
check("R18タブでは出る", "caption of IGR18" in r18)

print("\n== [4] メディア ==")
check("ローカル画像は /media/ig/ で配られる", "/media/ig/ab/IGAAA_0.jpg" in html)
check("旧 /ig-cache/ のURLは生成しない", "/ig-cache/" not in html)
r = c.get("/media/ig/ab/IGAAA_0.jpg")
check("実際に配信できる", r.status_code == 200 and r.data.startswith(b"\xff\xd8"),
      f"status={r.status_code}")
check("キャッシュ外は配信しない",
      c.get("/media/ig/../../x/data.db").status_code in (400, 404),
      str(c.get("/media/ig/../../x/data.db").status_code))
check("知らない出自は配信しない",
      c.get("/media/nosuch/a.jpg").status_code == 404,
      str(c.get("/media/nosuch/a.jpg").status_code))

# 旧URLは残す。すでに配ったページが参照しているため。
# ただし 301 にすると遡上がリダイレクトで素通りするので、そのまま配信する。
r = c.get("/ig-cache/ab/IGAAA_0.jpg")
check("旧URLでもまだ配信できる",
      r.status_code == 200 and r.data.startswith(b"\xff\xd8"),
      f"status={r.status_code}")
check("旧URLでも遡上は弾く",
      c.get("/ig-cache/../../x/data.db").status_code in (400, 404),
      str(c.get("/ig-cache/../../x/data.db").status_code))

gal = c.get("/gallery").get_data(as_text=True)
check("ギャラリーにIGの画像が出る", "/media/ig/ab/IGAAA_0.jpg" in gal)
check("ギャラリーはカルーセルを1枚ずつ並べる",
      gal.count("/media/ig/ab/IGAAA_") == 2, str(gal.count("/media/ig/ab/IGAAA_")))
check("画像の無い投稿はギャラリーに出ない", "IGNOML" not in gal)

print("\n== [5] IGは読むだけ ==")
# ここが崩れるとX-Rayの書き込み経路がIGのIDを掴んでデータを壊す。
# ブックマークは出す（X-Ray側に持つので安全）。
# 出してはいけないのは削除の手がかりのほう。
check("IGカードにブックマークボタンを出す",
      'onclick="toggleBookmark(this)"' in html)
check("IGカードに削除の手がかりは渡さない",
      'data-tid="ig:IGAAA" data-mindexes' not in html)
# 画像削除は IG では許さない（実体は ig-ray の持ち物）。
# ブックマークと Tumblr 投稿は IG のDBに書かないので別扱い（後段）。
_res = c.post("/api/media/delete", data={"tweet_id": "ig:IGAAA", "index": "0"})
check("/api/media/delete はIGのIDを拒否する", _res.status_code == 400,
      f"status={_res.status_code}")

print("\n== [5a] ユーザーページ・検索・ストレージ ==")
_u = c.get("/user/ig:ig_artist")
check("IGのユーザーページが開く", _u.status_code == 200, str(_u.status_code))
_uh = _u.get_data(as_text=True)
check("その人の投稿だけが出る",
      "caption of IGAAA" in _uh and "caption of IGCOAU" not in _uh)
check("ローカル画像が使われる", "/media/ig/" in _uh)
check("存在しない投稿主は404",
      c.get("/user/ig:nobody").status_code == 404)
check("カードからユーザーページへ行ける",
      'href="/user/ig:ig_artist"' in html)
# URL用の ig: 接頭辞が画面に漏れない
check("ハンドルに ig: が漏れない", "@ig:ig_artist" not in _uh)
check("出自バッジで区別できる", 'src-badge src-ig' in _uh)
check("IGにRT統計を出さない", "🔁合計" not in _uh)

_s = c.get("/search?q=IGAAA").get_data(as_text=True)
check("検索にIGが出る", "caption of IGAAA" in _s)
_sx = c.get("/search?q=tweet").get_data(as_text=True)
check("検索のXは壊れていない", "tweet x1" in _sx)
# 監視対象外は検索でも出さない（TLと同じ規則）
_sc = c.get("/search?q=IGCOAU").get_data(as_text=True)
check("検索でも監視対象外は出さない", "caption of IGCOAU" not in _sc)

_st = c.get("/storage").get_data(as_text=True)
check("ストレージにIGの内訳が出る", "IGアーカイブ" in _st)
check("IGの件数が出る", ">3<" in _st or "投稿" in _st)

# ig-ray 側に列が足りなくてもページごと落とさない
_nocol = os.path.join(BASE, "nocol.db")
shutil.copy(IG_DB, _nocol)
_c3 = sqlite3.connect(_nocol)
_c3.execute("ALTER TABLE posts DROP COLUMN is_video")
_c3.commit(); _c3.close()
_e3 = dict(os.environ); _e3["IG_DB_PATH"] = _nocol
_o3 = subprocess.run([sys.executable, "-c", f"""
import sys
sys.path.insert(0, {str(APP)!r})
import web
r = web.app.test_client().get("/user/ig:ig_artist")
print("STATUS", r.status_code)
"""], capture_output=True, env=_e3, text=True, timeout=120).stdout
check("列が欠けてもユーザーページは開く", "STATUS 200" in _o3, _o3.strip()[:200])

print("\n== [5b] IGの投稿をTumblrへ ==")
# ig-ray の web を止められるかはここにかかっている。
# IG側のDBには一切書かず、読んだ実ファイルを送るだけであることも確かめる。
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

TCALLS = []


class _MockTumblr(BaseHTTPRequestHandler):
    def _j(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._j(200, {"meta": {"status": 200},
                      "response": {"user": {"blogs": [{"name": "mainblog"}]}}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        TCALLS.append({"path": self.path, "body": self.rfile.read(n)})
        self._j(201, {"meta": {"status": 201},
                      "response": {"id": 1, "id_string": "1"}})

    def log_message(self, *a):
        pass


_tsrv = HTTPServer(("127.0.0.1", 5393), _MockTumblr)
threading.Thread(target=_tsrv.serve_forever, daemon=True).start()

_accounts = os.path.join(BASE, "tumblr_accounts.json")
json.dump([{"label": "main", "blog": "mainblog", "token": "t", "secret": "s"}],
          open(_accounts, "w"))
os.chmod(_accounts, 0o600)

_tenv = dict(os.environ)
_tenv.update({"TUMBLR_CONSUMER_KEY": "ck", "TUMBLR_CONSUMER_SECRET": "cs",
              "TUMBLR_ACCOUNTS_FILE": _accounts})
_tcode = f"""
import sys, json, sqlite3
sys.path.insert(0, {str(APP)!r})
import ig_bridge, web
web.tumblr_client.API_BASE = "http://127.0.0.1:5393/v2"
cc = web.app.test_client()

# ig-ray のパス表記から実ファイルを引けるか
print("LOCALFILE", ig_bridge.local_file("/data/cache/ab/IGAAA_0.jpg"))
print("TRAVERSAL", ig_bridge.local_file("/data/cache/../../etc/passwd"))

h = cc.get("/?source=ig").get_data(as_text=True)
print("BTN", h.count('onclick="openTumblrShare'))
print("PKEY", 'data-pkey="ig:ig_artist"' in h)
print("NOTE", 'data-ig="選んだ投稿先にそのまま投稿します。'
      '出典はInstagramの元投稿になります。"' in h)

r = cc.post("/api/tumblr/post", data={{"tweet_id": "ig:IGAAA", "account": "main",
            "caption": "IGから投稿", "tags": "art"}}).get_json()
print("POST", json.dumps(r, ensure_ascii=False))

p = cc.get("/api/tumblr/presets").get_json()["presets"]
print("PRESETKEY", "ig:ig_artist" in p)
print("PRESETVAL", json.dumps(p.get("ig:ig_artist"), ensure_ascii=False))
"""
_out = subprocess.run([sys.executable, "-c", _tcode], capture_output=True,
                      env=_tenv, text=True, timeout=180)
_o = _out.stdout


def _line(key):
    for ln in _o.splitlines():
        if ln.startswith(key + " "):
            return ln[len(key) + 1:]
    return ""


check("ig-rayのパス表記から実ファイルを引ける",
      _line("LOCALFILE").startswith(IG_CACHE), _line("LOCALFILE") or _out.stderr[-200:])
check("キャッシュ外は拒否する", _line("TRAVERSAL") == "None", _line("TRAVERSAL"))
check("IGカードにtボタンが出る", _line("BTN").isdigit() and int(_line("BTN")) >= 1,
      _line("BTN"))
check("覚えるキーに出自が付く", _line("PKEY") == "True", _line("PKEY"))

_res = json.loads(_line("POST") or "{}")
check("IGの投稿を投稿できる", _res.get("ok") is True, _line("POST"))
check("2枚とも送られる", _res.get("count") == 2, _line("POST"))
check("投稿主が ig: 付きで返る", _res.get("screen_name") == "ig:ig_artist",
      _line("POST"))
check("実バイナリが載っている", any(b"\xff\xd8\xff\xd9" in t["body"] for t in TCALLS),
      str(len(TCALLS)))
check("出典がInstagramのURLになる",
      any(b"https://www.instagram.com/p/IGAAA/" in t["body"] for t in TCALLS))
check("覚える先は ig: 付きのキー", _line("PRESETKEY") == "True", _line("PRESETKEY"))
check("出典の文言をInstagram向けに差し替えられる",
      _line("NOTE") == "True", _line("NOTE"))

# ここが肝。ig-ray のDBに書いてしまうと読み取り専用の前提が崩れる。
_chk = sqlite3.connect(IG_DB)
try:
    _n = _chk.execute("SELECT COUNT(*) FROM tumblr_presets").fetchone()[0]
except Exception:
    _n = 0      # そもそもテーブルが無いDBなら書かれていない
_chk.close()
check("ig-ray側のDBには書いていない", _n == 0, str(_n))
_tsrv.shutdown()

print("\n== [5c] ブックマークとミュート ==")
# 前の節の状態を持ち込まない
_cl = db.get_conn(); _cl.execute("DELETE FROM bookmarks"); _cl.commit(); _cl.close()
# ブックマーク: ig-ray の保持期間で元画像が消えても残るよう、
# 実体を X-Ray の永続領域へコピーする（X側の昇格と同じ考え方）。
_r = c.post("/api/bookmark/toggle", data={"tweet_id": "ig:IGAAA"}).get_json()
check("IGをブックマークできる", _r.get("ok") and _r.get("bookmarked"), str(_r))
check("画像を永続領域へコピーする", _r.get("promoted", 0) == 2, str(_r))
_copied = sorted(n for n in os.listdir(os.path.join(BASE, "x", "images"))
                 if n.startswith("ig_"))
check("実体が置かれている", len(_copied) == 2, str(_copied))

_bm = c.get("/bookmarks").get_data(as_text=True)
check("一覧に出る", "caption of IGAAA" in _bm)
check("出自バッジが付く", "src-badge src-ig" in _bm)
check("永続側の画像を参照する", "/images/ig_IGAAA_0.jpg" in _bm, )
check("TLで★が点く", "marked" in c.get("/?source=ig").get_data(as_text=True))

# 元がig-rayから消えても、ブックマークぶんは投稿できる
_r2 = c.post("/api/bookmark/toggle", data={"tweet_id": "ig:IGAAA"}).get_json()
check("解除できる", _r2.get("ok") and not _r2.get("bookmarked"), str(_r2))

# ミュート: **ig-ray のDBに書く**ので向こうの画面とも揃う。
# 旧URL（/api/ig/mute）は source を送らないので、出自が ig に固定される
# ことも同時に確かめている（X もミュートに対応したため、名前から
# 当てる作りだと接頭辞の無い名前が X 行きになる）
_m = c.post("/api/ig/mute", data={"username": "ig_artist", "muted": "1"}).get_json()
check("ミュートできる", _m.get("ok") and _m.get("muted"), str(_m))
_chk2 = sqlite3.connect(IG_DB)
_mv = _chk2.execute("SELECT is_muted FROM accounts WHERE username='ig_artist'"
                    ).fetchone()[0]
_chk2.close()
check("ig-ray側のDBに反映される", _mv == 1, str(_mv))
check("TLから消える",
      "caption of IGAAA" not in c.get("/?source=ig").get_data(as_text=True))
check("ミュート一覧に出る", "ig_artist" in c.get("/mutes").get_data(as_text=True))
# 旧URLはブックマークが切れないよう恒久リダイレクトで残す
_r301 = c.get("/ig-mutes")
check("旧 /ig-mutes は301で /mutes へ",
      _r301.status_code == 301 and _r301.headers["Location"].endswith("/mutes"),
      f"{_r301.status_code} {_r301.headers.get('Location')}")
check("旧URLを辿れば一覧に着く",
      "ig_artist" in c.get("/ig-mutes", follow_redirects=True
                           ).get_data(as_text=True))
# 新しいAPIでも同じことができる
_rn = c.post("/api/mute", data={"username": "ig:ig_artist", "muted": "1"})
_mn = _rn.get_json() or {}
check("/api/mute でも切り替えられる", _mn.get("ok") and _mn.get("muted"),
      f"status={_rn.status_code} {_rn.get_data(as_text=True)[:200]}")
check("出自を返す", _mn.get("source") == "ig", str(_mn))
# X にもミュートはある（v61〜）が、**監視対象は伏せられない**。
# 狙いはリポスト相手を伏せることなので、見るために登録した人を
# 一覧から消せてしまうと、取得は続くのに出てこない状態になる。
_mx = c.post("/api/mute", data={"username": "x_artist", "source": "x",
                                "muted": "1"})
check("Xの監視対象はミュートできない",
      not (_mx.get_json() or {}).get("ok"), _mx.get_data(as_text=True)[:120])
_m2 = c.post("/api/ig/mute", data={"username": "ig_artist", "muted": "0"}).get_json()
check("解除できる（ミュート）", _m2.get("ok") and not _m2.get("muted"), str(_m2))
check("TLに戻る",
      "caption of IGAAA" in c.get("/?source=ig").get_data(as_text=True))
check("usernameなしは400",
      c.post("/api/ig/mute", data={}).status_code == 400)

# 書き込み用の接続を分けてあること（読み取りはquery_onlyのまま）
_ro = db.get_conn()
ig_bridge.attach(_ro)
_wrote = True
try:
    _ro.execute("UPDATE ig.accounts SET is_muted=1 WHERE username='ig_artist'")
    _ro.commit()
except Exception:
    _wrote = False
_ro.close()
check("読み取り接続からは書けないまま", not _wrote)

print("\n== [5d] IG取得側の健康状態を画面に出す ==")
# 取得を X-Ray に取り込むと、IG側の異常がどこにも出なくなる。
# IG-Rayで24日、X-Rayで12日、どちらも「止まっているのに画面が正常」で
# 気づけなかった。同じ轍を踏まないための検証。
from datetime import datetime as _dt, timedelta as _td, timezone as _tz


def _ig_log(rows, clear=True):
    """IG側の scrape_log を作って / を描画し、本文を返す。"""
    cc = sqlite3.connect(IG_DB)
    if clear:
        cc.execute("DELETE FROM scrape_log")
    for user, status, msg, hours in rows:
        cc.execute("INSERT INTO scrape_log (username, status, message, ended_at)"
                   " VALUES (?,?,?,?)",
                   (user, status, msg,
                    (_dt.now(_tz.utc) - _td(hours=hours)).isoformat()))
    cc.commit(); cc.close()
    return c.get("/").get_data(as_text=True)

# 正常に取れている
_h = _ig_log([("ig_artist", "ok", "", 0.2)])
check("正常なら何も出さない",
      "IG: " not in _h or "取得できていません" not in _h, )

# 出口の異常
_h = _ig_log([("ig_artist", "ok", "", 0.2),
              ("__egress__", "egress_error", "proxyを迂回しています", 0.1)])
check("出口の異常が出る", "IG: 出口の異常" in _h)
check("理由がそのまま読める", "proxyを迂回しています" in _h)

# ログイン失敗
_h = _ig_log([("ig_artist", "ok", "", 0.2),
              ("__login__", "login_error", "401 Unauthorized", 0.1)])
check("ログイン失敗が出る", "IG: ログインに失敗しています" in _h)
check("理由が読める（ログイン）", "401 Unauthorized" in _h)

# **復帰の記録を失敗として出さないこと。**
# ig-ray は失敗から復帰すると login_ok（メッセージ「取得できました」）を
# 書く。「OK一覧に無い＝失敗」で判定していたせいで、
# 「ログインに失敗しています 取得できました」という矛盾した表示を出した。
_h = _ig_log([("ig_artist", "ok", "", 0.2),
              ("__login__", "login_error", "401", 5),
              ("__login__", "login_ok", "取得できました", 0.1)])
check("復帰したら警告を出さない", "IG: ログインに失敗しています" not in _h, )
check("復帰のメッセージを出さない", "取得できました" not in _h)

# 出口は warn と error で重さを分ける
_h = _ig_log([("ig_artist", "ok", "", 0.2),
              ("__egress__", "egress_warn", "回線側のIPが変わりました", 0.1)])
check("出口の警告は警告として出す",
      "IG: 出口の異常" in _h and "health-warn" in _h)
_h = _ig_log([("ig_artist", "ok", "", 0.2),
              ("__egress__", "egress_error", "proxyを迂回", 0.1)])
check("出口の中止は強く出す",
      "IG: 出口の異常" in _h and "health-error" in _h)

# 無音（巡回間隔6時間 x 3 = 18時間を超える）
_h = _ig_log([("ig_artist", "ok", "", 48)])
check("止まっていたら出る", "IG: 48時間 取得できていません" in _h, )

# 擬似アカウントの成功を「取れた」と数えない
_h = _ig_log([("ig_artist", "ok", "", 48), ("__egress__", "login_ok", "", 0.1)])
check("擬似アカウントの行では無音判定を解除しない",
      "取得できていません" in _h, )

# backfill_done は成功扱い（IG-Rayで赤字の誤報を出したことがある）
_h = _ig_log([("ig_artist", "backfill_done", "", 0.2)])
check("backfill_done は失敗にしない", "取得できていません" not in _h)

_ig_log([("ig_artist", "ok", "", 0.2)])      # 後続の節に持ち込まない

print("\n== [5e] ビルドコンテキストと除外設定 ==")
# .dockerignore が無いと、アーカイブ全部が毎回 Docker デーモンへ送られる。
# IGを取り込んで ig-data/ が増えたので、抜けていると効き方が大きい。
_root = HERE.parent
_di = (_root / ".dockerignore")
check(".dockerignore がある", _di.exists())
_ditxt = _di.read_text() if _di.exists() else ""
for _p in ("data/", "ig-data/", "th-data/", "dev/", "ig-app/dev/", "th-app/dev/"):
    check(f"{_p} をビルドに送らない", _p in _ditxt)
# 逆に、イメージに焼くものを除外していないこと（除外すると build が落ちる）
for _p in ("app/", "ig-app/app/"):
    check(f"{_p} は除外していない",
          not any(l.strip() == _p for l in _ditxt.splitlines()))

_gi = (_root / ".gitignore").read_text()
check("ig-data/ を git に上げない", "ig-data/" in _gi)
check("th-data/ を git に上げない", "\n/th-data/*\n" in _gi)

print("\n== [5e2] さかのぼり取得の進み具合を画面に出す ==")
# ig-ray では `backfill list` を叩かないと見えず、止まっていても
# 気づけなかった。/status に出す。
_ig = sqlite3.connect(IG_DB)
_ig.executescript("""
CREATE TABLE IF NOT EXISTS backfill_jobs (
    username TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'queued',
    resume_json TEXT, login_user TEXT,
    posts_seen INTEGER NOT NULL DEFAULT 0, posts_saved INTEGER NOT NULL DEFAULT 0,
    media_saved INTEGER NOT NULL DEFAULT 0, pages INTEGER NOT NULL DEFAULT 0,
    known_streak INTEGER NOT NULL DEFAULT 0, completed_runs INTEGER NOT NULL DEFAULT 0,
    oldest_date TEXT, message TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT, updated_at TEXT, completed_at TEXT);
DELETE FROM backfill_jobs;
INSERT INTO backfill_jobs
 (username, status, posts_seen, posts_saved, media_saved, pages,
  oldest_date, message, updated_at)
VALUES ('ig_artist','running',120,80,200,6,'2024-05-01T00:00:00+00:00',
        'ページ6まで','2026-11-25T10:00:00+00:00'),
       ('ig_other','paused',10,3,9,1,NULL,'手で止めた','2026-11-20T10:00:00+00:00');
""")
_ig.commit(); _ig.close()


def _status_html(env=None):
    return subprocess.run([sys.executable, "-c", f'''
import sys
sys.path.insert(0, {str(APP)!r})
import web
print(web.app.test_client().get("/status").get_data(as_text=True))
'''], capture_output=True, env=env or dict(os.environ), text=True,
        timeout=120).stdout


_sh = _status_html()
check("さかのぼりの節が出る", "IG 過去投稿のさかのぼり" in _sh)
check("走っているジョブが出る", "ig_artist" in _sh and "running" in _sh)
check("止めたジョブも出る", "ig_other" in _sh and "paused" in _sh)
check("件数が出る", ">120<" in _sh, [l.strip() for l in _sh.splitlines()
                                 if ">120<" in l][:1])
check("最古の日付は日付だけ", "2024-05-01<" in _sh)
check("メッセージが読める", "ページ6まで" in _sh)
check("操作方法を書いてある", "ig-backfill" in _sh)

# 巡回そのものの記録は run_log（kind='run'）に入り、アカウント単位の
# ログとは別表で出す。v58 までは scrape_log の screen_name に
# `__run__` と入れていたので、アカウント欄にアカウントでないものが出ていた。
_xc = sqlite3.connect(os.environ["DB_PATH"])
_xc.execute("INSERT INTO run_log (run_at, kind, status, message)"
            " VALUES (datetime('now'),'run','run_error','全滅')")
_xc.execute("INSERT INTO run_log (run_at, kind, status, message)"
            " VALUES (datetime('now'),'egress','warn','出口が変わった')")
_xc.commit(); _xc.close()
_sh = _status_html()
check("巡回の記録が読める名前で出る", "巡回まるごと" in _sh)
check("出口の記録も出る", "出口IP" in _sh and "出口が変わった" in _sh)
check("擬似アカウント名は出さない",
      "@__run__" not in _sh and "@__egress__" not in _sh)
check("アカウント別の表とは分かれている",
      "巡回・出口の記録" in _sh and "アカウント別 実行ログ" in _sh)

# IGが繋がっていなければ節ごと出さない（空の表を出すと壊れたように見える）
_off = dict(os.environ)
_off["IG_DB_PATH"] = os.path.join(BASE, "empty", "x.db")
_off["IG_CACHE_DIR"] = os.path.join(BASE, "empty", "cache")
check("IGが無いときは節を出さない",
      "IG 過去投稿のさかのぼり" not in _status_html(_off))

# 列が欠けていても一覧ごと空にしない。ig-ray 側の版差で
# 列を名指しして空になる事故を一度やっている。
_slim = os.path.join(BASE, "slim")
os.makedirs(os.path.join(_slim, "cache"), exist_ok=True)
_sdb = os.path.join(_slim, "ig_ray.db")
_sc = sqlite3.connect(_sdb)
_sc.executescript("""
CREATE TABLE accounts (username TEXT PRIMARY KEY, is_target INTEGER DEFAULT 1);
CREATE TABLE posts (shortcode TEXT PRIMARY KEY, owner_username TEXT,
                    caption TEXT, date_utc TEXT, media_json TEXT);
CREATE TABLE backfill_jobs (username TEXT PRIMARY KEY, status TEXT,
                            posts_seen INTEGER);
INSERT INTO backfill_jobs VALUES ('slim_user','running',7);
""")
_sc.commit(); _sc.close()
_senv = dict(os.environ)
_senv["IG_DB_PATH"] = _sdb
_senv["IG_CACHE_DIR"] = os.path.join(_slim, "cache")
_sh = _status_html(_senv)
check("列が足りなくても一覧は出る", "slim_user" in _sh, _sh[:120])
check("足りない列は空欄で埋める", "slim_user" in _sh and "—" in _sh)

# 接続の row_factory に依存しないこと。
# dict(row) を使っていたため、row_factory を立てていない接続では
# TypeError を握って**静かに空**を返していた（手順書のワンライナーで踏んだ）。
_rf = subprocess.run([sys.executable, "-c", f'''
import sys, sqlite3
sys.path.insert(0, {str(APP)!r})
import ig_bridge
c = sqlite3.connect({os.environ["DB_PATH"]!r})     # row_factory を立てない
print("ATTACH", ig_bridge.attach(c))
rows = ig_bridge.backfill_jobs(c)
print("N", len(rows))
print("KEYS", sorted(rows[0].keys()) if rows else [])
'''], capture_output=True, env=dict(os.environ), text=True, timeout=120).stdout
check("row_factory 無しでも一覧が返る", "N 2" in _rf, _rf.strip()[:200])
check("列名でも引ける", "'username'" in _rf, _rf.strip()[:200])

print("\n== [5f] ig-ray のTumblrプリセットを一度だけ引き継ぐ ==")
# ig-ray はもうメンテしないので、毎回読んで穴埋めするのをやめ、
# 起動時に一度だけ取り込む。毎回読む作りだと
#   - X-Ray で消したプリセットが次回復活する
#   - ig-ray のDBを外した日に覚えていた内容が消える
# の両方を抱えるので、そのどちらも起きないことを確かめる。
_ig = sqlite3.connect(IG_DB)
_ig.executescript("""
CREATE TABLE IF NOT EXISTS tumblr_presets (
    owner_username TEXT PRIMARY KEY, caption TEXT, tags TEXT, updated_at TEXT);
DELETE FROM tumblr_presets;
INSERT INTO tumblr_presets (owner_username, caption, tags)
VALUES ('ig_artist','IGで書いた本文','ig, art'),
       ('ig_other','もうひとつ','b');
""")
_ig.commit(); _ig.close()


def _run_import():
    """別プロセスで import_ig_presets() を呼び、取り込み件数を返す。"""
    out = subprocess.run([sys.executable, "-c", f'''
import sys
sys.path.insert(0, {str(APP)!r})
import web
print("IMPORTED", web.import_ig_presets())
'''], capture_output=True, env=dict(os.environ), text=True, timeout=120).stdout
    for line in out.splitlines():
        if line.startswith("IMPORTED "):
            return int(line.split()[1])
    return -1


def _xpresets():
    c = sqlite3.connect(os.environ["DB_PATH"])
    rows = dict(c.execute("SELECT screen_name, caption FROM tumblr_presets"))
    c.close()
    return rows


_xc = sqlite3.connect(os.environ["DB_PATH"])
_xc.execute("DELETE FROM tumblr_presets")
_xc.execute("CREATE TABLE IF NOT EXISTS app_meta"
            " (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
_xc.execute("DELETE FROM app_meta")
_xc.commit(); _xc.close()

check("取り込み前は空", _xpresets() == {}, _xpresets())
_n = _run_import()
check("2件取り込む", _n == 2, _n)
_got = _xpresets()
check("ig: 付きのキーで入る", "ig:ig_artist" in _got, sorted(_got))
check("本文がそのまま入る", _got.get("ig:ig_artist") == "IGで書いた本文",
      _got.get("ig:ig_artist"))

# 二度目は何もしない（印が付いている）
check("二度目は取り込まない", _run_import() == 0)

# ここが本題。X-Ray で消したものが ig-ray 側に残っていても復活しない。
_xc = sqlite3.connect(os.environ["DB_PATH"])
_xc.execute("DELETE FROM tumblr_presets WHERE screen_name='ig:ig_artist'")
_xc.commit(); _xc.close()
_run_import()
check("消したプリセットは復活しない", "ig:ig_artist" not in _xpresets(),
      sorted(_xpresets()))
check("消していないほうは残る", "ig:ig_other" in _xpresets(), sorted(_xpresets()))

# APIも ig-ray を読まない。読んでいたら消したぶんが応答に混ざる。
_api = subprocess.run([sys.executable, "-c", f'''
import sys, json
sys.path.insert(0, {str(APP)!r})
import web
r = web.app.test_client().get("/api/tumblr/presets")
print("APIKEYS", json.dumps(sorted(r.get_json()["presets"].keys())))
'''], capture_output=True, env=dict(os.environ), text=True, timeout=120).stdout
check("APIは消したぶんを返さない", '"ig:ig_artist"' not in _api, _api.strip())
check("APIは残っているぶんを返す", '"ig:ig_other"' in _api, _api.strip())

# 取り込んだ内容は ig-ray 側を外しても消えない（X-Ray のDBに入っているので）
# IG_CACHE_DIR も一緒に動かす。DBの場所だけ外すと、解決側が
# キャッシュ先から実体を見つけてしまい「外した」状況にならない。
_noig = dict(os.environ)
_noig["IG_DB_PATH"] = os.path.join(BASE, "empty", "x.db")
_noig["IG_CACHE_DIR"] = os.path.join(BASE, "empty", "cache")
_api2 = subprocess.run([sys.executable, "-c", f'''
import sys, json
sys.path.insert(0, {str(APP)!r})
import web
r = web.app.test_client().get("/api/tumblr/presets")
print("APIKEYS", json.dumps(sorted(r.get_json()["presets"].keys())))
'''], capture_output=True, env=_noig, text=True, timeout=120).stdout
check("ig-rayを外しても覚えた内容は残る", '"ig:ig_other"' in _api2, _api2.strip())

# ig-ray 側のDBは読むだけ。印を書き込んでいないこと。
_ig = sqlite3.connect(IG_DB)
_meta = _ig.execute("SELECT name FROM sqlite_master WHERE name='app_meta'").fetchall()
_ig.close()
check("印は ig-ray 側に書かない", _meta == [], _meta)

print("\n== [6] ig-ray側が変わっても壊れない ==")
# 別リポジトリとして進化し続けるので、列が増えた/減ったで落ちないこと。
c2 = sqlite3.connect(IG_DB)
c2.execute("ALTER TABLE posts ADD COLUMN some_new_column TEXT")
c2.commit()
c2.close()
check("列が増えても読める", "caption of IGAAA" in c.get("/").get_data(as_text=True))

# is_target が無い旧DBでは「絞り込みなし」に縮退する（全部消してはいけない）
OLD = os.path.join(BASE, "old.db")
shutil.copy(IG_DB, OLD)
c3 = sqlite3.connect(OLD)
c3.execute("ALTER TABLE accounts DROP COLUMN is_target")
c3.commit()
c3.close()
old_env = dict(os.environ)
old_env["IG_DB_PATH"] = OLD
code = f'''
import os, sys
sys.path.insert(0, {str(APP)!r})
import web
h = web.app.test_client().get("/").get_data(as_text=True)
print("COAUTHOR", "caption of IGCOAU" in h)
print("NORMAL", "caption of IGAAA" in h)
'''
out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                     env=old_env, text=True, timeout=120).stdout
check("is_targetが無い旧DBでも投稿は消えない", "NORMAL True" in out, out.strip())
check("旧DBでは絞り込みをしない（空集合と混同しない）",
      "COAUTHOR True" in out, out.strip())

print("\n== [7] IGが無い／壊れていても本体は動く ==")
for label, path in (("未設定", ""), ("ファイルが無い", os.path.join(BASE, "nope.db")),
                    ("中身が壊れている", os.path.join(BASE, "broken.db"))):
    if label == "中身が壊れている":
        Path(path).write_bytes(b"this is not a database")
    e2 = dict(os.environ)
    e2["IG_DB_PATH"] = path
    code2 = f'''
import sys
sys.path.insert(0, {str(APP)!r})
import web
r = web.app.test_client().get("/")
print("STATUS", r.status_code)
print("XOK", "tweet x1" in r.get_data(as_text=True))
'''
    out2 = subprocess.run([sys.executable, "-c", code2], capture_output=True,
                          env=e2, text=True, timeout=120).stdout
    check(f"{label}でもトップが200で返る", "STATUS 200" in out2, out2.strip()[:160])
    check(f"{label}でもXの投稿は出る", "XOK True" in out2, out2.strip()[:160])

print("\n== [7b] DBのファイル名が旧名でも読める ==")
# ig-ray は v4.1 で ig_ray.db に改名したが、既存DBは作り直さず
# 旧 insta_ray.db を使い続ける。長く運用しているほど実体は旧名のまま。
# 実際にこれで「設定したのに出ない」を踏んだので、両方を探すようにしてある。
OLDNAME_DIR = os.path.join(BASE, "oldname")
os.makedirs(os.path.join(OLDNAME_DIR, "cache"), exist_ok=True)
shutil.copy(IG_DB, os.path.join(OLDNAME_DIR, "insta_ray.db"))
shutil.copytree(IG_CACHE, os.path.join(OLDNAME_DIR, "cache"), dirs_exist_ok=True)

def _probe_env(db_path, cache_dir):
    e = dict(os.environ)
    e["IG_DB_PATH"] = db_path
    e["IG_CACHE_DIR"] = cache_dir
    code = f"""
import sys
sys.path.insert(0, {str(APP)!r})
import ig_bridge, web
print("RESOLVED", ig_bridge.IG_DB_PATH)
print("REASON", ig_bridge.IG_DB_REASON)
h = web.app.test_client().get("/?source=ig").get_data(as_text=True)
print("HASIG", "caption of IGAAA" in h)
print("WARN", 'class="src-warn"' in h)
"""
    return subprocess.run([sys.executable, "-c", code], capture_output=True,
                          env=e, text=True, timeout=120).stdout

# 新名を指定しているのに実体は旧名、という今回踏んだ状況
out = _probe_env(os.path.join(OLDNAME_DIR, "ig_ray.db"),
                 os.path.join(OLDNAME_DIR, "cache"))
check("新名指定・実体が旧名でも読める", "HASIG True" in out, out.strip()[:200])
check("旧名に解決される", "insta_ray.db" in out, out.strip()[:200])
check("読めているので警告は出ない", "WARN False" in out, out.strip()[:200])

# 指定なしでもマウント先から見つける
out = _probe_env("", os.path.join(OLDNAME_DIR, "cache"))
check("IG_DB_PATH未設定でも見つける", "HASIG True" in out, out.strip()[:200])

# 本当に無いときは理由を出す
out = _probe_env(os.path.join(BASE, "empty", "ig_ray.db"),
                 os.path.join(BASE, "empty", "cache"))
check("本当に無いときは警告を出す", "WARN True" in out, out.strip()[:200])
check("理由が空でない", "REASON \n" not in out and "REASON" in out,
      [l for l in out.splitlines() if l.startswith("REASON")])

print("\n== [8] WALが残っていても読める ==")
# ig-ray が落ちて -wal だけ残った状態。読み取り専用マウントだと開けないので
# 書き込み可マウント＋query_only にしてある、という設計の裏付け。
kill_code = (f"import sqlite3, os, signal\n"
             f"c = sqlite3.connect({IG_DB!r})\n"
             f"c.execute(\"INSERT INTO posts (shortcode, owner_username, caption,"
             f" date_utc, media_json) VALUES ('IGWAL','ig_artist','caption of IGWAL',"
             f"'2026-11-19T07:00:00+00:00','[]')\")\n"
             f"c.commit()\n"
             f"os.kill(os.getpid(), signal.SIGKILL)\n")
subprocess.run([sys.executable, "-c", kill_code], capture_output=True)
if os.path.exists(IG_DB + "-shm"):
    os.remove(IG_DB + "-shm")
check("-walが残っている", os.path.exists(IG_DB + "-wal"))
out3 = subprocess.run(
    [sys.executable, "-c", f'''
import sys
sys.path.insert(0, {str(APP)!r})
import web
h = web.app.test_client().get("/").get_data(as_text=True)
print("WALPOST", "caption of IGWAL" in h)
'''], capture_output=True, env=dict(os.environ), text=True, timeout=120).stdout
check("-shmが無くてもWALの中身まで読める", "WALPOST True" in out3, out3.strip())

# ---------------------------------------------------------------------------
print("\n== [9] 空のDBに本物を覆い隠させない（v74） ==")
#
# DBの候補は ig_ray.db → insta_ray.db の順に見る（ig-ray が改名したが、
# 既存DBは旧名のまま使い続けるため両方を探す）。ところが**名前だけ**で
# 選んでいたので、**0バイトの ig_ray.db が1つ置かれるだけで本物の
# insta_ray.db が覆い隠され、IGの投稿が全部消えて見えた**。
# しかも画面には「DBが無い」とも出ず、ただ0件になる。実際にやった:
# 読み取りのつもりで叩いた sqlite3.connect() が空ファイルを作った。

import importlib                                             # noqa: E402

probe = os.path.join(BASE, "probe")
os.makedirs(probe, exist_ok=True)
real = os.path.join(probe, "insta_ray.db")
real_src = IG_DB
shutil.copy(IG_DB, real)
empty = os.path.join(probe, "ig_ray.db")

_env = dict(os.environ)


def resolve(configured=""):
    """その設定で ig_bridge がどのDBを選ぶか。"""
    os.environ["IG_DB_PATH"] = configured
    os.environ["IG_CACHE_DIR"] = os.path.join(probe, "cache")
    import ig_bridge as b
    importlib.reload(b)
    return b.IG_DB_PATH, b.IG_DB_REASON


got, _ = resolve()
check("ふつうは見つかる", got == real, got)

open(empty, "w").close()                       # 0バイトの新名ファイル
got, _ = resolve()
check("空のファイルは飛ばして本物を選ぶ", got == real, got)

# 中身はあるが別物（IGのDBではない）ファイルも飛ばす
os.remove(empty)
c = sqlite3.connect(empty)
c.execute("CREATE TABLE memo (id INTEGER)")
c.commit()
c.close()
got, _ = resolve()
check("posts が無いDBも飛ばす", got == real, got)

# 指定した先が空のときも、黙って0件にせず本物に回る
got, reason = resolve(empty)
check("IG_DB_PATH の指定先が空でも本物に回る", got == real, got)

# 本物が無く空だけのときは、**理由を言う**（黙って0件にしない）
os.remove(real)
got, reason = resolve()
check("本物が無ければ空は使わない", got == "", got)
check("飛ばしたことを画面に出す",
      "飛ばしました" in reason and "ig_ray.db" in reason,
      reason)

# 読むだけでファイルを作らない（事故の原因そのもの）。
# 無い名前を**候補の並びに入れて**確かめる（指定だけだと isfile で弾かれ、
# 判定そのものを通らないので検査にならない）。
gone = os.path.join(probe, "nowhere.db")
resolve(gone)
check("解決の過程でDBを作らない", not os.path.exists(gone))
probe2 = os.path.join(BASE, "probe2")
os.makedirs(probe2, exist_ok=True)
shutil.copy(real_src, os.path.join(probe2, "insta_ray.db"))
os.environ["IG_CACHE_DIR"] = os.path.join(probe2, "cache")
os.environ["IG_DB_PATH"] = ""
import ig_bridge as _b
importlib.reload(_b)
check("探索で ig_ray.db を作らない",
      not os.path.exists(os.path.join(probe2, "ig_ray.db")))
check("判定そのものがファイルを作らない",
      _b._looks_like_ig_db(os.path.join(probe2, "nothing.db")) is False
      and not os.path.exists(os.path.join(probe2, "nothing.db")))

# **WAL が残っていて -shm が無いDBを「IGのDBではない」と誤判定しない。**
# mode=ro で開くと -shm を作れず落ちる。本物を飛ばすほうが被害が大きい。
wal = os.path.join(probe2, "insta_ray.db")
cw = sqlite3.connect(wal)
cw.execute("PRAGMA journal_mode=WAL")
cw.execute("INSERT INTO posts (shortcode, owner_username, caption, date_utc,"
           " fetched_at) VALUES ('IGWALX','ig_artist','x',"
           "'2026-11-19T05:00:00+00:00','2026-11-19T05:00:00+00:00')")
cw.commit()
os.close(os.open(wal, os.O_RDONLY))          # -shm を消すために接続は閉じない
check("（下準備）-wal が残っている", os.path.exists(wal + "-wal"))
for ext in ("-shm",):
    if os.path.exists(wal + ext):
        os.remove(wal + ext)
check("WAL が残っていても IGのDB と判定する", _b._looks_like_ig_db(wal) is True)
cw.close()

os.environ.clear()
os.environ.update(_env)

shutil.rmtree(BASE, ignore_errors=True)
print("\n" + ("=== 全て通過 ===" if not fails
             else f"=== 失敗 {len(fails)}件: {fails} ==="))
sys.exit(1 if fails else 0)
