"""
Threads のアーカイブ（th-data/threads.db）を X-Ray から読むための橋渡し。

作りは ig_bridge と同じ。取得は th-app が持ち、ここは読むだけ。
読み取り専用マウントにしない理由も同じ（WAL は読むだけでも -shm が要る）で、
表示用の接続は `PRAGMA query_only` で守る。書くのは監視対象の設定
（登録・カテゴリ・ミュート）だけで、そのときだけ別の接続を開く。

**DB の列は足さない。** 列の追加は取得側（th-app の store.py）の仕事。
古い DB のままなら「使えない」と理由を出して、X と IG は動かし続ける。
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("TH_DB_PATH", "").strip()
MEDIA_DIR = os.environ.get("TH_MEDIA_DIR", "").strip()
SCHEMA = "th"
ID_PREFIX = "th:"
BUSY_MS = 5000
LAST_ERROR = ""

# 画面が使う列。1つでも無ければ古い DB
_NEEDS = {"categories", "display_name", "full_name", "avatar", "muted"}


def configured():
    """Threads を使っているか。DB ができるまでは画面に何も出さない。"""
    try:
        return bool(DB_PATH) and os.path.getsize(DB_PATH) > 0
    except OSError:
        return False


def is_attached(conn):
    try:
        return any(r[1] == SCHEMA for r in conn.execute("PRAGMA database_list"))
    except sqlite3.Error:
        return False


def attach(conn):
    """読み取り用の接続に繋ぐ。失敗しても投げない（X と IG は出したい）。"""
    global LAST_ERROR
    if not configured():
        LAST_ERROR = ""
        return False
    done = False
    try:
        # 先に IG を繋いでいると query_only が立っている。そのままだと
        # WAL の -shm を作れず開けないことがあるので、繋ぐ間だけ外す
        conn.execute("PRAGMA query_only = 0")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_MS}")
        conn.execute(f"ATTACH DATABASE ? AS {SCHEMA}", (DB_PATH,))
        done = True
        cols = {r[1] for r in conn.execute(f"PRAGMA {SCHEMA}.table_info(targets)")}
        if not _NEEDS <= cols:
            raise RuntimeError("DBが古い版です。th-cron を新しい版で起動し直してください")
        LAST_ERROR = ""
        return True
    except Exception as e:
        LAST_ERROR = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        print(f"[!] Threads のアーカイブを読めません: {LAST_ERROR}")
        if done:
            try:
                conn.execute(f"DETACH DATABASE {SCHEMA}")
            except sqlite3.Error:
                pass
        return False
    finally:
        conn.execute("PRAGMA query_only = 1")


def write_conn():
    """監視対象の設定を書くための接続。使えなければ None。"""
    if not configured():
        return None
    try:
        # mode=rw … 無いファイルを作らない
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=rw", uri=True,
                               timeout=BUSY_MS / 1000)
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(targets)")}
        if _NEEDS <= cols:
            return conn
        conn.close()
    except sqlite3.Error as e:
        print(f"[!] Threads のDBに書き込み接続できません: {type(e).__name__}")
    return None


def split_id(post_id):
    """
    画面用のID → (リポストした人 or "", code)。

    リポストは中身が他人の投稿なので、code だけだと元の投稿や、別の人の
    リポストとぶつかる。`th:リポストした人~code` の形で分ける。
    """
    body = str(post_id)[len(ID_PREFIX):]
    who, sep, code = body.rpartition("~")
    return (who, code) if sep else ("", body)


def local(name):
    """保存したファイルの (URL, 実際のパス)。無ければ ("", "")。"""
    if not name or not MEDIA_DIR or os.path.basename(name) != name:
        return "", ""
    path = os.path.join(MEDIA_DIR, name)
    return (f"/media/th/{name}", path) if os.path.exists(path) else ("", "")


def _list(s):
    try:
        v = json.loads(s or "[]")
        return v if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def media_of(row):
    """
    投稿の行 → (画像のURL, 手元の画像URL, 手元の画像パス, 動画)。

    X と同じく**画像と動画を分ける**。動画は、保存してあればその場で
    再生できるように手元のURLを渡す。
    """
    files = _list(row["local_media_json"])
    imgs, urls, paths, vids = [], [], [], []
    for i, m in enumerate(_list(row["media_json"])):
        have = files[i] if i < len(files) and isinstance(files[i], dict) else {}
        url, path = local(have.get("file"))
        if m.get("type") == "video":
            vids.append({"url": row["url"], "thumb": local(have.get("thumb"))[0]
                         or m.get("thumb") or "", "local": url})
        elif url or m.get("url"):
            imgs.append(m.get("url") or "")
            urls.append(url or None)
            paths.append(path or None)
    return imgs, urls, paths, vids


def iso(ts):
    return (datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "")


def card(row, relation):
    """引用元・返信先のカード。文言と行き先が X と違うので出自も持たせる。"""
    imgs, urls, _, vids = media_of(row)
    shown = [u or r for u, r in zip(urls, imgs)] + [v["thumb"] for v in vids if v["thumb"]]
    return {"source": "th", "relation": relation, "url": row["url"],
            "screen_name": row["username"],
            "display_name": row["full_name"] or row["username"],
            "profile_image_url": "", "content": row["text"] or "",
            "created_at": iso(row["posted_at"]), "media": shown[:4],
            "like_count": row["like_count"] or 0,
            "retweet_count": row["repost_count"] or 0}


def posts(conn, codes):
    """{code: 投稿の行}"""
    codes = [c for c in dict.fromkeys(codes) if c]
    if not codes:
        return {}
    return {r["code"]: r for r in conn.execute(
        f"SELECT * FROM {SCHEMA}.posts WHERE code IN ({','.join('?' * len(codes))})",
        codes)}


def fill(conn, rows):
    """
    一覧の行に、画像・動画・引用元・返信先を入れる。1ページ分を2回で引く。
    """
    mine = [r for r in rows if r.get("source") == "th"]
    if not mine:
        return rows
    body = posts(conn, [split_id(r["tweet_id"])[1] for r in mine])
    parent = {r["tweet_id"]: str(r.get("reply_to_tweet_id") or "")[len(ID_PREFIX):]
              for r in mine}
    near = posts(conn, [*parent.values(), *(p["quote_code"] for p in body.values())])
    for r in mine:
        p = body.get(split_id(r["tweet_id"])[1])
        if p is None:
            continue
        imgs, urls, _, vids = media_of(p)
        r["media_json"] = json.dumps(imgs)
        r["local_media_json"] = json.dumps(urls)
        r["video_json"] = json.dumps(vids)
        q, up = near.get(p["quote_code"]), near.get(parent[r["tweet_id"]])
        # 両方あるときは返信先を出す。話の流れが分からないほうが困る
        c = card(up, "reply") if up else card(q, "quote") if q else None
        r["quoted_json"] = json.dumps(c, ensure_ascii=False) if c else None
    return rows


def _meta(conn, key):
    r = conn.execute(f"SELECT value FROM {SCHEMA}.meta WHERE key=?", (key,)).fetchone()
    return float(r[0]) if r else 0.0


def health(conn, interval_sec=10800.0, stale_intervals=3.0):
    """
    巡回の健康状態。{"stale": {...}|None, "rest": {...}|None}

    巡回を一度も動かしていないとき（手動で試しただけ）は何も言わない。
    """
    out = {"stale": None, "rest": None}
    try:
        now = datetime.now(timezone.utc)
        started = _meta(conn, "last_run")
        on = conn.execute(f"SELECT COUNT(*) FROM {SCHEMA}.targets"
                          " WHERE enabled=1 AND muted=0").fetchone()[0]
        if not started or not on:
            return out
        until = _meta(conn, "rest_all") - now.timestamp()
        if until > 0:
            out["rest"] = {"hours": round(until / 3600, 1)}
        last = conn.execute(f"SELECT MAX(last_ok) FROM {SCHEMA}.targets").fetchone()[0]
        t = (datetime.fromisoformat(last) if last
             else datetime.fromtimestamp(started, timezone.utc))
        limit = max(1.0, interval_sec / 3600 * stale_intervals)
        hours = (now - t) / timedelta(hours=1)
        if hours > limit:
            out["stale"] = {"hours": int(hours), "limit_h": round(limit, 1)}
    except Exception as e:
        print(f"[!] Threads の状態を読めません: {type(e).__name__}: {e}")
        return None
    return out


def summary(conn):
    """状態・ストレージ画面に出す数。読めなければ None。"""
    try:
        n = conn.execute(f"SELECT (SELECT COUNT(*) FROM {SCHEMA}.posts) AS posts,"
                         f" (SELECT COUNT(*) FROM {SCHEMA}.targets"
                         "   WHERE enabled=1) AS accounts").fetchone()
        jobs = conn.execute(f"SELECT * FROM {SCHEMA}.backfill WHERE pages>0"
                            " ORDER BY updated_at DESC").fetchall()
        logs = conn.execute(f"SELECT run_at, target, tab, status, message, found, new"
                            f" FROM {SCHEMA}.scrape_log ORDER BY id DESC LIMIT 20").fetchall()
        rest = _meta(conn, "rest_login") - datetime.now(timezone.utc).timestamp()
        return {"posts": n["posts"], "accounts": n["accounts"],
                "jobs": [{**dict(j), "oldest": iso(j["oldest"])[:10]} for j in jobs],
                "logs": [dict(x) for x in logs],
                "login_rest_h": round(rest / 3600, 1) if rest > 0 else 0}
    except sqlite3.Error as e:
        print(f"[!] Threads の集計に失敗: {type(e).__name__}: {e}")
        return None
