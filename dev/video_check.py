"""
動画の取得と再生（v77）の検査。

押されたものだけ落とす、という作りなので、気にするのは4つ:

 1. **二重に落とさない。** 連打・複数タブ・無限スクロールの再描画で
    同じ動画に何度も要求が来る。落とすのは1回で済むこと。
 2. **途中のファイルを見せない。** 落としている最中に別のタブが
    再生を始めると、壊れた mp4 を掴む。書き切ってから名前を付けること。
 3. **Range に応える。** 返せないとシークができず、ブラウザによっては
    再生そのものが始まらない。
 4. **置き場が無限に増えない。** 上限を超えたら、最後に見てから
    いちばん経ったものから消える。

実際のネットワークには出ない。取得先はこの場で立てた HTTP サーバにする
（本物の video.twimg.com を叩くと、検査のたびにXへ要求が飛ぶ）。
"""
import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = tempfile.mkdtemp(prefix="videochk")
for sub in ("images", "cache"):
    os.makedirs(os.path.join(BASE, sub), exist_ok=True)
os.environ.update({
    "DB_PATH": os.path.join(BASE, "data.db"),
    "IMAGES_DIR": os.path.join(BASE, "images"),
    "CACHE_DIR": os.path.join(BASE, "cache"),
    "TWITTER_COOKIES_FILE": os.path.join(BASE, "cookies.txt"),
    "ACCOUNTS_JSON_PATH": os.path.join(BASE, "accounts.json"),
    "TWSCRAPE_DB": os.path.join(BASE, "pool.db"),
    "VIDEO_CACHE_MAX_GB": "0.000004",      # 約4KB。上限の動きを見るため
    "VIDEO_MAX_MB": "1",
})
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import db                                                    # noqa: E402
import videos                                                # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


# ---------------------------------------------------------------------------
# 取得先のふり（本物のXは叩かない）
# ---------------------------------------------------------------------------
BODY = b"\x00\x00\x00\x18ftypmp42" + b"x" * 2000      # mp4らしい頭 + 中身
hits = {"n": 0}
slow = {"on": False}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hits["n"] += 1
        if slow["on"]:
            time.sleep(0.6)        # 落としている最中を作る
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
SRC = f"http://127.0.0.1:{srv.server_address[1]}/v.mp4"
VARIANTS = [{"url": SRC + "?low", "bitrate": 320000, "type": "video/mp4"},
            {"url": SRC, "bitrate": 2176000, "type": "video/mp4"},
            {"url": SRC + "?hls", "bitrate": 0, "type": "application/x-mpegURL"}]

# ---------------------------------------------------------------------------
print("\n[1] どれを落とすか")
# ---------------------------------------------------------------------------
best = videos.best_variant(VARIANTS)
check("いちばん画質の良い mp4 を選ぶ", best and best["bitrate"] == 2176000,
      str(best))
check("HLS(m3u8) は選ばない",
      videos.best_variant([VARIANTS[2]]) is None)
check("mp4が無ければ諦める", videos.best_variant([]) is None)

# ---------------------------------------------------------------------------
print("\n[2] 落とす")
# ---------------------------------------------------------------------------
hits["n"] = 0
ok, detail = videos.fetch("1001", 0, VARIANTS)
check("落とせる", ok, detail)
check("置き場に入っている", videos.have("1001", 0))
check("中身が合っている",
      open(videos.local_path("1001", 0), "rb").read() == BODY)

ok2, detail2 = videos.fetch("1001", 0, VARIANTS)
check("もう一度押しても落とし直さない", ok2 and hits["n"] == 1,
      f"{hits['n']}回 取りに行った")

# 同時に押されても1回だけ
hits["n"] = 0
slow["on"] = True
results = []


def grab():
    results.append(videos.fetch("1002", 0, VARIANTS))


ths = [threading.Thread(target=grab) for _ in range(4)]
[t.start() for t in ths]
[t.join() for t in ths]
slow["on"] = False
check("同時に4回押しても取得は1回", hits["n"] == 1, f"{hits['n']}回")
check("4つとも成功を返す", all(r[0] for r in results), str(results))

# 途中のファイルを置き場に見せない
check("途中の .part が残っていない",
      not [f for f in os.listdir(videos.VIDEO_DIR) if ".part" in f],
      str(os.listdir(videos.VIDEO_DIR)))

# 大きすぎるものは拒む
videos.MAX_MB = 0.0001          # 約100バイト
ok3, detail3 = videos.fetch("1003", 0, VARIANTS)
check("大きすぎる動画は落とさない", not ok3, detail3)
check("拒んだものは置き場に残らない", not videos.have("1003", 0))
videos.MAX_MB = 1

# 変なIDでパスを抜けられない
ok4, _ = videos.fetch("../../etc/passwd", 0, VARIANTS)
check("おかしなIDは弾く", not ok4)
check("mp4のURLが無ければ落とさない",
      videos.fetch("1004", 0, [])[0] is False)

# ---------------------------------------------------------------------------
print("\n[3] 置き場の上限")
# ---------------------------------------------------------------------------
# 上限は約4KB、1本2016バイト。3本目を入れると1本消える
videos.fetch("2001", 0, VARIANTS)
time.sleep(0.02)
videos.fetch("2002", 0, VARIANTS)
time.sleep(0.02)
before = {f for f, _, _ in videos.entries()}
videos.fetch("2003", 0, VARIANTS)
after = {f for f, _, _ in videos.entries()}
check("上限を超えたら古いものが消える", len(after) < len(before) + 1,
      f"{len(before)}本 → {len(after)}本")
check("いま落としたものは消さない", "2003-0.mp4" in after, str(sorted(after)))
check("合計が上限以下に収まる",
      videos.total_bytes() <= videos.CAP_GB * 1024 ** 3,
      f"{videos.total_bytes()}バイト")

# 見ると「最後に見た時刻」が更新され、消される順が後ろになる
keep = sorted(videos.entries(), key=lambda e: e[2])[0][0]
videos.touch(*videos.parse_name(keep))
oldest_now = sorted(videos.entries(), key=lambda e: e[2])[0][0]
check("見たものは消されにくくなる", oldest_now != keep,
      f"{keep} → {oldest_now}")

# ---------------------------------------------------------------------------
print("\n[4] 画面から")
# ---------------------------------------------------------------------------
db.init_db()
conn = db.get_conn()
now = datetime.now(timezone.utc)
# 監視対象として登録しておかないとタイムラインに出てこない
conn.execute("INSERT OR IGNORE INTO accounts (screen_name, display_name,"
             " categories) VALUES ('dummy_dev','架空の開発者','[]')")
vj = json.dumps([{"thumb": "https://pbs.example.test/t.jpg",
                  "url": "https://x.com/dummy/status/3001",
                  "duration": 12000, "variants": VARIANTS}])
conn.execute("""INSERT INTO tweets (tweet_id, screen_name, content, created_at,
    url, like_count, retweet_count, reply_count, media_json, video_json,
    local_media_json, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
             ("3001", "dummy_dev", "動画つきの疑似投稿", now.isoformat(),
              "https://x.com/dummy/status/3001", 1, 0, 0, "[]", vj, "[]",
              now.isoformat()))
# v77 より前に取り込んだ投稿（variants が無い）
conn.execute("""INSERT INTO tweets (tweet_id, screen_name, content, created_at,
    url, like_count, retweet_count, reply_count, media_json, video_json,
    local_media_json, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
             ("3002", "dummy_dev", "古い動画つき投稿", now.isoformat(),
              "https://x.com/dummy/status/3002", 1, 0, 0, "[]",
              json.dumps([{"thumb": "https://pbs.example.test/u.jpg",
                           "url": "https://x.com/dummy/status/3002"}]),
              "[]", now.isoformat()))
conn.commit()
conn.close()

import web                                                   # noqa: E402

cl = web.app.test_client()

r = cl.post("/api/video/fetch", data={"tweet_id": "3001", "index": "0"})
j = r.get_json()
check("再生ボタンで落とせる", j.get("ok"), str(j))
check("再生用のURLを返す", j.get("url") == "/video/3001/0", str(j.get("url")))

r = cl.get("/video/3001/0")
check("動画を配信できる", r.status_code == 200, str(r.status_code))
check("mp4として返す", r.headers["Content-Type"].startswith("video/mp4"),
      r.headers["Content-Type"])
check("Range に対応している（シークできる）",
      r.headers.get("Accept-Ranges") == "bytes",
      str(r.headers.get("Accept-Ranges")))

r = cl.get("/video/3001/0", headers={"Range": "bytes=10-19"})
check("途中から返せる", r.status_code == 206, str(r.status_code))
check("要求した分だけ返す", r.data == BODY[10:20], str(len(r.data)))

r = cl.get("/video/3001/9")
check("無い動画は404", r.status_code == 404, str(r.status_code))
r = cl.get("/video/..%2f..%2fetc%2fpasswd/0")
check("パスを抜けられない", r.status_code in (404, 308), str(r.status_code))

# 古い取得分は落とせない。**Xへの導線を返す**（黙って失敗しない）
r = cl.post("/api/video/fetch", data={"tweet_id": "3002", "index": "0"})
j = r.get_json()
check("v77より前の投稿は落とせないと伝える", not j.get("ok"), str(j))
check("そのときXのURLを返す",
      j.get("fallback") == "https://x.com/dummy/status/3002",
      str(j.get("fallback")))

# 画面に出るか
h = cl.get("/").get_data(as_text=True)
check("落とし済みは「再生」と出る", 'data-local="/video/3001/0"' in h)
check("古い投稿はXへ飛ばす", 'href="https://x.com/dummy/status/3002"' in h)

# ギャラリーの動画タブ
h = cl.get("/gallery?kind=video").get_data(as_text=True)
check("動画タブに出る", "3001" in h and "vid-card" in h)
check("容量が出る", "MB" in h)
h2 = cl.get("/gallery").get_data(as_text=True)
check("画像タブから動画タブへ行ける", 'href="/gallery?kind=video"' in h2)

# 消す
r = cl.post("/api/video/delete", data={"tweet_id": "3001", "index": "0"})
check("動画タブから消せる", r.get_json().get("ok"), str(r.get_json()))
check("ファイルが消えている", not videos.have("3001", 0))
r = cl.post("/api/video/delete", data={"tweet_id": "3001", "index": "0"})
check("二度消しても壊れない", r.status_code == 404, str(r.status_code))

# 消したあと、また落とせる（取り返しがつく）
r = cl.post("/api/video/fetch", data={"tweet_id": "3001", "index": "0"})
check("消しても押せば落とし直せる", r.get_json().get("ok"))

# ---------------------------------------------------------------------------
print("\n[5] 取得の経路")
# ---------------------------------------------------------------------------
# 動画は**取得用プロキシを通す**（画像と同じ出口）。通知とは逆の約束なので、
# どちらの意図で書かれたのかが分かるようにしておく。
src = open(os.path.join(HERE, "..", "app", "videos.py"), encoding="utf-8").read()
check("プロキシを素通ししていない（urlopenのまま）",
      "ProxyHandler" not in src,
      "ProxyHandler を入れると取得用の回線を通らなくなる")
compose = open(os.path.join(HERE, "..", "docker-compose.yml"),
               encoding="utf-8").read()
web_block = compose[compose.find("\n  web:"):compose.find("\n  ig-")]
check("web に取得用プロキシが渡っている", "HTTP_PROXY" in web_block)

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
