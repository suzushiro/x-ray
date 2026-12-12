"""
動画の取得と置き場（v77）。

Xの動画は、これまでサムネイルのURLとポストへのリンクしか持っていなかった。
つまり**元のポストが消えたら、動画どころかサムネイルも出なくなる**。
「消えても残す」が目的のツールなのに、動画つきの投稿だけそこから漏れていた。

とはいえ、画像と同じ調子で全部落とすと桁が違う（1本あたり数MB〜数十MB）。
そこで **押されたものだけ落とす**。再生ボタンを押した時点で取りに行き、
置いておく。見られなかった動画にディスクを使わない。

設計で気をつけたこと:

  - **取りに行くのは web。** 画像は worker が巡回のついでに落とすが、
    動画は「押した瞬間」に要る。worker に頼むと次の巡回まで最大15分待つ
    ことになり、再生ボタンとして成立しない。
    そのかわり web も取得用プロキシを通す（compose 参照）。
  - **同じ動画を二度落とさない。** 連打や複数タブに備えて、
    取得中は名前ごとに鍵をかけ、書けたら os.replace で置き換える。
    途中のファイルが再生されることは無い。
  - **置き場には上限を置く。** 上限を超えたら、最後に見てから
    いちばん時間が経ったものから消す。消えても押せばまた落ちてくる。
  - **画像のキャッシュ掃除とは別。** cleanup_cache は CACHE_DIR 直下の
    ファイルしか見ないので、videos/ の中には触らない（意図的）。
"""
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

CACHE_DIR = os.environ.get("CACHE_DIR", "/data/cache")
VIDEO_DIR = os.environ.get("VIDEO_DIR") or os.path.join(CACHE_DIR, "videos")

# 1本あたりの上限。これを超えるものは落とさない（Xの動画は通常これ以下）
MAX_MB = float(os.environ.get("VIDEO_MAX_MB", "200"))
# 置き場全体の上限
CAP_GB = float(os.environ.get("VIDEO_CACHE_MAX_GB", "5"))
TIMEOUT_SEC = float(os.environ.get("VIDEO_TIMEOUT_SEC", "60"))
USER_AGENT = "x-ray/1 (+video)"

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}

# tweet_id は数字、IG側は接頭辞付きの英数字。パスに使うので厳しく見る
_SAFE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")


def _lock_for(name):
    with _locks_guard:
        lk = _locks.get(name)
        if lk is None:
            lk = _locks[name] = threading.Lock()
        return lk


def ensure_dir():
    os.makedirs(VIDEO_DIR, exist_ok=True)


def local_name(tweet_id, index):
    """置き場でのファイル名。ポストと本数で一意に決まる。"""
    return f"{tweet_id}-{int(index)}.mp4"


def local_path(tweet_id, index):
    return os.path.join(VIDEO_DIR, local_name(tweet_id, index))


def is_safe_id(tweet_id):
    return bool(_SAFE.match(str(tweet_id or "")))


def have(tweet_id, index):
    """落とし済みか。"""
    try:
        return os.path.getsize(local_path(tweet_id, index)) > 0
    except OSError:
        return False


def best_variant(variants):
    """
    いちばん画質の良い mp4 を選ぶ。

    X は同じ動画を複数のビットレートで持っている。m3u8（HLS）も混ざるが、
    **ブラウザにそのまま渡せないので mp4 だけ**を見る。
    """
    mp4 = [v for v in (variants or [])
           if str(v.get("type") or v.get("content_type") or "").endswith("mp4")
           and v.get("url")]
    if not mp4:
        return None
    return max(mp4, key=lambda v: int(v.get("bitrate") or 0))


def variants_of(video):
    """保存済みの動画dictから variants を取り出す（古い行には無い）。"""
    return (video or {}).get("variants") or []


def fetch(tweet_id, index, variants):
    """
    落として置き場に入れる。戻り値は (ok, 詳細)。

    **取得中のファイルを見せない。** 一時ファイルに書き切ってから
    os.replace で名前を付ける。途中で落ちても壊れた mp4 は残らない。
    """
    if not is_safe_id(tweet_id):
        return False, "ポストIDが不正です"
    v = best_variant(variants)
    if not v:
        return False, "mp4のURLがありません（古い取得分かもしれません）"

    path = local_path(tweet_id, index)
    lock = _lock_for(local_name(tweet_id, index))
    with lock:
        if have(tweet_id, index):
            return True, "取得済み"      # 待っている間に誰かが落とした
        ensure_dir()
        tmp = path + f".part{os.getpid()}"
        req = urllib.request.Request(v["url"],
                                     headers={"User-Agent": USER_AGENT})
        try:
            # ここは**環境変数のプロキシに従う**（画像の取得と同じ出口から出す）。
            # 通知の post_json とは逆で、あちらは身内の n8n 宛てなので通さない。
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
                limit = int(MAX_MB * 1024 * 1024)
                size = int(r.headers.get("Content-Length") or 0)
                if size > limit:
                    return False, f"大きすぎます（{size / 1048576:.0f}MB）"
                got = 0
                with open(tmp, "wb") as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        got += len(chunk)
                        if got > limit:
                            raise ValueError(
                                f"大きすぎます（{got / 1048576:.0f}MB超）")
                        f.write(chunk)
            if got == 0:
                raise ValueError("中身が空です")
            os.replace(tmp, path)
            enforce_cap(keep=local_name(tweet_id, index))
            return True, f"{got / 1048576:.1f}MB"
        except urllib.error.HTTPError as e:
            return False, f"HTTP {e.code}"
        except urllib.error.URLError as e:
            return False, f"{type(e.reason).__name__ if e.reason else 'URLError'}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def touch(tweet_id, index):
    """見られた印。上限を超えたときに**最後に見た順**で消すために使う。"""
    try:
        os.utime(local_path(tweet_id, index), None)
    except OSError:
        pass


def entries():
    """置き場にあるもの。[(ファイル名, バイト数, 最終利用), ...]"""
    out = []
    if not os.path.isdir(VIDEO_DIR):
        return out
    for fn in os.listdir(VIDEO_DIR):
        if not fn.endswith(".mp4"):
            continue
        try:
            st = os.stat(os.path.join(VIDEO_DIR, fn))
        except OSError:
            continue
        out.append((fn, st.st_size, st.st_mtime))
    return out


def total_bytes():
    return sum(e[1] for e in entries())


def enforce_cap(keep=None):
    """
    上限を超えたぶん、最後に見てから時間が経ったものから消す。
    いま落としたものは消さない（落とした直後に消えると再生できない）。
    戻り値は消した本数。
    """
    cap = int(CAP_GB * 1024 * 1024 * 1024)
    items = sorted(entries(), key=lambda e: e[2])      # 古い順
    total = sum(i[1] for i in items)
    removed = 0
    for fn, size, _ in items:
        if total <= cap:
            break
        if keep and fn == keep:
            continue
        try:
            os.remove(os.path.join(VIDEO_DIR, fn))
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


def parse_name(fn):
    """ファイル名から (tweet_id, index)。読めなければ None。"""
    m = re.match(r"^(.+)-(\d+)\.mp4$", fn)
    if not m or not is_safe_id(m.group(1)):
        return None
    return m.group(1), int(m.group(2))


def delete(tweet_id, index):
    """1本消す。消しても、また押せば落ちてくる。"""
    if not is_safe_id(tweet_id):
        return False, 0
    path = local_path(tweet_id, index)
    try:
        size = os.path.getsize(path)
        os.remove(path)
        return True, size
    except OSError:
        return False, 0


def downloaded_map():
    """{(tweet_id, index): バイト数} 。画面で「落とし済みか」を見るのに使う。"""
    out = {}
    for fn, size, _ in entries():
        key = parse_name(fn)
        if key:
            out[key] = size
    return out


def listing(conn, limit=500):
    """
    落とし済みの動画を、投稿の情報と一緒に返す。ギャラリーの動画タブ用。
    置き場にあるものが正（DBに無い＝投稿が消えたものも出す）。
    """
    items = []
    for fn, size, mtime in sorted(entries(), key=lambda e: -e[2])[:limit]:
        key = parse_name(fn)
        if not key:
            continue
        tid, idx = key
        row = None
        try:
            row = conn.execute(
                "SELECT t.tweet_id, t.screen_name, t.content, t.created_at,"
                " t.url, t.video_json, a.display_name"
                " FROM tweets t LEFT JOIN accounts a"
                " ON a.screen_name = t.screen_name"
                " WHERE t.tweet_id = ?", (tid,)).fetchone()
        except sqlite3.Error:
            row = None
        d = dict(row) if row else {}
        vids = []
        try:
            vids = json.loads(d.get("video_json") or "[]")
        except ValueError:
            vids = []
        v = vids[idx] if idx < len(vids) else {}
        items.append({
            "tweet_id": tid,
            "index": idx,
            "bytes": size,
            "saved_at": mtime,
            "thumb": v.get("thumb") or "",
            "post_url": v.get("url") or d.get("url") or "",
            "screen_name": d.get("screen_name") or "",
            "display_name": d.get("display_name") or d.get("screen_name") or "",
            "content": (d.get("content") or "")[:120],
            "created_at": d.get("created_at") or "",
            "orphan": row is None,     # 投稿が消えた／別DBのもの
        })
    return items
