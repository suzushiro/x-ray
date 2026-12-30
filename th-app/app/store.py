"""
Threads / 保存。X・IG のDBとは別ファイル（th-data/threads.db）。

投稿の中身（posts）と「誰のところに出たか」（feed）を分けて持つ。
同じ投稿を2人がリポストしても中身は1つで済み、引用元や返信先も同じ表に入る。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import net
import session

DB_PATH = os.path.join(session.DATA, "threads.db")
MEDIA_DIR = os.path.join(session.DATA, "media")
MAX_BYTES = 200 * 1024 * 1024
MAX_HOPS = 3
CDN = ("cdninstagram.com", "fbcdn.net")

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    code TEXT PRIMARY KEY, pk TEXT, username TEXT NOT NULL, user_pk TEXT,
    full_name TEXT, avatar_url TEXT, text TEXT, posted_at INTEGER, url TEXT,
    like_count INTEGER, reply_count INTEGER, repost_count INTEGER,
    quote_count INTEGER, reply_to TEXT, is_reply INTEGER, quote_code TEXT,
    media_json TEXT, local_media_json TEXT, raw_json TEXT,
    first_seen TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feed (
    target TEXT NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
    thread TEXT, pos INTEGER, parent TEXT, at INTEGER, first_seen TEXT NOT NULL,
    PRIMARY KEY (target, kind, code));
CREATE INDEX IF NOT EXISTS feed_at ON feed(target, at);
CREATE TABLE IF NOT EXISTS scrape_log (
    id INTEGER PRIMARY KEY, run_at TEXT NOT NULL, target TEXT, tab TEXT,
    status TEXT NOT NULL, message TEXT, found INTEGER, new INTEGER);
CREATE TABLE IF NOT EXISTS targets (
    username TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '', missing INTEGER NOT NULL DEFAULT 0,
    last_ok TEXT, last_error TEXT, added_at TEXT NOT NULL,
    categories TEXT NOT NULL DEFAULT '[]', display_name TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '', avatar TEXT NOT NULL DEFAULT '',
    avatar_at TEXT, muted INTEGER NOT NULL DEFAULT 0, muted_at TEXT,
    mute_reason TEXT);
CREATE TABLE IF NOT EXISTS backfill (
    target TEXT NOT NULL, tab TEXT NOT NULL, cursor TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0, pages INTEGER NOT NULL DEFAULT 0,
    saved INTEGER NOT NULL DEFAULT 0, oldest INTEGER, updated_at TEXT,
    PRIMARY KEY (target, tab));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
REST_HOURS = 24
# v80-b4 で足した列。b3 で作った DB にも後から足す
_TARGET_COLS = (("categories", "TEXT NOT NULL DEFAULT '[]'"),
                ("display_name", "TEXT NOT NULL DEFAULT ''"),
                ("full_name", "TEXT NOT NULL DEFAULT ''"),
                ("avatar", "TEXT NOT NULL DEFAULT ''"),
                ("avatar_at", "TEXT"),
                ("muted", "INTEGER NOT NULL DEFAULT 0"),
                ("muted_at", "TEXT"), ("mute_reason", "TEXT"))
_COLS = ("code pk username user_pk full_name avatar_url text posted_at url "
         "like_count reply_count repost_count quote_count reply_to is_reply "
         "quote_code media_json raw_json first_seen updated_at").split()


def now():
    return datetime.now(timezone.utc).isoformat()


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(targets)")}
    for name, decl in _TARGET_COLS:
        if name not in have:
            try:
                conn.execute(f"ALTER TABLE targets ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as e:
                # 別のコンテナが同時に足した
                if "duplicate column" not in str(e):
                    raise
    conn.commit()
    return conn


def save(conn, target, items, posts):
    """保存して、新しく増えた件数を返す（文脈の投稿は数えない）。"""
    t = now()
    new = 0
    with conn:
        for p in posts.values():
            row = {**p, "is_reply": int(p["is_reply"]),
                   "media_json": json.dumps(p["media"], ensure_ascii=False),
                   "raw_json": json.dumps(p["raw"], ensure_ascii=False),
                   "first_seen": t, "updated_at": t}
            conn.execute(
                f"INSERT INTO posts ({','.join(_COLS)})"
                f" VALUES ({','.join('?' * len(_COLS))})"
                " ON CONFLICT(code) DO UPDATE SET "
                + ",".join(f"{c}=excluded.{c}" for c in _COLS
                           if c not in ("code", "first_seen")),
                [row[c] for c in _COLS])
        for i in items:
            cur = conn.execute(
                "INSERT OR IGNORE INTO feed VALUES (?,?,?,?,?,?,?,?)",
                (target.lower(), i["kind"], i["code"], i["thread"], i["pos"],
                 i["parent"], i["at"], t))
            if cur.rowcount and i["kind"] != "context":
                new += 1
    return new


def log(conn, target, tab, status, message="", found=0, new=0):
    with conn:
        conn.execute("INSERT INTO scrape_log (run_at,target,tab,status,message,"
                     "found,new) VALUES (?,?,?,?,?,?,?)",
                     (now(), target, tab, status, message[:500], found, new))


def open_cdn(s, url):
    """
    転送を追いながら開く。**動画は CDN の別の配信元へ 302 で回される**ことがある
    （2026-12-30 に実機で確認）。画像では起きなかった。
    ライブラリ任せにせず、1回ごとに行き先が CDN かを確かめる。
    """
    for _ in range(MAX_HOPS + 1):
        u = urlsplit(url)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or not any(host == d or host.endswith("." + d)
                                          for d in CDN):
            # 次に直せるよう行き先のホスト名だけ出す（URL には署名が入る）
            raise ValueError(f"CDN 以外の行き先: {u.scheme}://{host}")
        r = s.get(url, stream=True, allow_redirects=False)
        if r.status_code not in (301, 302, 303, 307, 308):
            return r
        loc = r.headers.get("location")
        r.close()
        if not loc:
            raise ValueError(f"HTTP {r.status_code}（行き先なし）")
        url = urljoin(url, loc)
    raise ValueError("転送が多すぎる")


def _fetch(s, url, dest, want):
    """
    CDN から1つ落とす。**ログインのクッキーは付けない**（別セッションを使う）。
    行き先も CDN に限る。応答に紛れた変な URL を踏まないため。
    """
    tmp = dest + ".part"
    size = 0
    try:
        r = open_cdn(s, url)
        try:
            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code}")
            if not r.headers.get("content-type", "").startswith(want):
                raise ValueError("中身の種類が違う")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError("大きすぎる")
                    f.write(chunk)
        finally:
            r.close()
        if not size:
            raise ValueError("空")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


AVATAR_DAYS = 7


def save_avatar(conn, username):
    """
    監視対象のアイコンを手元に置く。URL は数日で切れるので直接は使えない。
    変わることは少ないので、取り直すのは週に1度だけ。
    """
    t = conn.execute("SELECT avatar, avatar_at FROM targets WHERE username=?",
                     (username,)).fetchone()
    if not t:
        return
    if t["avatar"] and t["avatar_at"] and os.path.exists(
            os.path.join(MEDIA_DIR, t["avatar"])):
        age = datetime.now(timezone.utc) - datetime.fromisoformat(t["avatar_at"])
        if age.days < AVATAR_DAYS:
            return
    p = conn.execute("SELECT avatar_url FROM posts WHERE username=? COLLATE NOCASE"
                     " AND avatar_url<>'' ORDER BY updated_at DESC LIMIT 1",
                     (username,)).fetchone()
    if not p:
        return
    name = f"avatar_{username}.{_ext(p['avatar_url'], 'jpg')}"
    os.makedirs(MEDIA_DIR, exist_ok=True)
    try:
        with net.new_session() as s:
            _fetch(s, p["avatar_url"], os.path.join(MEDIA_DIR, name), "image/")
    except Exception as e:
        print(f"    [!] アイコンを保存できず（{type(e).__name__}）")
        return
    with conn:
        conn.execute("UPDATE targets SET avatar=?, avatar_at=? WHERE username=?",
                     (name, now(), username))


def prune_log(conn, days=30):
    with conn:
        conn.execute("DELETE FROM scrape_log WHERE run_at < ?",
                     ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),))


def get_meta(conn, key, default=""):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_meta(conn, key, value):
    with conn:
        conn.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key)"
                     " DO UPDATE SET value=excluded.value", (key, str(value)))


def rest(conn, scope):
    """休みに入る。DB に残すので、コンテナを作り直しても忘れない。"""
    set_meta(conn, f"rest_{scope}", int(time.time()) + REST_HOURS * 3600)


def resting(conn, login):
    """休み中なら残り秒。ログインを使うときは両方の休みを見る。"""
    scopes = ("all", "login") if login else ("all",)
    until = max(int(get_meta(conn, f"rest_{s}", "0")) for s in scopes)
    return max(0, until - int(time.time()))


def clear_rest(conn, *scopes):
    with conn:
        for s in scopes:
            conn.execute("DELETE FROM meta WHERE key=?", (f"rest_{s}",))


def _ext(url, default):
    m = re.search(r"\.(jpe?g|png|webp|heic|mp4)$", urlsplit(url).path.lower())
    return m.group(1) if m else default


def save_media(conn, codes, videos=True):
    """画像と動画を落とす。URL は数日で切れるので、取った回に落とす。"""
    os.makedirs(MEDIA_DIR, exist_ok=True)
    ok = ng = 0
    with net.new_session() as s:
        for code in codes:
            row = conn.execute("SELECT media_json, local_media_json FROM posts"
                               " WHERE code=?", (code,)).fetchone()
            media = json.loads(row["media_json"] or "[]")
            old = json.loads(row["local_media_json"] or "[]")
            local = []
            for i, m in enumerate(media):
                have = old[i] if i < len(old) and old[i] else {}
                for key, url, want, default in (
                        ("file", m["url"],
                         "video/" if m["type"] == "video" else "image/",
                         "mp4" if m["type"] == "video" else "jpg"),
                        ("thumb", m.get("thumb"), "image/", "jpg")):
                    if want == "video/" and not videos:
                        continue
                    if not url or (have.get(key) and os.path.exists(
                            os.path.join(MEDIA_DIR, have[key]))):
                        continue
                    name = (f"{code}_{i + 1}{'_thumb' if key == 'thumb' else ''}"
                            f".{_ext(url, default)}")
                    try:
                        _fetch(s, url, os.path.join(MEDIA_DIR, name), want)
                        have[key] = name
                        ok += 1
                    except Exception as e:
                        ng += 1
                        why = str(e) if isinstance(e, ValueError) else type(e).__name__
                        print(f"    [!] {name}: 保存できず（{why}）")
                local.append(have)
            if media:
                with conn:
                    conn.execute("UPDATE posts SET local_media_json=? WHERE code=?",
                                 (json.dumps(local), code))
    return ok, ng
