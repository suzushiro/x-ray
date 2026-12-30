"""
「黙って止まっている」の見張り。

取得が落ちても画面は普通に出てしまうので、最後に取れた時刻と
出口IPの状態を見て異常を知らせる。web.py から切り出してあるのは、
ルーティングと判定の都合を1つのファイルに混ぜないため。
"""

import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

# 出口（回線分離）の記録を run_log に入れるときの種別。
# 書くのは scraper.py、読むのは web.py とここ。
EGRESS_KIND = "egress"

# 取得が「黙って止まる」のを原因に関係なく見張るしきい値（時間）。
# 出口IPの判定で12日止まったとき、入れたのは「出口の異常をログに残す」で、
# 原因を1つ塞いだだけだった。想定していない死に方は必ず残るので、
# **最後に取れた時刻だけ**を見る見張りを別に置く。
# 15分巡回なので3時間＝12回ぶん空いたら異常とみなす。Xの一時的な不調で
# 鳴らない程度には鈍く、半日放置はしない程度には敏感な値として選んだ。
try:
    STALE_HOURS = float(os.environ.get("SCRAPE_STALE_HOURS", "3") or 3)
except ValueError:
    print("[!] SCRAPE_STALE_HOURS が数値ではありません（既定の3を使います）")
    STALE_HOURS = 3.0


def check_stale(conn):
    """
    最後に取得できてからの経過を見る。異常なら dict、正常なら None。

    成功ログが1件も無いときに黙って None を返してはいけない。
    scrape_log は7日で刈られるので、**7日以上止まると成功ログごと消えて
    「何も無い＝正常」に見えてしまう**。一番警告が要る状況で黙る。
    そこで成功ログが無いときは保存済みツイートの取得時刻で代用する。
    """
    if STALE_HOURS <= 0:
        return None

    row = conn.execute(
        "SELECT MAX(run_at) AS t FROM scrape_log WHERE status = 'ok'"
    ).fetchone()
    last, basis = (row["t"] if row else None), "log"

    if not last:
        row = conn.execute("SELECT MAX(fetched_at) AS t FROM tweets").fetchone()
        last, basis = (row["t"] if row else None), "tweets"

    if not last:
        return None             # 1件も取ったことがない＝入れたばかり

    try:
        t = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None

    hours = (datetime.now(timezone.utc) - t).total_seconds() / 3600.0
    if hours <= STALE_HOURS:
        return None
    return {
        "hours": int(hours),
        "days": round(hours / 24, 1),
        "since": t.astimezone(JST).strftime("%Y-%m-%d %H:%M"),
        "limit_h": round(STALE_HOURS, 1),
        # ログから分かったのか、ツイートの取得時刻で代用したのか。
        # 代用のときは「ログが刈られるほど長く止まっている」の合図でもある。
        "basis": basis,
    }


# ---------------------------------------------------------------------------
# ナビのバッジに出す「重さ」
# ---------------------------------------------------------------------------
#
# 狭い画面ではヘッダーの稼働バーを出さない（スマホだと本文より先に
# 3行ぶん占める）。そのかわり**異常のときだけ** Status のアイコンへ
# 赤い丸を出す。平常時は何も出さない。
#
# 「出さない」を選ぶ以上、**異常を1つでも取りこぼすと黙って止まる**に
# 逆戻りする。なので判定はヘッダーの帯と同じ材料から作り、片方だけ
# 直して食い違う、が起きないようにしてある（検査で突き合わせている）。

def alert(conn, ig_health=None, pool=None, th_health=None):
    """
    いま出すべき警告の重さを返す。 "error" / "warn" / None。

    ヘッダーの帯に出る条件と**同じもの**を見る:
      error … 取得が止まっている／IGが止まっている・ログイン失敗／
              回線分離で取得停止／使えるXアカウントが0件／
              Threadsの巡回が止まっている
      warn  … 連続でエラーを出しているアカウントがある／
              出口IPが変わった／IGの出口が怪しい／凍結された垢がある／
              Threadsが制限を受けて休んでいる
    """
    level = None

    def raise_to(v):
        nonlocal level
        if v == "error" or (v == "warn" and level is None):
            level = v

    if check_stale(conn):
        raise_to("error")

    if pool and pool["total"]:
        if not pool["live"]:
            raise_to("error")
        elif pool["blocked"]:
            raise_to("warn")

    if th_health:
        if th_health.get("stale"):
            raise_to("error")
        elif th_health.get("rest"):
            raise_to("warn")

    if ig_health:
        if ig_health.get("stale") or ig_health.get("login"):
            raise_to("error")
        eg = ig_health.get("egress")
        if eg:
            raise_to("warn" if eg.get("status") == "egress_warn" else "error")

    try:
        row = conn.execute(
            "SELECT status FROM run_log WHERE kind = ?"
            " AND run_at > datetime('now', '-12 hours')"
            " ORDER BY run_at DESC LIMIT 1", (EGRESS_KIND,)).fetchone()
        if row:
            raise_to("error" if row["status"] == "error" else "warn")

        # 連続でこけているアカウント。帯の error_accounts と同じ条件
        row = conn.execute(
            "SELECT screen_name FROM scrape_log WHERE status = 'error'"
            " AND run_at > datetime('now', '-3 hours')"
            " GROUP BY screen_name HAVING COUNT(*) >= 2 LIMIT 1").fetchone()
        if row:
            raise_to("warn")
    except sqlite3.Error:
        # 数えられないのは異常の証拠にならない。黙って平常扱いにする
        pass

    return level


# ---------------------------------------------------------------------------
# 右カラムに出す稼働状態
# ---------------------------------------------------------------------------
#
# **数え直しは高い。** 実寸（23万件）で測ると、画像つきの件数と
# 今日ぶんの件数がそれぞれ 20ms ほどかかる。トップはいちばん開く画面なので、
# 毎回たし算し直すと体感に出る。
#
# この欄は「だいたい今どうなっているか」が分かればよく、1秒ごとの正確さは
# 要らない（取得そのものが15分おき）。なので60秒だけ結果を使い回す。
_PANEL_TTL_SEC = 60.0
_panel_cache = {"at": 0.0, "data": None, "key": None}
_panel_lock = threading.Lock()


# X-Ray が使う twscrape の行列。どちらか片方でも塞がると1周できない
POOL_QUEUES = ("UserByScreenName", "UserTweets")

# 取得側が空きを待つ上限（分）。レート制限や使用中のロックは15分ほどで
# 解けるので、それより少し長くとる。
POOL_WAIT_MIN = 20


def pool_accounts(pool_path):
    """
    twscrape のアカウント表から、使える枚数を数える。
    画面（panel / alert）と巡回（scraper.py）が**同じ数え方**をする。

    0.22.0 から、X に凍結された垢は休止にならず `restricted` の印が付き、
    断られた行列だけ24時間ふさがれる。active は 1 のままなので、
    active だけ数えると**凍結垢が「使える」に化ける**。
      blocked … 印があり、X-Ray の使う行列が当分ふさがっている垢
    印だけでは数えない。検索だけ断られて、プロフィールと投稿は
    読める垢もあるため。待てば解ける長さのロックも数えない。

    0.21.1 から、クッキーが通らない垢は再試行されず休止になる。
    黙って減るので画面に出す。表が無い・読めないときは None
    （「0枚」と出すと、止まっていないのに止まって見える）。
    """
    if not pool_path or not os.path.exists(pool_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{pool_path}?mode=ro", uri=True, timeout=1.0)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)")}
            if not cols:
                return None
            # worker が 0.22.0 で一度も開いていない DB には列が無い
            blocked = "0"
            if {"restricted", "locks"} <= cols:
                shut = " OR ".join(
                    f"json_extract(locks, '$.{q}')"
                    f" > datetime('now', '+{POOL_WAIT_MIN} minutes')"
                    for q in POOL_QUEUES)
                blocked = f"COALESCE(restricted AND ({shut}), 0)"
            rows = conn.execute(
                f"SELECT COALESCE(active, 0) AS a, {blocked} AS b, COUNT(*) AS n"
                " FROM accounts GROUP BY a, b").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return {
        "live": sum(n for a, b, n in rows if a and not b),
        "total": sum(n for _, _, n in rows),
        "dead": sum(n for a, _, n in rows if not a),
        "blocked": sum(n for a, b, n in rows if a and b),
    }


def panel(conn, db_path=None, pool_path=None, recent=None):
    """
    右カラムに出す数字をまとめて返す。

    **1つでも欠けたら全部出ない、にはしない。** 画面の飾りなので、
    数えられなかった項目だけ None にして残りを出す。ここで例外を
    投げると、取得は無事なのにトップが500になる。
    """
    now = time.time()
    # **鍵に引数を入れる。** 入れないと、別のDBやプールを指して呼んでも
    # 前の呼び出しの数字が返る（検査で実際に取り違えた）。
    key = (id(conn), db_path, pool_path)
    with _panel_lock:
        if (_panel_cache["key"] == key and _panel_cache["data"] is not None
                and now - _panel_cache["at"] < _PANEL_TTL_SEC):
            # 直近1時間だけは毎回の値。ここは使い回さない
            return dict(_panel_cache["data"], recent=dict(recent) if recent else None)

    def one(sql, args=()):
        try:
            row = conn.execute(sql, args).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    # 「今日」は日本時間の今日。UTCで切ると朝9時まで前日ぶんになる。
    #
    # **両辺を datetime() で揃える。** 保存は "2026-11-30T15:10:00+00:00"、
    # datetime() が返すのは "2026-11-30 15:00:00"。文字列のまま比べると
    # 10文字目で 'T'(0x54) > ' '(0x20) になり、同じ日の行が全部
    # 「今日」に入ってしまう（v64で実際に踏んだ）。
    jst_today = "datetime('now', '+9 hours', 'start of day', '-9 hours')"
    fetched = "datetime(fetched_at)"

    data = {
        "posts": one("SELECT COUNT(*) FROM tweets"),
        "posts_today": one(f"SELECT COUNT(*) FROM tweets WHERE {fetched} >= {jst_today}"),
        "with_media": one("SELECT COUNT(*) FROM tweets"
                          " WHERE media_json IS NOT NULL AND media_json != '[]'"),
        "media_today": one(
            "SELECT COUNT(*) FROM tweets WHERE media_json IS NOT NULL"
            f" AND media_json != '[]' AND {fetched} >= {jst_today}"),
        "bookmarks": one("SELECT COUNT(*) FROM bookmarks"),
        "accounts": one("SELECT COUNT(*) FROM accounts"),
        "pool": pool_accounts(pool_path),
        "disk": None,
    }

    # 空き容量は一瞬で分かる（中身の内訳は重いのでストレージ画面に任せる）
    try:
        du = shutil.disk_usage(os.path.dirname(db_path or ".") or "/")
        data["disk"] = {
            "total": du.total, "free": du.free, "used": du.used,
            "pct": round(du.used / du.total * 100) if du.total else 0,
        }
    except OSError:
        pass

    with _panel_lock:
        _panel_cache.update({"at": now, "data": data, "key": key})
    return dict(data, recent=dict(recent) if recent else None)


def panel_expire():
    """検査用。次の呼び出しで数え直させる。"""
    with _panel_lock:
        _panel_cache.update({"at": 0.0, "data": None, "key": None})
