"""
30分おきに cron から実行されるスクレイプスクリプト。
twscrape で各監視対象アカウントの最新ツイートを取得し、SQLiteに保存する。

事前準備:
    docker exec -it x-ray-worker python scraper.py add-accounts
    （アカウント追加は accounts.txt を読み込んで一括登録）
"""

import asyncio
import json
import os
import shutil
import sys
import hashlib
import sqlite3
import urllib.request
from datetime import datetime, timedelta, timezone

from twscrape import API, NoAccountError, gather
from twscrape.logger import set_log_level

from db import DB_PATH, get_conn, init_db
import health              # 垢の数え方を画面とそろえる（v79）
import notify              # n8n への通知（v68）

# 通知の中身に入れる版。画面側と同じ既定値にしておく
APP_VERSION = os.environ.get("APP_VERSION", "").strip() or "80-b3"
from cache_utils import (
    CACHE_DIR,
    IMAGES_DIR,
    PERSIST_CATEGORIES,
    file_sha256,
    is_deleted,
    link_or_copy,
    should_persist,
)

set_log_level("WARNING")

ACCOUNTS_FILE = os.environ.get("TWITTER_ACCOUNTS_FILE", "/data/accounts.txt")
TWEETS_PER_USER = int(os.environ.get("TWEETS_PER_USER", "10"))
SAVE_IMAGES = os.environ.get("SAVE_IMAGES", "1") == "1"  # 画像ローカル保存の有効/無効
# twscrapeのXアカウントプールDB。デフォルトだとcwd(/app)に作られ、
# docker compose build のたびに消えてクッキー再登録が必要になるため /data に置く。
TWSCRAPE_DB = os.environ.get("TWSCRAPE_DB", "/data/accounts_pool.db")
# IMAGES_DIR(永続) / CACHE_DIR(表示用) / PERSIST_CATEGORIES は cache_utils で定義


def media_key(url: str) -> str:
    """クエリ(?format=&name=)を除いた正規化URL。リポストでも同一になる。"""
    return url.split("?")[0]


def lookup_media(conn, url: str):
    """既にDL済みの同一画像があればそのファイル名を返す（重複排除）"""
    row = conn.execute(
        "SELECT filename FROM media_index WHERE remote_url=?", (media_key(url),)
    ).fetchone()
    if not row:
        return None
    fn = row["filename"]
    for d in (IMAGES_DIR, CACHE_DIR):
        fp = os.path.join(d, fn)
        if os.path.exists(fp):
            return fp
    return None  # 実体が消えている（キャッシュ削除済み等）→ 再DL


def download_image(url: str, screen_name: str, tweet_id: str, idx: int,
                   persist: bool = False, conn=None) -> str | None:
    """
    画像をローカルに保存し、URLパス（/images/... or /cache/...）を返す。失敗時はNone。

    persist=True  → /data/images （永続）
    persist=False → /data/cache  （表示用キャッシュ）

    重複排除:
      同じ画像URL（リポスト/引用RT等）が既にDL済みなら再DLせず、
      ハードリンクを張って実データを共有する（追加ディスク消費ゼロ）。
    """
    if not SAVE_IMAGES:
        return None
    try:
        # 拡張子を推定
        base = url.split("?")[0]
        ext = "jpg"
        if "." in base.split("/")[-1]:
            ext = base.split(".")[-1][:4]
        if "format=png" in url:
            ext = "png"
        elif "format=jpg" in url or "format=jpeg" in url:
            ext = "jpg"

        filename = f"{screen_name}_{tweet_id}_{idx}.{ext}"
        persist_path = os.path.join(IMAGES_DIR, filename)
        cache_path = os.path.join(CACHE_DIR, filename)

        # 永続にあれば永続優先（キャッシュ側に残骸があれば掃除）
        if os.path.exists(persist_path):
            if os.path.exists(cache_path):
                try:
                    os.remove(cache_path)
                except Exception:
                    pass
            return f"/images/{filename}"

        if persist:
            os.makedirs(IMAGES_DIR, exist_ok=True)
            if os.path.exists(cache_path):
                shutil.move(cache_path, persist_path)  # 昇格
                return f"/images/{filename}"
            target, url_path = persist_path, f"/images/{filename}"
        else:
            os.makedirs(CACHE_DIR, exist_ok=True)
            if os.path.exists(cache_path):
                return f"/cache/{filename}"
            target, url_path = cache_path, f"/cache/{filename}"

        # --- 重複排除: 同一URLの実体が既にあればハードリンクで共有 ---
        own_conn = conn is None
        conn = conn or get_conn()
        try:
            existing = lookup_media(conn, url)
            if existing:
                if link_or_copy(existing, target):
                    print(f"    [=] 重複: {os.path.basename(existing)} → {filename} (リンク)")
                    return url_path

            # X画像は&name=origでオリジナルサイズ取得
            dl_url = url
            if "pbs.twimg.com" in url and "name=" not in url:
                sep = "&" if "?" in url else "?"
                dl_url = f"{url}{sep}name=orig"

            req = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
            with open(target, "wb") as f:
                f.write(data)

            # 次回以降の重複判定用に登録
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO media_index"
                    "(remote_url, filename, persist, sha256, created_at) VALUES (?,?,?,?,?)",
                    (media_key(url), filename, 1 if persist else 0,
                     file_sha256(target), datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
            except Exception as e:
                print(f"[!] media_index登録失敗: {e}")

            return url_path
        finally:
            if own_conn:
                conn.close()
    except Exception as e:
        print(f"[!] 画像DL失敗 {url[:50]}: {e}")
        return None


def merge_local_paths(conn, tweet_id: str, new_paths: list) -> list:
    """
    既存の local_media_json と新しい取得結果をインデックス単位でマージする。

    再スクレイプ時に画像DLが失敗すると new_paths に None が入るため、
    そのまま上書きすると保存済みアーカイブのパスを失ってしまう。
    新しい値が None の箇所だけ既存値を引き継ぐ（4枚中1枚だけ失敗、にも対応）。
    """
    row = conn.execute(
        "SELECT local_media_json FROM tweets WHERE tweet_id=?", (tweet_id,)
    ).fetchone()
    if not row:
        return new_paths
    try:
        old = json.loads(row["local_media_json"] or "[]")
    except Exception:
        return new_paths

    merged = []
    for i, p in enumerate(new_paths):
        if p:
            merged.append(p)
        elif i < len(old) and old[i]:
            merged.append(old[i])  # DL失敗 → 既存パスを維持
        else:
            merged.append(None)
    return merged


def get_account_categories(conn, screen_name: str) -> list:
    """accounts テーブルからカテゴリ一覧を取得"""
    row = conn.execute(
        "SELECT categories FROM accounts WHERE screen_name=?", (screen_name,)
    ).fetchone()
    if not row:
        return []
    try:
        return json.loads(row["categories"] or "[]")
    except Exception:
        return []


async def add_accounts_via_cookies(api: API):
    """
    cookies.txt フォーマット (1行1アカウント、タブ区切り):
    username<TAB>auth_token=xxxx; ct0=yyyy

    ブラウザでXに手動ログイン後、開発者ツール(F12) > Application > Cookies で
    auth_token と ct0 の値をコピーして使う。
    パスワードログインを行わないため、bot判定によるブロックを受けにくい。
    """
    cookies_file = os.environ.get("TWITTER_COOKIES_FILE", "/data/cookies.txt")

    if not os.path.exists(cookies_file):
        print(f"[!] {cookies_file} が見つかりません。サンプルを作成します。")
        with open(cookies_file, "w") as f:
            f.write("# username\tauth_token=xxxx; ct0=yyyy\n")
        return

    with open(cookies_file) as f:
        lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]

    # 凍結の印が付いていた垢は、入れ直したら試し直せるようにする
    flagged = {a["username"] for a in await api.pool.accounts_info()
               if a.get("restricted")}

    success = 0
    for line in lines:
        parts = line.split("\t", 1)
        if len(parts) != 2:
            print(f"[!] フォーマット不正、スキップ: {line[:30]}...")
            continue
        username, cookie_str = parts
        try:
            await api.pool.add_account_cookies(username, cookie_str.strip())
            if username in flagged:
                await release_accounts(api, [username])
            print(f"[+] クッキーでアカウント登録: {username}")
            success += 1
        except Exception as e:
            print(f"[!] 登録失敗 {username}: {e}")

    print(f"[+] {success}/{len(lines)} 件のアカウントをクッキー認証で登録しました")
    print("    パスワードログイン不要のため、即座にアクティブ状態になります")


async def add_accounts_from_file(api: API):
    """
    accounts.txt フォーマット (1行1アカウント、タブ区切り):
    username<TAB>password<TAB>email<TAB>email_password
    """
    if not os.path.exists(ACCOUNTS_FILE):
        print(f"[!] {ACCOUNTS_FILE} が見つかりません。サンプルを作成します。")
        with open(ACCOUNTS_FILE, "w") as f:
            f.write("# username\tpassword\temail\temail_password\n")
        return

    with open(ACCOUNTS_FILE) as f:
        lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]

    accounts_added = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) != 4:
            print(f"[!] フォーマット不正、スキップ: {line}")
            continue
        username, password, email, email_password = parts
        try:
            await api.pool.add_account(username, password, email, email_password)
            print(f"[+] アカウント追加: {username}")
            accounts_added.append(username)
        except Exception as e:
            print(f"[!] アカウント追加失敗 {username}: {e}")

    # 1垢ずつ間隔を空けてログイン（連続ログインによるbot判定を避ける）
    print(f"[*] {len(accounts_added)}垢を間隔を空けてログインします")
    for i, username in enumerate(accounts_added):
        try:
            counter = await api.pool.login_all(usernames=[username])
            if counter.get("success", 0) > 0:
                print(f"[+] ログイン成功: {username}")
            else:
                print(f"[!] ログイン失敗: {username}")
        except Exception as e:
            print(f"[!] ログイン失敗 {username}: {e}")

        if i < len(accounts_added) - 1:
            wait_sec = 25
            print(f"    {wait_sec}秒待機中...")
            await asyncio.sleep(wait_sec)

    print("[+] ログイン処理完了")


def save_tweets(screen_name: str, tweets: list):
    """
    保存して (新規件数, 新規だったものの一覧) を返す。

    一覧は通知（notify）が使う。**更新しただけの行を混ぜないこと。**
    いいね数は巡回のたびに動くので、混ぜると同じ投稿で何度も鳴る。
    """
    conn = get_conn()
    cur = conn.cursor()
    new_count = 0
    fresh = []

    # アカウントのカテゴリで永続/キャッシュを判定
    cats = get_account_categories(conn, screen_name)
    persist = should_persist(cats)

    for t in tweets:
        photo_urls = []
        video_items = []

        if t.media and t.media.photos:
            photo_urls = [p.url for p in t.media.photos]
        if t.media and t.media.videos:
            for v in t.media.videos:
                # mp4のURLも控える（v77）。**バイトは落とさない。**
                # 落とすのは再生ボタンが押されたときだけ（app/videos.py）。
                # ここで控えておかないと、押された時点で
                # 「どこから落とすか」が分からない。
                variants = []
                for x in (v.variants or []):
                    if str(x.contentType).endswith("mp4") and x.url:
                        variants.append({"url": x.url,
                                         "bitrate": int(x.bitrate or 0),
                                         "type": x.contentType})
                variants.sort(key=lambda d: -d["bitrate"])
                video_items.append({
                    "thumb": v.thumbnailUrl,
                    "url": t.url,
                    "duration": int(getattr(v, "duration", 0) or 0),
                    "variants": variants,
                })

        # 画像をローカル保存（オリジナルサイズ）
        # 永続カテゴリなら /data/images、それ以外は /data/cache
        local_paths = []
        for i, purl in enumerate(photo_urls):
            # 手動削除済みの画像は再取得しない（墓標が残っている限り永久に）
            if is_deleted(conn, purl):
                local_paths.append(None)
                continue
            lp = download_image(purl, screen_name, str(t.id), i + 1,
                                persist=persist, conn=conn)
            local_paths.append(lp)  # 失敗時はNoneが入る

        # DL失敗で既存のアーカイブパスを潰さないようマージ
        if photo_urls:
            local_paths = merge_local_paths(conn, str(t.id), local_paths)

        # 自己リプライ元のtweet_idを取得
        reply_to_id = None
        if t.inReplyToTweetId and t.inReplyToUser:
            if str(t.inReplyToUser.username).lower() == screen_name.lower():
                reply_to_id = str(t.inReplyToTweetId)

        # 引用RTの引用元をスナップショット保存（画像はリモートURLのまま＝容量節約）
        quoted_json = None
        if t.quotedTweet:
            q = t.quotedTweet
            try:
                q_photos = [p.url for p in q.media.photos] if (q.media and q.media.photos) else []
            except Exception:
                q_photos = []
            quoted = {
                "tweet_id": str(q.id),
                "screen_name": q.user.username if q.user else "",
                "display_name": q.user.displayname if q.user else "",
                "profile_image_url": q.user.profileImageUrl if q.user else "",
                "content": q.rawContent or "",
                "url": q.url,
                "created_at": q.date.isoformat() if q.date else "",
                "media": q_photos,
                "like_count": q.likeCount or 0,
                "retweet_count": q.retweetCount or 0,
            }
            quoted_json = json.dumps(quoted, ensure_ascii=False)

        # 入れる前に在るかを見る。upsert のあとの rowcount / lastrowid では
        # 挿入と更新を区別できない（SQLiteはどちらも rowcount=1 を返し、
        # lastrowid は前の挿入の値が残る）。主キー照会なので安い。
        existed = cur.execute(
            "SELECT 1 FROM tweets WHERE tweet_id=?", (str(t.id),)
        ).fetchone() is not None

        cur.execute("""
        INSERT INTO tweets
        (tweet_id, screen_name, content, created_at, url,
         like_count, retweet_count, reply_count, media_json, video_json,
         local_media_json, reply_to_tweet_id, quoted_json, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tweet_id) DO UPDATE SET
            like_count=excluded.like_count,
            retweet_count=excluded.retweet_count,
            reply_count=excluded.reply_count,
            local_media_json=excluded.local_media_json,
            quoted_json=COALESCE(excluded.quoted_json, tweets.quoted_json)
        """, (
            str(t.id),
            screen_name,
            t.rawContent,
            t.date.isoformat(),
            t.url,
            t.likeCount or 0,
            t.retweetCount or 0,
            t.replyCount or 0,
            json.dumps(photo_urls, ensure_ascii=False),
            json.dumps(video_items, ensure_ascii=False),
            json.dumps(local_paths, ensure_ascii=False),
            reply_to_id,
            quoted_json,
            datetime.now(timezone.utc).isoformat(),
        ))
        if not existed:
            new_count += 1
            fresh.append({
                "tweet_id": str(t.id),
                "screen_name": screen_name,
                "content": t.rawContent,
                "url": t.url,
                "created_at": t.date.isoformat(),
                "media_count": len(photo_urls) + len(video_items),
            })

        # 全文検索の索引（tweets_fts）への同期は v58 で撤去した。
        # 既定のトークナイザが日本語の部分一致を1件も返さないので
        # 検索では使えず、索引は tweets 本体より大きかった
        # （23万行で本体25MBに対し30MB）。検索は本文のLIKEで足りる
        # （同規模で LIMIT 付き 0.1ms）。

    conn.commit()
    conn.close()
    return new_count, fresh


def log_result(screen_name, status, message="", new_tweets=0):
    conn = get_conn()
    conn.execute("""
        INSERT INTO scrape_log (run_at, screen_name, status, message, new_tweets)
        VALUES (?, ?, ?, ?, ?)
    """, (datetime.now(timezone.utc).isoformat(), screen_name, status, message, new_tweets))
    conn.commit()
    conn.close()


def log_run(kind, status, message=""):
    """
    巡回そのもの／出口IPの状態を残す。アカウント単位ではないもの。

    以前は scrape_log の screen_name に `__run__` / `__egress__` という
    擬似アカウント名で相乗りさせていた。アカウント名の列にアカウントで
    ないものが入るので、一覧や「最後に取れた時刻」から除く条件を
    全クエリに配る必要があり、その条件を書き損じて画面を500にした。
    """
    conn = get_conn()
    try:
        conn.execute("""
            INSERT INTO run_log (run_at, kind, status, message)
            VALUES (?, ?, ?, ?)
        """, (datetime.now(timezone.utc).isoformat(), kind, status, message))
        conn.commit()
    finally:
        conn.close()


SCRAPE_LOG_RETENTION_DAYS = int(os.environ.get("SCRAPE_LOG_RETENTION_DAYS", "7") or 7)


def prune_scrape_log(days: int | None = None) -> int:
    """
    古いスクレイプログを削除する。

    scrape_log は「15分 x アカウント数」で増えるため放置すると肥大化する。
    （85垢なら1日あたり約8000行）
    戻り値: 削除した行数。
    """
    days = SCRAPE_LOG_RETENTION_DAYS if days is None else days
    if days <= 0:
        return 0     # 0以下なら保持期限なし＝削除しない

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM scrape_log WHERE run_at < ?", (cutoff,))
        n = cur.rowcount or 0
        conn.commit()
        if n:
            print(f"[*] スクレイプログを{n}件削除（{days}日より古いもの）")
        return n
    except Exception as e:
        print(f"[!] スクレイプログの削除に失敗: {e}")
        return 0
    finally:
        conn.close()


def get_all_screen_names():
    """
    巡回する相手。**アーカイブ済み（is_target=0）は含めない。**

    v66から、監視をやめても行と投稿は残す。残っている行をそのまま
    巡回すると、やめたはずの相手を取り続けることになる。

    列が無い古いDBでも動かす（マイグレーション前に worker が起きても、
    取得そのものは止めない）。
    """
    conn = get_conn()
    try:
        try:
            rows = conn.execute(
                "SELECT screen_name FROM accounts WHERE COALESCE(is_target, 1) = 1"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute("SELECT screen_name FROM accounts").fetchall()
    finally:
        conn.close()
    return [r["screen_name"] for r in rows]


def open_api() -> API:
    """
    twscrape を開く。**空き待ちに上限を付ける**（v79）。

    既定のままだと、使える垢が無いとき空くまで無限に待つ。0.22.0 は凍結された
    垢を24時間ふさぐので、全垢が凍結されると巡回が丸1日固まり、
    その間の cron も flock で始まらず、エラーも残らない。
    レート制限（15分ほど）は今までどおり待ち、それを超えたら例外にする。
    """
    return API(TWSCRAPE_DB, raise_when_no_account=True,
               wait_timeout=health.POOL_WAIT_MIN * 60)


async def release_accounts(api, usernames):
    """
    凍結の印と、それに伴う24時間のロックを外す。

    twscrape の reactivate は印だけを消し、add_account_cookies は印にも
    ロックにも触らない。ロックが残ると、解除したのに丸1日使われない。
    """
    if not usernames:
        return
    await api.pool.reactivate(usernames)
    for name in usernames:
        for q in health.POOL_QUEUES:
            await api.pool.unlock(name, q)


async def scrape_all():
    api = open_api()

    accounts = await api.pool.accounts_info()
    if not accounts:
        print("[!] twscrapeにXアカウントが登録されていません。")
        print("    先に: docker exec -it x-ray-worker python scraper.py add-accounts")
        return

    # 使える垢が何枚あるかを毎回出す。
    #
    # twscrape 0.21.1 から、クッキーが通らなくなった垢は **inactive に
    # 落とされる**（それまでは15分おきに延々と再試行していた）。
    # 黙って減るので、ここで数えないと「監視対象が全部エラー」としか
    # 見えない。原因はクッキー切れで、直し方は入れ直しだけ。
    usable = [a for a in accounts if a.get("active")]
    dead = [a for a in accounts if not a.get("active")]
    print(f"[*] アカウント: 使える {len(usable)} / 休止中 {len(dead)}"
          f" （計 {len(accounts)}）")
    if dead:
        for a in dead[:5]:
            print(f"    休止: {a.get('username')} — "
                  f"{a.get('error_msg') or '理由の記録なし'}")
        if len(dead) > 5:
            print(f"    ほか{len(dead) - 5}件")
    # 凍結は active のまま印だけ付く（0.22.0）。画面と同じ数え方で見る
    pool = health.pool_accounts(TWSCRAPE_DB) or {}
    if pool.get("blocked"):
        print(f"[!] Xに凍結された垢が {pool['blocked']}件あります"
              f"（実際に使えるのは {pool['live']}件）")
    if usable and pool.get("total") and not pool["live"]:
        msg = (f"使えるXアカウントが0件（凍結 {pool['blocked']}件・"
               f"休止 {pool['dead']}件）。Xで凍結を解除してください")
        print(f"[!] {msg}")
        print("    解除したら: docker exec -it x-ray-worker python scraper.py reactivate")
        print("    放っておいても、24時間たつと1回だけ試し直します")
        try:
            log_run(RUN_KIND, "run_error", msg)
        except Exception as e:
            print(f"[!] 記録に失敗: {type(e).__name__}: {e}")
        return
    if not usable:
        msg = (f"使えるXアカウントが0件（登録{len(accounts)}件は全て休止中）。"
               "クッキーを入れ直してください")
        print(f"[!] {msg}")
        print("    1) data/cookies.txt を新しい auth_token / ct0 で書き換える")
        print("    2) docker exec -it x-ray-worker python scraper.py add-cookies")
        print("       （入れ直すと active に戻る）")
        try:
            log_run(RUN_KIND, "run_error", msg)
        except Exception as e:
            print(f"[!] 記録に失敗: {type(e).__name__}: {e}")
        return

    screen_names = get_all_screen_names()
    ok_count = 0
    print(f"[*] {len(screen_names)}件の監視対象を取得開始")
    if PERSIST_CATEGORIES:
        print(f"[*] 永続カテゴリ: {', '.join(PERSIST_CATEGORIES)} → {IMAGES_DIR}")
    else:
        # 空だと全画像がキャッシュ扱いになり CACHE_RETENTION_DAYS 後に消える。
        # .env の読み込み漏れで静かにデータを失わないよう警告する。
        print("[!] PERSIST_CATEGORIES が空です。全画像がキャッシュ扱いになり、"
              f"{os.environ.get('CACHE_RETENTION_DAYS', '30')}日後に自動削除されます。")
        print("[!] 永続保存したいカテゴリがある場合は .env の PERSIST_CATEGORIES を設定してください。")
    print(f"[*] それ以外はキャッシュ → {CACHE_DIR}")

    for screen_name in screen_names:
        try:
            user = await api.user_by_login(screen_name)
            if not user:
                log_result(screen_name, "error", "user not found")
                print(f"[!] {screen_name}: ユーザーが見つかりません")
                continue

            tweets = await gather(api.user_tweets(user.id, limit=TWEETS_PER_USER))
            new_count, fresh = save_tweets(screen_name, tweets)

            # 条件に当たったら n8n へ知らせる。
            # **ここで失敗しても巡回は止めない。** 通知は付け足しの機能で、
            # n8n が落ちている日にアーカイブまで止まるほうが損。
            if fresh:
                try:
                    n = notify.process(get_conn(), screen_name, fresh,
                                       version=APP_VERSION)
                    if n:
                        print(f"[*] {screen_name}: 通知 {n}件 送信")
                except Exception as e:
                    print(f"[!] {screen_name}: 通知に失敗 "
                          f"{type(e).__name__}: {e}")

            conn = get_conn()
            conn.execute(
                "UPDATE accounts SET user_id=?, profile_image_url=?, last_scraped_at=? WHERE screen_name=?",
                (str(user.id), user.profileImageUrl, datetime.now(timezone.utc).isoformat(), screen_name)
            )
            conn.commit()
            conn.close()

            log_result(screen_name, "ok", new_tweets=new_count)
            ok_count += 1
            print(f"[+] {screen_name}: {len(tweets)}件取得 (新規{new_count}件)")

        except NoAccountError as e:
            # 待っても空かなかった。残りも同じ待ちを繰り返すだけなので
            # ここで切り上げる（1件20分 × 監視対象ぶん待つことになる）。
            detail = f"{type(e).__name__}: {e}"
            log_result(screen_name, "error", detail)
            print(f"[!] {screen_name}: {detail}")
            print("[!] 使える垢が空かないため、この回はここで終わります")
            break

        except Exception as e:
            # twscrape 0.21.0 から、取得失敗やパース失敗は None を返すのではなく
            # 例外（XClIdParseError / UserParseError など）で飛んでくる。
            # 型名が原因の切り分けそのものなので必ず残す。
            # 旧版は Cloudflare に弾かれても "user not found" としか出ず、
            # 障害の原因を誤認する一因になった。
            detail = f"{type(e).__name__}: {e}".strip().rstrip(":").strip()
            log_result(screen_name, "error", detail)
            print(f"[!] {screen_name}: エラー {detail}")

        await asyncio.sleep(2)  # レート制限緩和のためアカウント間で少し待つ

    # 巡回そのものの成否を残す。全滅ならバックオフに乗せる。
    log_run_result(ok_count, len(screen_names))
    prune_scrape_log()
    print(f"[*] 全件取得完了（{ok_count}/{len(screen_names)}件成功）")


EXPECTED_EGRESS_IP = os.environ.get("EXPECTED_EGRESS_IP", "").strip()


# 出口IPの状態は run_log の kind='egress' に入れる。
# 以前は scrape_log の擬似アカウント名 "__egress__" だった。
EGRESS_KIND = "egress"


def _fetch_global_ip(use_proxy: bool, timeout: int = 15):
    """
    出口のグローバルIPを問い合わせる。

    use_proxy=False のときは proxy 環境変数を無視して直接出る。
    戻り値: (ip or None, error文字列 or None)
    """
    if use_proxy:
        opener = urllib.request.build_opener()       # 環境変数のproxyに従う
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    err = None
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with opener.open(req, timeout=timeout) as r:
                ip = r.read().decode("utf-8", "replace").strip()
                if ip:
                    return ip, None
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
    return None, err


def check_egress(verbose: bool = True) -> dict:
    """
    実際の出口グローバルIPを調べ、EXPECTED_EGRESS_IP と照合する。

    proxy環境変数の設定漏れは分離の抜け穴になる（Dockerホストが
    IPv6グローバルを持つため、素通しだとau側から出てしまう）。
    スクレイプ前に毎回これを通す。

    想定と違ったときは「proxyが効いているか」をもう一段切り分ける。
    proxyを外した直接の出口IPと比べ、
      - 違う  → proxyは効いている。proxy側の回線IPが変わっただけなので続行してよい
      - 同じ  → proxyを迂回してDockerホストの回線から出ている。本物の漏れ
      - 取れない → 判定できないので安全側に倒して止める
    住宅向け回線はIPが変わることがあるので、ここで毎回止まると
    気づかないまま何日も取得が死ぬ（実際に12日止まった）。

    戻り値: {ok, ip, expected, proxy, via_proxy, verdict, reason, direct_ip?, error?}
      verdict: "match" | "proxy_ip_changed" | "proxy_bypassed"
               | "undetermined" | "unchecked" | "unreachable"
    """
    proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "")
    result = {"ok": False, "ip": None, "expected": EXPECTED_EGRESS_IP,
              "proxy": proxy, "via_proxy": None, "verdict": None, "reason": ""}

    result["ip"], err = _fetch_global_ip(use_proxy=True)
    if err:
        result["error"] = err

    if not result["ip"]:
        result["verdict"] = "unreachable"
        result["reason"] = f"出口IPを取得できませんでした: {result.get('error', '')}"
        if verbose:
            print(f"[!] {result['reason']}")
        return result

    if not EXPECTED_EGRESS_IP:
        result["ok"] = True
        result["verdict"] = "unchecked"
        result["reason"] = f"出口IP {result['ip']}（EXPECTED_EGRESS_IP 未設定のため照合なし）"
        if verbose:
            print(f"[*] {result['reason']}")
        return result

    if result["ip"] == EXPECTED_EGRESS_IP:
        result["ok"] = True
        result["via_proxy"] = True
        result["verdict"] = "match"
        result["reason"] = f"出口IP {result['ip']}（想定どおり）"
        if verbose:
            print(f"[+] 出口IP: {result['ip']}（想定どおり / proxy={proxy or 'なし'}）")
        return result

    # ここから下は「想定と違った」ケース。proxyが効いているかを切り分ける。
    if not proxy:
        result["via_proxy"] = False
        result["verdict"] = "proxy_bypassed"
        result["reason"] = (f"出口IP {result['ip']} が想定 {EXPECTED_EGRESS_IP} と違い、"
                            "proxy環境変数も未設定です（分離されていません）")
        if verbose:
            print(f"[!] {result['reason']}")
        return result

    direct_ip, direct_err = _fetch_global_ip(use_proxy=False)
    result["direct_ip"] = direct_ip

    if not direct_ip:
        result["verdict"] = "undetermined"
        result["reason"] = (f"出口IP {result['ip']} が想定 {EXPECTED_EGRESS_IP} と違い、"
                            f"proxyが効いているかも判定できません（{direct_err}）")
        if verbose:
            print(f"[!] {result['reason']}")
            print("[!] 判定できないので安全側に倒して中止します。")
        return result

    if direct_ip == result["ip"]:
        result["via_proxy"] = False
        result["verdict"] = "proxy_bypassed"
        result["reason"] = (f"proxyを迂回しています: proxy経由 {result['ip']} と"
                            f"直接 {direct_ip} が同じです（想定 {EXPECTED_EGRESS_IP}）")
        if verbose:
            print(f"[!] {result['reason']}")
            print(f"[!] proxy={proxy} が機能していません。LXCの停止や"
                  "IPv6経由の抜けを確認してください。")
        return result

    # proxy経由と直接で出口が違う＝分離は効いている。回線側のIPが変わっただけ。
    result["ok"] = True
    result["via_proxy"] = True
    result["verdict"] = "proxy_ip_changed"
    result["reason"] = (f"回線側の出口IPが {EXPECTED_EGRESS_IP} から {result['ip']} に"
                        f"変わったようです（直接の出口は {direct_ip}／分離は効いています）")
    if verbose:
        print(f"[!] {result['reason']}")
        print(f"[*] proxy経由であることは確認できたので続行します。"
              f"落ち着いたら .env の EXPECTED_EGRESS_IP を {result['ip']} に更新してください。")
    return result


def log_egress(res: dict):
    """出口の状態を scrape_log に残す。ログファイルだけだと誰も気づかない。"""
    verdict = res.get("verdict")
    if verdict in ("match", "unchecked"):
        return                        # 正常時は書かない（ログが膨らむだけ）
    status = "warn" if res.get("ok") else "error"
    try:
        log_run(EGRESS_KIND, status, res.get("reason", "")[:500])
    except Exception as e:
        print(f"[!] 出口状態のログ記録に失敗: {e}")


# 巡回が全滅したことを記録する擬似アカウント名
RUN_KIND = "run"

try:
    BACKOFF_MAX_MIN = int(os.environ.get("SCRAPE_BACKOFF_MAX_MIN", "240") or 240)
except ValueError:
    BACKOFF_MAX_MIN = 240


def consecutive_failures(conn, kind, statuses):
    """末尾から数えて status が statuses に含まれる行が何件続いているか。"""
    n = 0
    for r in conn.execute(
            "SELECT status FROM run_log WHERE kind = ? "
            "ORDER BY id DESC LIMIT 50", (kind,)):
        if r["status"] in statuses:
            n += 1
        else:
            break
    return n


def backoff_active() -> bool:
    """
    直近の巡回が全滅し続けているなら、今回は見送る（True）。

    連続失敗 n 回で 15 * 2^(n-1) 分あけ、SCRAPE_BACKOFF_MAX_MIN で頭打ち。
    cron は15分おきに起動するので、ここで早く return することで間隔を伸ばす。
    """
    if BACKOFF_MAX_MIN <= 0:
        return False
    conn = get_conn()
    try:
        n = consecutive_failures(conn, RUN_KIND, ("run_error",))
        if n == 0:
            return False
        wait_min = min(15 * (2 ** (n - 1)), BACKOFF_MAX_MIN)
        row = conn.execute(
            "SELECT run_at FROM run_log WHERE kind = ? "
            "ORDER BY id DESC LIMIT 1", (RUN_KIND,)).fetchone()
        if not row:
            return False
        last = datetime.fromisoformat(str(row["run_at"]).replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        waited = (datetime.now(timezone.utc) - last).total_seconds() / 60.0
        if waited < wait_min:
            print(f"[*] 直近{n}回が全滅しているため待機中"
                  f"（{wait_min:.0f}分あけます / 経過{waited:.0f}分）")
            return True
        return False
    except Exception as e:
        # 判定できないなら止めない。取得を止める側に倒すと被害が大きい。
        print(f"[!] バックオフ判定に失敗（続行します）: {type(e).__name__}: {e}")
        return False
    finally:
        conn.close()


def log_run_result(ok_count, total):
    """
    巡回そのものの成否を残す。1件も取れなければ全滅とみなす。

    **アカウント単位のログだけでは「全部ダメ」を表現できない。**
    87件のerror行が並ぶだけで、次回も同じ間隔で叩きに行ってしまう。
    """
    conn = get_conn()
    try:
        if total and ok_count == 0:
            log_run(RUN_KIND, "run_error", f"{total}件すべて失敗")
        else:
            # 1件でも取れたらバックオフを解除する
            if consecutive_failures(conn, RUN_KIND, ("run_error",)):
                log_run(RUN_KIND, "run_ok", f"{ok_count}/{total}件成功")
    except Exception as e:
        print(f"[!] 巡回結果のログ記録に失敗: {type(e).__name__}: {e}")
    finally:
        conn.close()


def clear_egress_log() -> int:
    """出口の警告ログを消す。.env を直したあとバナーを黙らせるため。"""
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM run_log WHERE kind = ?",
                           (EGRESS_KIND,))
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def check_db_writable():
    """
    データベースに書き込めるか事前に確認する。

    所有者や権限がずれていると SQLite は "database is locked" としか言わず、
    原因が読み取れない。実際にそれで多重起動が積み上がる事故を起こしたので、
    起動時にはっきりした文言で落とす。
    """
    problems = []
    for label, path in (("スクレイプ結果", DB_PATH),
                        ("アカウントプール", TWSCRAPE_DB)):
        d = os.path.dirname(path) or "."
        if not os.path.exists(path):
            if not os.access(d, os.W_OK):
                problems.append(f"{label}: {d} に作成できません")
            continue
        if not os.access(path, os.W_OK):
            try:
                st = os.stat(path)
                own = f"（uid={st.st_uid} gid={st.st_gid} mode={oct(st.st_mode)[-3:]}）"
            except OSError:
                own = ""
            problems.append(f"{label}: {path} に書き込めません{own}")

    if problems:
        print("[!] データベースに書き込めません:")
        for p in problems:
            print(f"    - {p}")
        print("[!] ホスト側で所有者を直してください:")
        print("    sudo chown $(id -u):$(id -g) data/*.db*")
        return False
    return True


async def main():
    if not check_db_writable():
        sys.exit(1)
    init_db()
    api = open_api()

    if len(sys.argv) > 1 and sys.argv[1] == "add-accounts":
        await add_accounts_from_file(api)
        return

    if len(sys.argv) > 1 and sys.argv[1] == "add-cookies":
        await add_accounts_via_cookies(api)
        return

    if len(sys.argv) > 1 and sys.argv[1] == "check-egress":
        res = check_egress()
        sys.exit(0 if res["ok"] else 1)

    if len(sys.argv) > 1 and sys.argv[1] == "clear-egress-log":
        n = clear_egress_log()
        print(f"[+] 出口の警告ログを{n}件消しました。")
        return

    if len(sys.argv) > 1 and sys.argv[1] == "relogin":
        # login_all が拾うのは「error_msg が無い未ログイン垢」だけ。
        # 0.21.1 で休止にされた垢には理由が入るので、ここには掛からない。
        # 休めた垢を戻すのは reactivate（下）の仕事。
        await api.pool.login_all()
        print("[+] 再ログイン完了")
        return

    if len(sys.argv) > 1 and sys.argv[1] == "reactivate":
        # 休止中の垢を使える状態に戻す。
        #
        # **クッキーを入れ直さずにこれだけやっても直らない。**
        # 休止の理由はたいていクッキー切れ（0.21.1 から再試行せず休ませる）
        # で、同じクッキーのまま戻せばまた同じ理由で休むだけ。
        # `add-cookies` で入れ直せば自動で active に戻るので、
        # これは「凍結が解けた垢を手で戻す」ための出口。
        # 凍結の印（0.22.0）は active のまま付くので、そちらも拾う。
        info = await api.pool.accounts_info()
        dead = [a["username"] for a in info if not a.get("active") or a.get("restricted")]
        if not dead:
            print("[+] 休止中・凍結のアカウントはありません")
            return
        await release_accounts(api, dead)
        print(f"[+] {len(dead)}件を復帰させました: {', '.join(dead[:10])}"
              + (f" ほか{len(dead) - 10}件" if len(dead) > 10 else ""))
        print("    クッキー切れや凍結が直っていなければ、またすぐ止まります")
        return

    # 全滅が続いているときは間隔を空ける。
    # 2026-08 に X 側の変更で全87アカウントが落ち続けたとき、
    # 15分おきに叩き続けていた。復旧しないうえに、叩くほど心証が悪い。
    if backoff_active():
        return

    # 出口の確認。proxyを迂回している（＝分離が崩れている）ときだけ止める。
    if EXPECTED_EGRESS_IP:
        eg = check_egress()
        log_egress(eg)
        if not eg["ok"]:
            print("[!] 分離が確認できないためスクレイプを中止します。")
            print("[!] 意図的に無効化する場合は EXPECTED_EGRESS_IP を空にしてください。")
            sys.exit(1)

    await scrape_all()


if __name__ == "__main__":
    asyncio.run(main())
