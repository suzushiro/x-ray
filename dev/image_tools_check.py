"""
画像メンテナンス用スクリプトの検査。

`app/repair_images.py` / `app/dedupe_images.py` / `app/diagnose_images.py` は
**DBを書き換え、ファイルを消し、ハードリンクに置き換える**のに、
検査が1つも無かった（カバレッジ 0%）。リポジトリの中で一番危ないコードが
一番検査されていない状態だった。

実際にその穴から1つ出てきた（下の [4]）:

  dedupe → cleanup_cache の順に動かすと、**ディスクを1バイトも
  節約せずにローカル保存を捨てる**。mtime は inode の属性なので、
  キャッシュ側を永続側（古い）にリンクした瞬間に見かけの日付が古くなり、
  保持期間の判定で即削除される。sync_db_paths はファイル名が違うので
  実体を見つけられず、パスが None になる。
  元が消えても残すためのアーカイブなので、これは実害。

ここで確かめること:
  - --dry-run が本当に何も変えない（ファイルもDBも）
  - repair がパスを貼り直す／無いものだけ null にする／正常な行を触らない
  - dedupe が実体を共有させる／DBを変えない／代表を永続側にする
  - dedupe の後に cleanup を動かしてもローカル保存を失わない
  - diagnose が落ちない（壊れているときに頼る道具なので）
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
BASE = os.environ.get("IMGTOOLS_CHECK_DIR") or tempfile.mkdtemp(prefix="imgchk")

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


JPEG = b"\xff\xd8" + b"X" * 64 + b"\xff\xd9"
JPEG2 = b"\xff\xd8" + b"Y" * 64 + b"\xff\xd9"


def fresh(name, *, days_old=None):
    """まっさらな作業場とDBを作り、環境変数を返す。"""
    root = os.path.join(BASE, name)
    shutil.rmtree(root, ignore_errors=True)
    for sub in ("images", "cache"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    env = dict(os.environ)
    env.update({
        "DB_PATH": os.path.join(root, "data.db"),
        "IMAGES_DIR": os.path.join(root, "images"),
        "CACHE_DIR": os.path.join(root, "cache"),
        "TWITTER_COOKIES_FILE": os.path.join(root, "c.txt"),
        "ACCOUNTS_JSON_PATH": os.path.join(root, "a.json"),
        "TWSCRAPE_DB": os.path.join(root, "p.db"),
        "PERSIST_CATEGORIES": "art",
        "CACHE_RETENTION_DAYS": "30",
        # 再DLは外に出るので検査では止める
        "SAVE_IMAGES": "1",
    })
    return root, env


def run(script, env, *args):
    return subprocess.run([sys.executable, os.path.join(APP, script), *args],
                          capture_output=True, text=True, env=env, timeout=180)


def run_with_fake_download(env, *args):
    """
    repair_images を、再ダウンロードだけ偽物に差し替えて走らせる。

    この検査環境は外に出られないので、本物の download_image は必ず失敗する。
    失敗すると「墓標を見て諦めた」のと「取りに行って失敗した」のが
    同じ結果（パスが None）になり、**墓標の検査が空回りする**。
    成功するダウンロードを置いて初めて差が出る。
    """
    stub = f'''
import sys, os, json
sys.path.insert(0, {APP!r})
import scraper

def fake(url, screen_name, tweet_id, idx, persist=False, conn=None):
    """実際に保存したことにして、ファイルも置く。"""
    import cache_utils as cu
    d = cu.IMAGES_DIR if persist else cu.CACHE_DIR
    os.makedirs(d, exist_ok=True)
    name = f"{{screen_name}}_{{tweet_id}}_{{idx}}.jpg"
    with open(os.path.join(d, name), "wb") as f:
        f.write(b"\\xff\\xd8FAKE\\xff\\xd9")
    return ("/images/" if persist else "/cache/") + name

scraper.download_image = fake
import repair_images
repair_images.download_image = fake
repair_images.main()
'''
    return subprocess.run([sys.executable, "-c", stub, *args],
                          capture_output=True, text=True, env=env, timeout=180)


def setup_db(env, rows, accounts=(("alice", '["art"]'), ("bob", '["news"]'))):
    """rows = [(tweet_id, screen_name, [remote...], [local...])]"""
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.path.insert(0, %r); import db; db.init_db()"
                    % APP], env=env, capture_output=True, timeout=120)
    c = sqlite3.connect(env["DB_PATH"])
    for sn, cats in accounts:
        c.execute("INSERT OR REPLACE INTO accounts (screen_name, display_name,"
                  " categories) VALUES (?,?,?)", (sn, sn.title(), cats))
    for tid, sn, remotes, locals_ in rows:
        c.execute("""
            INSERT OR REPLACE INTO tweets (tweet_id, screen_name, content,
                created_at, url, media_json, local_media_json, fetched_at)
            VALUES (?,?,'本文','2026-01-01T00:00:00+09:00','u',?,?,'x')
        """, (tid, sn, json.dumps(remotes), json.dumps(locals_)))
    c.commit()
    c.close()


def paths_of(env, tid, table="tweets"):
    c = sqlite3.connect(env["DB_PATH"])
    r = c.execute(f"SELECT local_media_json FROM {table} WHERE tweet_id=?",
                  (tid,)).fetchone()
    c.close()
    return json.loads(r[0]) if r and r[0] else None


def snapshot(root):
    """ファイルの (名前→(サイズ, inode)) と内容のハッシュを取る。"""
    out = {}
    for d in ("images", "cache"):
        p = os.path.join(root, d)
        for fn in sorted(os.listdir(p)):
            st = os.stat(os.path.join(p, fn))
            out[f"{d}/{fn}"] = (st.st_size, st.st_ino)
    return out


# ---------------------------------------------------------------------
print("== [1] repair: パスの貼り直し ==")

root, env = fresh("repair1")
# 実ファイルは /images/ にあるのに、DBは /cache/ を指している
open(os.path.join(root, "images", "alice_1_1.jpg"), "wb").write(JPEG)
setup_db(env, [("1", "alice", ["https://p/1.jpg"], ["/cache/alice_1_1.jpg"])])

r = run("repair_images.py", env, "--dry-run")
check("dry-run が走る", r.returncode == 0, r.stderr[-200:])
check("dry-run はDBを変えない",
      paths_of(env, "1") == ["/cache/alice_1_1.jpg"], str(paths_of(env, "1")))
check("dry-run と表示する", "[DRY-RUN]" in r.stdout)

r = run("repair_images.py", env, "--no-download")
check("本番は走る", r.returncode == 0, r.stderr[-200:])
check("実ファイルの場所に貼り直す",
      paths_of(env, "1") == ["/images/alice_1_1.jpg"], str(paths_of(env, "1")))
check("貼り直し件数を報告する", "パス貼り直し   : 1" in r.stdout,
      [l for l in r.stdout.splitlines() if "貼り直し" in l])

# 正常な行は触らない
before = paths_of(env, "1")
r = run("repair_images.py", env, "--no-download")
check("正常な行は触らない", paths_of(env, "1") == before)
check("対象0件と報告する", "修復対象ツイート : 0" in r.stdout,
      [l for l in r.stdout.splitlines() if "修復対象" in l])

print("\n== [2] repair: どこにも無いものは null にする ==")

root, env = fresh("repair2")
setup_db(env, [
    ("1", "alice", ["https://p/1.jpg"], ["/cache/missing.jpg"]),
    ("2", "bob", ["https://p/2.jpg", "https://p/3.jpg"],
     ["/images/also_missing.jpg", None]),
])
r = run("repair_images.py", env, "--no-download")
check("無いものは null になる", paths_of(env, "1") == [None],
      str(paths_of(env, "1")))
check("もともと null の枠はそのまま", paths_of(env, "2") == [None, None],
      str(paths_of(env, "2")))
check("null化を報告する", "null化(リモート): 2" in r.stdout,
      [l for l in r.stdout.splitlines() if "null化" in l])

# ブックマークにも同じ修正が入る
root, env = fresh("repair3")
open(os.path.join(root, "images", "alice_1_1.jpg"), "wb").write(JPEG)
setup_db(env, [("1", "alice", ["https://p/1.jpg"], ["/cache/alice_1_1.jpg"])])
c = sqlite3.connect(env["DB_PATH"])
c.execute("""INSERT INTO bookmarks (tweet_id, screen_name, display_name,
    content, created_at, url, media_json, local_media_json, categories,
    bookmarked_at) VALUES ('1','alice','Alice','本文','2026-01-01','u',
    '["https://p/1.jpg"]','["/cache/alice_1_1.jpg"]','["art"]','2026-01-02')""")
c.commit()
c.close()
run("repair_images.py", env, "--no-download")
check("ブックマークも直る",
      paths_of(env, "1", "bookmarks") == ["/images/alice_1_1.jpg"],
      str(paths_of(env, "1", "bookmarks")))

print("\n== [2b] repair: 手動削除済みは取り直さない ==")

# 墓標（deleted_media）は「その画像は二度と表示も取得もしない」という約束。
# scraper.py の通常経路は見ているが、repair だけ見ていなかった。
#
# 自分の投稿では手動削除でパスが None になるので発火しない。効くのは
# 「別の投稿が同じ画像URLを参照していて、そちらのファイルが失われた」場合。
root, env = fresh("tomb")
setup_db(env, [
    ("1", "alice", ["https://p/X.jpg"], [None]),            # ここを手動削除した
    ("2", "bob", ["https://p/X.jpg"], ["/cache/bob_2_1.jpg"]),  # 同じ画像・別ファイル
])
c = sqlite3.connect(env["DB_PATH"])
c.execute("INSERT INTO deleted_media (remote_url, tweet_id, screen_name,"
          " deleted_at) VALUES ('https://p/X.jpg','1','alice','2026-01-01')")
c.commit()
c.close()

# ダウンロードが**成功する**状態で走らせる。そうしないと
# 「墓標で諦めた」と「取りに行って失敗した」が区別できない。
r = run_with_fake_download(env)
check("墓標があれば取り直さない", r.returncode == 0, r.stderr[-200:])
check("その枠は null になる", paths_of(env, "2") == [None],
      str(paths_of(env, "2")))
check("取り直さなかったと報告する", "手動削除済みで取り直さず: 1" in r.stdout,
      [l for l in r.stdout.splitlines() if "手動削除" in l])
check("再ダウンロード0件", "再ダウンロード : 0" in r.stdout,
      [l for l in r.stdout.splitlines() if "再ダウンロード" in l])
check("ファイルを作っていない",
      not os.path.exists(os.path.join(root, "cache", "bob_2_1.jpg"))
      and not os.path.exists(os.path.join(root, "images", "bob_2_1.jpg")))

print("\n== [3] dedupe: 実体を共有させる ==")

root, env = fresh("dedupe1")
# 同じ中身が2つ（別名）。片方は永続、片方はキャッシュ
open(os.path.join(root, "images", "alice_1_1.jpg"), "wb").write(JPEG)
open(os.path.join(root, "cache", "bob_2_1.jpg"), "wb").write(JPEG)
# 中身が違うものも置いて、巻き込まれないことを見る
open(os.path.join(root, "cache", "carol_3_1.jpg"), "wb").write(JPEG2)
setup_db(env, [
    ("1", "alice", ["https://p/X.jpg"], ["/images/alice_1_1.jpg"]),
    ("2", "bob", ["https://p/X.jpg"], ["/cache/bob_2_1.jpg"]),
])

snap_before = snapshot(root)
r = run("dedupe_images.py", env, "--dry-run")
check("dry-run が走る", r.returncode == 0, r.stderr[-200:])
check("dry-run はファイルを変えない", snapshot(root) == snap_before)
check("dry-run でも件数を出す", "ハードリンク化 : 1" in r.stdout,
      [l for l in r.stdout.splitlines() if "ハードリンク" in l])

db_before = (paths_of(env, "1"), paths_of(env, "2"))
r = run("dedupe_images.py", env)
check("本番が走る", r.returncode == 0, r.stderr[-200:])

st_a = os.stat(os.path.join(root, "images", "alice_1_1.jpg"))
st_b = os.stat(os.path.join(root, "cache", "bob_2_1.jpg"))
st_c = os.stat(os.path.join(root, "cache", "carol_3_1.jpg"))
check("同じ中身が実体を共有する", st_a.st_ino == st_b.st_ino)
check("リンク数が2になる", st_a.st_nlink == 2, str(st_a.st_nlink))
check("中身が違うものは巻き込まない", st_c.st_ino not in (st_a.st_ino,))
check("DBのパスは変えない", (paths_of(env, "1"), paths_of(env, "2")) == db_before,
      str((paths_of(env, "1"), paths_of(env, "2"))))
check("内容は壊れていない",
      open(os.path.join(root, "cache", "bob_2_1.jpg"), "rb").read() == JPEG)

# 二度流しても何も起きない
r = run("dedupe_images.py", env)
check("二度目はリンク済みとして飛ばす", "リンク済みスキップ: 1" in r.stdout,
      [l for l in r.stdout.splitlines() if "スキップ" in l])

print("\n== [4] dedupe の後に cleanup してもローカル保存を失わない ==")

# ここが本題。mtime は inode の属性なので、キャッシュ側を永続側（古い）へ
# リンクすると見かけの日付が古くなり、保持期間の判定で即削除対象になる。
# 消しても解放量は0なのに、DBのパスだけが切れる。
root, env = fresh("chain")
open(os.path.join(root, "images", "alice_1_1.jpg"), "wb").write(JPEG)
open(os.path.join(root, "cache", "bob_2_1.jpg"), "wb").write(JPEG)
old = time.time() - 400 * 86400
os.utime(os.path.join(root, "images", "alice_1_1.jpg"), (old, old))
setup_db(env, [
    ("1", "alice", ["https://p/X.jpg"], ["/images/alice_1_1.jpg"]),
    ("2", "bob", ["https://p/X.jpg"], ["/cache/bob_2_1.jpg"]),
])

age_before = (time.time()
              - os.stat(os.path.join(root, "cache", "bob_2_1.jpg")).st_mtime)
check("キャッシュは新しい", age_before < 86400, f"{age_before/86400:.1f}日")

run("dedupe_images.py", env)
age_after = (time.time()
             - os.stat(os.path.join(root, "cache", "bob_2_1.jpg")).st_mtime)
# これは直せない。mtime は inode の属性で、名前ごとに持てない。
check("リンクで見かけの日付が古くなる（直せない性質）",
      age_after > 300 * 86400, f"{age_after/86400:.1f}日")

res = json.loads(subprocess.run(
    [sys.executable, "-c",
     "import sys, json; sys.path.insert(0, %r)\n"
     "import cache_utils as cu; print(json.dumps(cu.cleanup_cache()))" % APP],
    capture_output=True, text=True, env=env, timeout=180).stdout.strip())

check("実体共有のぶんは消さない", res["deleted"] == 0, str(res))
check("共有で残した件数を出す", res.get("kept_shared") == 1, str(res))
check("解放量は0のまま", res["freed"] == 0, str(res))
check("キャッシュのファイルが残る",
      os.path.exists(os.path.join(root, "cache", "bob_2_1.jpg")))
check("bobのローカル保存が生きている",
      paths_of(env, "2") == ["/cache/bob_2_1.jpg"], str(paths_of(env, "2")))
check("aliceも無事", paths_of(env, "1") == ["/images/alice_1_1.jpg"])

# 共有していない古いキャッシュはこれまで通り消える（保持期間は効いている）
open(os.path.join(root, "cache", "lonely.jpg"), "wb").write(JPEG2)
os.utime(os.path.join(root, "cache", "lonely.jpg"), (old, old))
res2 = json.loads(subprocess.run(
    [sys.executable, "-c",
     "import sys, json; sys.path.insert(0, %r)\n"
     "import cache_utils as cu; print(json.dumps(cu.cleanup_cache()))" % APP],
    capture_output=True, text=True, env=env, timeout=180).stdout.strip())
check("共有していない古いものは消える", res2["deleted"] == 1, str(res2))
check("そのぶんは解放量に乗る", res2["freed"] > 0, str(res2))
check("消えたのは共有していないほう",
      not os.path.exists(os.path.join(root, "cache", "lonely.jpg"))
      and os.path.exists(os.path.join(root, "cache", "bob_2_1.jpg")))

print("\n== [5] diagnose: 落ちない ==")

# 壊れているときに頼る道具なので、壊れた状態で落ちてはいけない
root, env = fresh("diag")
open(os.path.join(root, "images", "alice_1_1.jpg"), "wb").write(JPEG)
setup_db(env, [
    ("1", "alice", ["https://p/1.jpg"], ["/images/alice_1_1.jpg"]),
    ("2", "bob", ["https://p/2.jpg"], ["/cache/missing.jpg"]),
    # 手動削除のあとの形。json.dumps(None)（＝"null"）はどの書き込み経路でも
    # 作られないので、フィクスチャに使うと実在しない状態を検査してしまう。
    ("3", "bob", ["https://p/3.jpg"], [None]),
])
r = run("diagnose_images.py", env)
check("落ちない", r.returncode == 0, r.stderr[-300:])
# 画像配信のルートが揃っているかを見る。古いイメージで動いていると欠ける
check("配信ルートを確認する",
      "/media/<source>/<path:filename>" in r.stdout
      and "/cache/<path:filename>" in r.stdout
      and "/images/<path:filename>" in r.stdout,
      [l for l in r.stdout.splitlines() if "path:filename" in l])
check("欠けていれば警告する", "✗" not in r.stdout, r.stdout[-200:])
check("環境変数を出す", "IMAGES_DIR" in r.stdout)
check("実在と欠落を数える",
      "欠落" in r.stdout and "実在" in r.stdout, r.stdout[-200:])
check("欠落を1枚見つける", "欠落: 1" in r.stdout,
      [l for l in r.stdout.splitlines() if "欠落" in l])
check("削除済みの枠を数える", "null" in r.stdout.lower(),
      [l for l in r.stdout.splitlines() if "null" in l.lower()])

# DBが空でも落ちない
root, env = fresh("diag2")
subprocess.run([sys.executable, "-c",
                "import sys; sys.path.insert(0, %r); import db; db.init_db()"
                % APP], env=env, capture_output=True, timeout=120)
r = run("diagnose_images.py", env)
check("DBが空でも落ちない", r.returncode == 0, r.stderr[-300:])

# ディレクトリが無くても落ちない（まだ一度も保存していない環境）
root, env = fresh("diag3")
shutil.rmtree(os.path.join(root, "cache"))
subprocess.run([sys.executable, "-c",
                "import sys; sys.path.insert(0, %r); import db; db.init_db()"
                % APP], env=env, capture_output=True, timeout=120)
r = run("diagnose_images.py", env)
check("ディレクトリが無くても落ちない", r.returncode == 0, r.stderr[-300:])
r = run("dedupe_images.py", env, "--dry-run")
check("dedupe もディレクトリ無しで落ちない", r.returncode == 0, r.stderr[-300:])
r = run("repair_images.py", env, "--dry-run")
check("repair もディレクトリ無しで落ちない", r.returncode == 0, r.stderr[-300:])

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
