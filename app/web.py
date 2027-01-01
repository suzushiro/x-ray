import json
import os
import time
import threading
import re
import base64
import secrets
import shutil
import sqlite3
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, redirect, url_for, jsonify, send_from_directory

JST = timezone(timedelta(hours=9))


from flask import abort, g, send_file
from werkzeug.exceptions import NotFound
from db import get_conn
import seed_accounts
import cache_utils
import media_utils
import tumblr_client
import ig_bridge
import th_bridge
import sources        # 出自（X / IG）の登録と共通列の約束
import presenters     # DBの行を画面用に整える
import health         # 「黙って止まっている」の見張り
import notify         # n8n への通知ルール（v68）
import videos         # 動画の取得と置き場（v77）
import ig_migrate     # IG-Ray から引き継ぐ一度だけの移行
from ig_migrate import import_ig_presets
from presenters import format_tweet, map_tags, utc_key

# 出自ごとの違いは sources.py の中だけで閉じる。ここに X 用/IG 用の
# 分岐を増やさないこと（増やしたくなったら sources.Source に口を足す）。

# これ以上の枚数を選んだら自動的に下書きにする。
# センシティブ寄りの投稿をまとめて公開すると凍結リスクが上がるため、
# 枚数が多いときは一旦下書きに置いて人の目を通す運用に寄せる。
# 0 以下にすると自動化しない。
try:
    TUMBLR_DRAFT_THRESHOLD = int(os.environ.get("TUMBLR_DRAFT_THRESHOLD", "3") or 3)
except ValueError:
    print("[!] TUMBLR_DRAFT_THRESHOLD が数値ではありません（既定の3を使います）")
    TUMBLR_DRAFT_THRESHOLD = 3

# 画面に出すバージョン。zipの採番と揃える（リリースのたびにここを上げる）。
# APP_VERSION 環境変数で上書きできるので、手元で検証中の版に印を付けたいときは
# compose の environment に書けばよい。
APP_VERSION = os.environ.get("APP_VERSION", "").strip() or "80-b5"

# 外部公開はしない。
# Tumblr投稿をAPI方式に固定した時点（v35）で、一時公開URLを使う
# シェアツール方式は不要になった。それでも /share 系のルートと
# cloudflared のトンネルが残っていて、**もう存在しない機能のためだけに
# 外部公開面が開いている**状態だった。v54 で撤去。
from cache_utils import CACHE_DIR, IMAGES_DIR, PERSIST_CATEGORIES

app = Flask(__name__)


@app.context_processor
def _inject_flags():
    # 全テンプレートから参照できる値
    return {
        "tumblr_enabled": tumblr_client.is_configured(),
        "tumblr_draft_threshold": TUMBLR_DRAFT_THRESHOLD,
        "app_version": APP_VERSION,
        "ig_configured": ig_bridge.configured(),
        "ig_error": ig_bridge.IG_LAST_ERROR or ig_bridge.IG_DB_REASON,
        "source_choices": source_choices,
        # 関数のまま渡す。ナビを描く画面だけが呼ぶ
        "nav_alert": nav_alert,
    }


def db():
    """
    リクエスト単位でSQLiteコネクションを再利用し、teardownで必ず閉じる。
    途中で例外が出てもリークしない（WALロック残り対策）。
    """
    if "conn" not in g:
        g.conn = get_conn()
    return g.conn


def db_ro():
    """
    IGアーカイブを繋いだ**読み取り専用**コネクション。

    `db()` と分けてあるのは、外部DBの ATTACH が `PRAGMA query_only` を
    立てるため。書き込みのあるルートで使うと X-Ray 側の更新まで弾かれる。
    タイムラインやギャラリーのような読むだけの画面で使う。

    繋ぐ相手は sources の登録ぶん全部。以前はここで
    `ig_bridge.attach()` を名指ししていて、出自を足しても接続時に
    繋がらず一覧に出なかった。
    読めなかった出自は `sources.active()` が黙って外す。
    """
    if "conn_ro" not in g:
        conn = get_conn()
        attached = sources.attach_all(conn)
        g.ig_on = "ig" in attached
        g.conn_ro = conn
    return g.conn_ro


def _unused(src):
    return src.hide_until_used and not src.configured()


def source_choices():
    """
    出自の切り替えに並べるもの。使っていない出自は出さない。
    problem は「使うつもりなのに読めない」理由。黙って消すと、
    設定ミスなのか投稿が無いだけなのか画面から分からない。
    """
    conn = db_ro()
    return [{"name": s.name, "label": s.display_label,
             "problem": "" if s.available(conn) else (s.problem() or "原因不明")}
            for s in sources.all_sources() if s.configured()]


def th_health(conn):
    if not th_bridge.is_attached(conn):
        return None
    return th_bridge.health(conn, TH_INTERVAL_SEC)


def ig_on():
    """このリクエストでIGアーカイブが読めているか"""
    return bool(g.get("ig_on"))




@app.teardown_appcontext
def close_db(exc):
    for key in ("conn", "conn_ro"):
        conn = g.pop(key, None)
        if conn is not None:
            conn.close()


def page_arg(name="page"):
    """?page=abc のような不正値で500にならないようにする"""
    try:
        return max(1, int(request.args.get(name, 1)))
    except (TypeError, ValueError):
        return 1


@app.template_filter("b64encode")
def b64encode_filter(s):
    """文字列/JSON文字列をbase64エンコードするJinjaフィルター"""
    if not isinstance(s, str):
        s = json.dumps(s)
    return base64.b64encode(s.encode()).decode()

COOKIES_FILE = os.environ.get("TWITTER_COOKIES_FILE", "/data/cookies.txt")
DB_PATH = os.environ.get("DB_PATH", "/data/data.db")
# IMAGES_DIR(永続) / CACHE_DIR(表示用) は cache_utils で定義
PER_PAGE = 100  # ページネーション件数
SEARCH_LIMIT = 200   # 検索結果の上限（出自ごとに引いてから混ぜる）

# 巡回そのものや出口IPの状態は run_log（kind 列で区別）に入る。
# scrape_log には実アカウントだけが入るので、一覧から擬似名を除く
# 条件をクエリごとに配る必要が無い。
#
# 以前は scrape_log の screen_name に `__run__` / `__egress__` を
# 相乗りさせていて、除外条件（NOT_PSEUDO_SQL）を全クエリに書いていた。
# その ESCAPE 指定を書き損じてトップページを500にしたことがある。
EGRESS_KIND = "egress"
RUN_KIND = "run"


def get_categories():
    """最新のカテゴリ一覧を返す（accounts.jsonから動的取得）"""
    accounts, categories = seed_accounts._load_from_json()
    return categories


# 出自（all / x / ig）ごとに件数をキャッシュする
_counts_cache = {}
COUNTS_TTL = 60  # 秒


def get_category_counts(conn, categories_list, source="all"):
    """
    カテゴリ別の件数。読める出自ぶんを足し合わせる。

    集計そのものは各出自が持つ（sources.py）。以前はX用とIG用の
    ほぼ同形のGROUP BYがこの関数の中に2本並んでいて、出自が増えると
    3本目を足す形だった。

    表示には出ているのに件数に入っていないと「photographer 0件」なのに
    写真が並ぶ、という食い違いになるので、出自の取りこぼしは直接バグになる。

    キャッシュは出自ごとに分ける。混ぜると X だけ選んだときに
    混合の件数が出てしまう。
    """
    now = time.time()
    cached = _counts_cache.get(source)
    if cached and now - cached["at"] < COUNTS_TTL:
        return cached["counts"], cached["total"]

    counts, total = sources.category_counts_all(conn, categories_list, source)
    _counts_cache[source] = {"at": now, "counts": counts, "total": total}
    return counts, total


def get_bookmarked_ids(conn):
    """ブックマーク済みtweet_idのsetを返す"""
    try:
        rows = conn.execute("SELECT tweet_id FROM bookmarks").fetchall()
        return {r["tweet_id"] for r in rows}
    except Exception:
        return set()




def source_arg():
    v = (request.args.get("source") or "all").strip().lower()
    return v if v in SOURCES else "all"


def timeline_rows(conn, category, limit, offset, show_r18=False,
                  require_media=False, source="all"):
    """
    登録されている出自を時系列に混ぜた1ページぶんの行を返す。

    source に出自名を渡せばそれだけに絞れる。読めない出自は黙って外れる。

    以前は「IGだけ」「混合」「Xだけ」の3分岐をここに書いていた。
    出自が増えるたびに分岐が増える形だったのを、sources の登録を
    並べるだけにした。混合が失敗したときに X 単独へ落とす保険は
    そのまま残す（ig-ray 側の事情でこちらを落とさないため）。
    """
    active = sources.active(conn, source)
    if not active:
        return []

    sql, params = sources.union_timeline_sql(
        conn, active, category, show_r18, require_media)
    try:
        return [dict(r) for r in conn.execute(
            sql, (*params, limit, offset)).fetchall()]
    except Exception as e:
        print(f"[!] タイムラインに失敗（{','.join(s.name for s in active)}）: "
              f"{type(e).__name__}: {e}")

    # 複数を混ぜて失敗したときだけ、最初の出自だけで出し直す。
    # 全部まとめて落とすと、片方の都合で画面が真っ白になる。
    if len(active) > 1:
        head = active[:1]
        sql, params = sources.union_timeline_sql(
            conn, head, category, show_r18, require_media)
        try:
            return [dict(r) for r in conn.execute(
                sql, (*params, limit, offset)).fetchall()]
        except Exception as e:
            print(f"[!] {head[0].name} 単独でも失敗: {type(e).__name__}: {e}")
    return []





@app.route("/media/<source>/<path:filename>")
def serve_media(source, filename):
    """
    出自ごとのローカル画像を配信する。

    配信先は `Source.media_dirs()` が持つので、出自を足しても
    ここにルートを足す必要が無い。以前は IG 専用の `/ig-cache/` が
    別ルートで存在していた。

    パスの安全判定は send_from_directory に任せる（`..` での遡上を
    弾くのはこれの仕事）。自分で os.path.exists を先に見て判断すると、
    ディレクトリの外にあるファイルを「ある」と判定してしまう。
    """
    src = sources.by_name(source)
    if src is None:
        abort(404)
    for d in src.media_dirs():
        if not d:
            continue
        try:
            return send_from_directory(d, filename)
        except NotFound:
            continue
    abort(404)


@app.route("/ig-cache/<path:filename>")
def serve_ig_cache(filename):
    """
    旧URL。すでに配ったページが参照しているので残す。

    301 ではなく**そのまま配信する**。リダイレクトにすると
    `/ig-cache/../../x/data.db` のような遡上がそのまま 301 で通り、
    安全判定を飛び越えてしまう（実際にそれで検査が落ちた）。
    """
    return serve_media("ig", filename)




@app.route("/images/<path:filename>")
def serve_image(filename):
    """永続画像を配信。無ければキャッシュ側にフォールバック。"""
    if os.path.exists(os.path.join(IMAGES_DIR, filename)):
        return send_from_directory(IMAGES_DIR, filename)
    return send_from_directory(CACHE_DIR, filename)


@app.route("/cache/<path:filename>")
def serve_cache(filename):
    """
    表示用キャッシュ画像を配信。
    昇格済み（永続に移動済み）の場合は永続を優先して返す。
    """
    if os.path.exists(os.path.join(IMAGES_DIR, filename)):
        return send_from_directory(IMAGES_DIR, filename)
    return send_from_directory(CACHE_DIR, filename)


# 列の約束と並び替えキーは sources.py が持つ（唯一の正）。
# 以前はここに共通名の一覧とX射影が、ig_bridge にIG射影が、
# さらに /search とIGユーザーページにもIG射影の複製があった。
TL_COLUMNS = sources.TL_COLUMNS
TL_ORDER = sources.TL_ORDER


# タイムラインに出す出自。IGの取得は止まっているので混ぜるだけだと
# 新しいXの投稿に押し流されて何百ページも奥に行ってしまう。切り替えを用意する。
SOURCES = sources.names()


def _ig_env(name, default):
    """
    IG向けの設定を読む。短い `IG_*` を優先し、旧 `IG_RAY_*` も読む。

    IG-Ray を畳んだので名前を `IG_*` に寄せたいが、既存の `.env` は
    `IG_RAY_*` で書かれている。**両方読む**ことで、書き換えを強制しない。
    （IG-Ray 自身が insta-ray から改名したときも同じやり方をしている。）
    """
    for key in (f"IG_{name}", f"IG_RAY_{name}"):
        v = os.environ.get(key)
        if v is not None and v != "":
            return v
    return default


# IG側の見張り。巡回間隔（秒）の何倍で異常とみなすか。
try:
    IG_INTERVAL_SEC = float(_ig_env("INTERVAL", "21600") or 21600)
    IG_STALE_INTERVALS = float(_ig_env("STALE_INTERVALS", "3") or 3)
except ValueError:
    print("[!] IG_INTERVAL / IG_STALE_INTERVALS が数値ではありません"
          "（既定値を使います）")
    IG_INTERVAL_SEC, IG_STALE_INTERVALS = 21600.0, 3.0

try:
    TH_INTERVAL_SEC = float(os.environ.get("TH_INTERVAL", "") or 10800)
except ValueError:
    TH_INTERVAL_SEC = 10800.0




# ---------------------------------------------------------------------------
# ナビのバッジ（狭い画面での稼働状態）
# ---------------------------------------------------------------------------
#
# 狭い画面ではヘッダーの稼働バーを隠すので、異常のときだけ Status の
# アイコンに赤い丸を出す。**どの画面にも出す**必要があるため、
# テンプレートから呼べるようにして _nav.html の中だけで評価する
# （値ではなく関数を渡す。ナビを出さない部分描画では数えさせない）。
#
# 判定は毎回数え直さない。巡回は15分おきなので1分の遅れは問題にならず、
# 無限スクロールで1画面に何度も描画されるほうが効く。
_NAV_TTL_SEC = 60.0
_nav_cache = {"at": 0.0, "level": None}
_nav_lock = threading.Lock()


def nav_alert():
    """Status アイコンに出す警告の重さ。"error" / "warn" / None。"""
    now = time.time()
    with _nav_lock:
        if now - _nav_cache["at"] < _NAV_TTL_SEC:
            return _nav_cache["level"]
    level = None
    try:
        conn = db_ro()
        ig = (ig_bridge.health(conn, IG_INTERVAL_SEC, IG_STALE_INTERVALS)
              if ig_on() else None)
        level = health.alert(
            conn, ig_health=ig, th_health=th_health(conn),
            pool=health.pool_accounts(os.environ.get("TWSCRAPE_DB")))
    except Exception:
        # 見張りの失敗で画面を落とさない。出さないほうに倒す
        level = None
    with _nav_lock:
        _nav_cache.update({"at": now, "level": level})
    return level


def nav_alert_expire():
    """検査用。次の呼び出しで見直させる。"""
    with _nav_lock:
        _nav_cache.update({"at": 0.0, "level": None})


@app.route("/")
def index():
    category = request.args.get("category", "all")
    source = source_arg()
    page = page_arg()
    offset = (page - 1) * PER_PAGE

    conn = db_ro()
    bookmarked_ids = get_bookmarked_ids(conn)
    deleted_media = cache_utils.deleted_urls(conn)

    rows = timeline_rows(conn, category, PER_PAGE + 1, offset, source=source)

    # PER_PAGE+1件取得して、次ページがあるか判定
    has_next = len(rows) > PER_PAGE
    rows = rows[:PER_PAGE]

    rows = sources.attach_media_all(conn, rows)
    tweets = [format_tweet(r, bookmarked_ids, deleted_media) for r in rows]

    # 各カテゴリの件数（タブのバッジ用）
    categories_list = get_categories()
    counts, total_count = get_category_counts(conn, categories_list, source)

    last_run = conn.execute("""
        SELECT run_at FROM scrape_log ORDER BY run_at DESC LIMIT 1
    """).fetchone()

    # 最終更新時刻をJSTに変換
    last_run_jst = None
    if last_run:
        try:
            dt_utc = datetime.fromisoformat(last_run["run_at"].replace("Z", "+00:00"))
            last_run_jst = dt_utc.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
        except Exception:
            last_run_jst = last_run["run_at"][:16].replace("T", " ") + " UTC"

    stale = health.check_stale(conn)
    # IG取得側の健康状態。取り込んだ以上、こちらが出さないと誰も気づけない。
    ig_health = (ig_bridge.health(conn, IG_INTERVAL_SEC, IG_STALE_INTERVALS)
                 if ig_on() else None)

    # ヘルス情報: 直近1時間のスクレイプログを集計
    # 直近1時間の取得結果。モジュールの health（止まっているかの見張り）とは別物。
    # 同じ名前にしていてローカル変数がモジュールを隠し、
    # UnboundLocalError で画面が落ちた。
    recent = conn.execute("""
        SELECT
            COUNT(*) as total,
            COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) as ok_count,
            COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) as error_count
        FROM scrape_log
        WHERE run_at > datetime('now', '-1 hour')
    """).fetchone()

    # エラーが続いてるアカウントを抽出（直近3回全部errorのもの）。
    # scrape_log には実アカウントだけが入るので除外条件は要らない。
    error_accounts = conn.execute("""
        SELECT screen_name, COUNT(*) as err_count
        FROM scrape_log
        WHERE status = 'error'
          AND run_at > datetime('now', '-3 hours')
        GROUP BY screen_name
        HAVING err_count >= 2
        ORDER BY err_count DESC
        LIMIT 5
    """).fetchall()

    # 出口（回線分離）の異常。ログファイルにしか出ないと気づけないので画面に出す。
    egress_alert = conn.execute("""
        SELECT status, message, run_at FROM run_log
        WHERE kind = ?
          AND run_at > datetime('now', '-12 hours')
        ORDER BY run_at DESC LIMIT 1
    """, (EGRESS_KIND,)).fetchone()


    tweets = [format_tweet(dict(r), bookmarked_ids, deleted_media) for r in rows]

    # 自己リプライをグルーピング
    tweet_map = {t["tweet_id"]: t for t in tweets}
    reply_ids = set()
    for t in tweets:
        rid = t.get("reply_to_tweet_id")
        if rid and rid in tweet_map:
            parent = tweet_map[rid]
            # 親がさらに誰かの下に付くなら、ここでは付けない。カードは1段しか
            # 描かないので、3連投の3つ目が**どこにも出なくなる**（v80まで消えていた）
            grand = tweet_map.get(parent.get("reply_to_tweet_id"))
            if grand and grand["screen_name"] == parent["screen_name"]:
                continue
            if parent["screen_name"] == t["screen_name"]:
                if parent["self_reply"] is None:
                    parent["self_reply"] = t
                    reply_ids.add(t["tweet_id"])
    tweet_items = [t for t in tweets if t["tweet_id"] not in reply_ids]

    next_url = url_for("index", category=category, page=page + 1,
                       source=source) if has_next else None
    if request.args.get("partial") == "1":
        return render_template("_feed.html", tweets=tweet_items, next_url=next_url)

    return render_template(
        "index.html",
        tweets=tweet_items,
        next_url=next_url,
        categories=categories_list,
        current_category=category,
        current_source=source,
        ig_available=ig_on(),
        counts=counts,
        total_count=total_count,
        last_run_jst=last_run_jst,
        health=dict(recent) if recent else None,
        error_accounts=[dict(a) for a in error_accounts],
        egress_alert=dict(egress_alert) if egress_alert else None,
        stale=stale,
        ig_health=ig_health,
        th_health=th_health(conn),
        # 右カラムの稼働状態。60秒だけ使い回す（health.panel の中で）
        panel=health.panel(conn, db_path=DB_PATH,
                           pool_path=os.environ.get("TWSCRAPE_DB"),
                           recent=recent),
        page=page,
        has_next=has_next,
    )


@app.route("/manage")
def manage():
    """
    監視対象の管理。出自ごとに一覧と追加フォームを出す。

    追加できる出自は `supports_account_add` を名乗ったものだけ。
    外から読んでいるだけのアーカイブに勝手に書くと向こうを壊すので、
    能力で判定する（ミュートと同じ考え方）。
    """
    ro = db_ro()
    groups = []
    cats = set()
    for src in sources.all_sources():
        if not src.supports_account_add or _unused(src):
            continue
        ok = src.available(ro)
        accounts = src.list_accounts(ro) if ok else []
        cats.update(src.available_categories(ro) if ok else [])
        groups.append({
            "name": src.name,
            "label": src.display_label,
            "available": ok,
            "accounts": accounts,
            # 巡回をやめたが投稿は残っている相手。戻せるように並べる
            "archived": src.archived_accounts(ro) if ok else [],
            "supports_archive": src.supports_archive,
            "remove_effect": src.remove_effect,
            "supports_backfill": src.supports_backfill,
            "wants_display_name": src.name == "x",
        })

    notify_rules = _rule_rows()

    # クッキー登録済みアカウント数
    cookie_count = 0
    if os.path.exists(COOKIES_FILE):
        with open(COOKIES_FILE) as f:
            cookie_count = len([
                l for l in f
                if l.strip() and not l.startswith("#") and "\t" in l
            ])

    return render_template(
        "manage.html",
        groups=groups,
        all_categories=sorted(cats),
        cookie_count=cookie_count,
        notify_rules=notify_rules,
    )


def _account_source():
    """フォームの source からソースを引く。既定は X。"""
    name = (request.form.get("source") or "x").strip().lower()
    src = sources.by_name(name)
    if src is None or not src.supports_account_add:
        return None, jsonify({"ok": False,
                              "error": "この出自は管理できません"}), 400
    return src, None, None


@app.route("/api/account/add", methods=["POST"])
def api_account_add():
    """
    監視対象を追加する。

    カテゴリは**任意**。入れなくても追加でき、後から編集できる
    （先に登録だけ済ませて分類は後回しにしたいことがある）。
    """
    src, err, code = _account_source()
    if err:
        return err, code
    ok, msg = src.add_account(
        request.form.get("screen_name") or "",
        request.form.get("display_name") or "",
        request.form.getlist("categories"),
    )
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True})


@app.route("/api/account/update", methods=["POST"])
def api_account_update():
    """
    登録済みアカウントの表示名とカテゴリを編集する。

    カテゴリは「送られてきた分で置き換える」。空で送れば全部外れる
    （チェックを全部外した状態を保存できないと、付け間違いが直せない）。
    """
    src, err, code = _account_source()
    if err:
        return err, code
    cats = (request.form.getlist("categories")
            if "categories" in request.form or
            request.form.get("set_categories") == "1" else None)
    ok, msg = src.update_account(
        request.form.get("screen_name") or "",
        request.form.get("display_name"),
        cats,
    )
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True})


@app.route("/api/account/delete", methods=["POST"])
def api_account_delete():
    """
    監視をやめる。保存済みの投稿がどうなるかは出自によって違う
    （`remove_effect`）。画面側が文面を変える。
    """
    src, err, code = _account_source()
    if err:
        return err, code
    ok, msg = src.remove_account(request.form.get("screen_name") or "")
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "effect": src.remove_effect})


@app.route("/api/account/restore", methods=["POST"])
def api_account_restore():
    """巡回を再開する。カテゴリは覚えたままなので付け直しは要らない。"""
    src, err, code = _account_source()
    if err:
        return err, code
    ok, msg = src.restore_account(request.form.get("screen_name") or "")
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True})


@app.route("/api/account/purge", methods=["POST"])
def api_account_purge():
    """
    保存済みの投稿ごと完全に消す。**戻せない。**

    「巡回をやめる」とは別の操作にしてある。同じボタンの確認ダイアログ
    一枚で分けると、押し間違いが取り返しのつかない消去になる。
    """
    src, err, code = _account_source()
    if err:
        return err, code
    ok, msg = src.purge_account(request.form.get("screen_name") or "")
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True})


# ---------------------------------------------------------------------
# n8n への通知ルール（v68）
# ---------------------------------------------------------------------
#
# Webhook URL は**秘密情報**として扱う。画面には出さない（マスクする）。
# スクリーンショットを貼った拍子に漏れるのが一番ありがちな事故なので、
# 一覧でも編集欄でも伏せ、置き換えるときだけ新しいURLを打ってもらう。


def _mask_url(url):
    """https://n8n.example.com/webhook/****1a2b の形にする。"""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        tail = (u.path or "")[-4:]
        return f"{u.scheme}://{u.netloc}/****{tail}"
    except Exception:
        return "****"


def _rule_rows():
    conn = db_ro()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM notify_rules ORDER BY id")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    for r in rows:
        r["keywords_list"] = notify.split_keywords(r.get("keywords"))
        r["webhook_masked"] = _mask_url(r.pop("webhook_url", ""))
        r["last_fired"] = (r.get("last_fired_at") or "")[:16].replace("T", " ")
    return rows


@app.route("/api/notify/save", methods=["POST"])
def api_notify_save():
    """
    ルールの追加・更新。id が空なら追加。

    URL が空の更新は「変えない」の意味にする。伏せて表示している以上、
    編集のたびに打ち直させると結局どこかに平文で残すことになる。
    """
    f = request.form
    sn = (f.get("screen_name") or "").strip().lstrip("@")
    url = (f.get("webhook_url") or "").strip()
    rid = (f.get("id") or "").strip()
    if not sn:
        return jsonify({"ok": False, "error": "アカウント名を入れてください"}), 400
    if url and not url.lower().startswith(("http://", "https://")):
        return jsonify({"ok": False,
                        "error": "Webhook URLは http:// か https:// で始めてください"}), 400
    if not rid and not url:
        return jsonify({"ok": False, "error": "Webhook URLを入れてください"}), 400

    vals = {
        "screen_name": sn,
        "keywords": (f.get("keywords") or "").strip(),
        "message": (f.get("message") or "").strip(),
        "skip_rt": 1 if f.get("skip_rt") else 0,
        # ワードの当たり方。既定は OR（どれか1つ）
        "match_all": 1 if f.get("match_all") else 0,
        "enabled": 1 if f.get("enabled") else 0,
    }
    conn = get_conn()
    try:
        if rid:
            sets = ", ".join(f"{k}=?" for k in vals)
            args = list(vals.values())
            if url:
                sets += ", webhook_url=?"
                args.append(url)
            args.append(rid)
            cur = conn.execute(f"UPDATE notify_rules SET {sets} WHERE id=?", args)
            if not cur.rowcount:
                return jsonify({"ok": False, "error": "そのルールはありません"}), 400
        else:
            # 作成時刻を入れる。**これより前の投稿では鳴らさない**ための印。
            #
            # 列と値は**名前で並べる**。`(*vals.values(), url, ...)` のように
            # 位置で渡すと、辞書の並びと列の並びがずれて別の列に入る
            # （実際、webhook_url に skip_rt の 0 が入って通知が死んでいた）。
            cols = list(vals) + ["webhook_url", "created_at"]
            args = [vals[k] for k in vals] + [
                url, datetime.now(timezone.utc).isoformat()]
            conn.execute(
                f"INSERT INTO notify_rules ({', '.join(cols)})"
                f" VALUES ({', '.join('?' * len(cols))})", args)
        conn.commit()
    except sqlite3.Error as e:
        return jsonify({"ok": False,
                        "error": f"保存できませんでした: {type(e).__name__}: {e}"}), 400
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/notify/delete", methods=["POST"])
def api_notify_delete():
    conn = get_conn()
    try:
        conn.execute("DELETE FROM notify_rules WHERE id=?",
                     (request.form.get("id"),))
        conn.execute("DELETE FROM notify_log WHERE rule_id=?",
                     (request.form.get("id"),))
        conn.commit()
    except sqlite3.Error as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/notify/test", methods=["POST"])
def api_notify_test():
    """
    試しに1通送る。**n8n側の設定を直すのに要る。**
    通知は条件が揃った時しか飛ばないので、これが無いと
    「設定が正しいか」を確かめるのに本物の投稿を待つことになる。
    """
    conn = db_ro()
    try:
        row = conn.execute("SELECT * FROM notify_rules WHERE id=?",
                           (request.form.get("id"),)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if not row:
        return jsonify({"ok": False, "error": "そのルールはありません"}), 400
    rule = dict(row)
    rule["keywords"] = notify.split_keywords(rule.get("keywords"))
    post = {
        "tweet_id": "0", "screen_name": rule["screen_name"],
        "display_name": rule["screen_name"],
        "content": "これはX-Rayからのテスト送信です。"
                   "この文面の位置に投稿本文が入ります。",
        "url": f"https://x.com/{rule['screen_name']}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "media_count": 0, "test": True,
    }
    ok, detail = notify.post_json(
        rule["webhook_url"],
        notify.payload_for(rule, post, rule["keywords"][:1], APP_VERSION))
    if not ok:
        return jsonify({"ok": False, "error": f"送れませんでした（{detail}）"}), 400
    return jsonify({"ok": True, "detail": detail})


@app.route("/api/backfill/add", methods=["POST"])
def api_backfill_add():
    """
    さかのぼり取得の対象に加える。**取得はここでは始まらない。**

    常駐ワーカーを上げたときに進む。追加と同じ操作にしないのは、
    「登録しただけで過去が来る」と誤解されると、来ないことが
    不具合に見えるため。
    """
    src, err, code = _account_source()
    if err:
        return err, code
    if not src.supports_backfill:
        return jsonify({"ok": False,
                        "error": "この出自にさかのぼりはありません"}), 400
    ok, msg = src.add_backfill(request.form.get("screen_name") or "")
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True})


@app.route("/api/cookies/update", methods=["POST"])
def api_cookies_update():
    """クッキーテキストを受け取ってcookies.txtに保存"""
    cookies_text = request.form.get("cookies_text", "")
    if not cookies_text.strip():
        return jsonify({"ok": False, "error": "クッキー情報が空です"}), 400

    # バリデーション: 各行がタブ区切りでauth_token/ct0を含むか軽くチェック
    lines = [l.strip() for l in cookies_text.splitlines() if l.strip() and not l.startswith("#")]
    valid_lines = []
    for line in lines:
        if "\t" in line and "auth_token" in line and "ct0" in line:
            valid_lines.append(line)

    if not valid_lines:
        return jsonify({"ok": False, "error": "有効なクッキー行がありません（形式: username[TAB]auth_token=...; ct0=...）"}), 400

    # merge=1 なら既存行を保持したままユーザー名単位で上書きする。
    # 一部の垢しか取得できなかった時に、生きている残りの垢を巻き込んで消さないため。
    merge = (request.form.get("merge") or "").strip().lower() in ("1", "true", "on", "yes")

    entries = {}   # username -> 行
    order = []     # 既存の並びを保つ
    if merge and os.path.exists(COOKIES_FILE):
        try:
            with open(COOKIES_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "\t" not in line:
                        continue
                    username = line.split("\t", 1)[0].strip()
                    if username and username not in entries:
                        order.append(username)
                    entries[username] = line
        except OSError:
            pass

    kept_before = len(entries)
    updated = 0
    for line in valid_lines:
        username = line.split("\t", 1)[0].strip()
        if not username:
            continue
        if username not in entries:
            order.append(username)
        entries[username] = line
        updated += 1

    tmp = COOKIES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# username\tauth_token=xxxx; ct0=yyyy\n")
        for username in order:
            f.write(entries[username] + "\n")
    os.replace(tmp, COOKIES_FILE)
    try:
        os.chmod(COOKIES_FILE, 0o600)
    except OSError:
        pass

    return jsonify({
        "ok": True,
        "count": len(entries),      # ファイル内の総数
        "updated": updated,         # 今回書き換えた数
        "kept": max(0, len(entries) - updated),
        "merged": merge,
        "previous": kept_before,
    })


@app.route("/api/bookmark/toggle", methods=["POST"])
def api_bookmark_toggle():
    """
    ブックマークのトグル。投稿の内容をコピー保存して永続化する。

    出自ごとの違い（どのテーブルから引くか、画像の実体をどう確保するか）は
    `Source.bookmark_payload()` が持つ。bookmarks への INSERT はここ1箇所。
    以前は IG 用に `_bookmark_ig()` という別経路があり、INSERT文も
    二重にあった。
    """
    tweet_id = (request.form.get("tweet_id") or "").strip()
    if not tweet_id:
        return jsonify({"ok": False, "error": "tweet_idが必要です"}), 400

    conn = db()
    existing = conn.execute(
        "SELECT tweet_id FROM bookmarks WHERE tweet_id=?", (tweet_id,)
    ).fetchone()

    if existing:
        conn.execute("DELETE FROM bookmarks WHERE tweet_id=?", (tweet_id,))
        conn.commit()
        return jsonify({"ok": True, "bookmarked": False})

    src = sources.for_id(tweet_id)
    if src is None:
        return jsonify({"ok": False, "error": "出自が分かりません"}), 400

    try:
        payload, promoted = src.bookmark_payload(db_ro(), conn, tweet_id)
    except Exception as e:
        print(f"[!] {src.name} のブックマークに失敗: {type(e).__name__}: {e}")
        return jsonify({"ok": False, "error": "ブックマークできませんでした"}), 500

    if not payload:
        return jsonify({"ok": False, "error": "ポストが見つかりません"}), 404

    cols = ("tweet_id", "screen_name", "display_name", "content", "created_at",
            "url", "media_json", "local_media_json", "video_json",
            "categories", "profile_image_url", "quoted_json")
    missing = [c for c in cols if c not in payload]
    if missing:
        # 出自を足した人が列を埋め忘れると、黙って NULL が入って
        # ブックマーク一覧の表示が欠ける。気づける形で落とす。
        print(f"[!] {src.name} の bookmark_payload に列が足りません: {missing}")
        return jsonify({"ok": False, "error": "保存する内容が揃いません"}), 500

    conn.execute(f"""
        INSERT INTO bookmarks ({", ".join(cols)}, bookmarked_at)
        VALUES ({", ".join("?" * len(cols))}, ?)
    """, (*[payload[c] for c in cols],
          datetime.now(timezone.utc).isoformat()))
    conn.commit()
    return jsonify({"ok": True, "bookmarked": True, "promoted": promoted})


@app.route("/api/tumblr/accounts")
def api_tumblr_accounts():
    """投稿先の一覧。トークンは返さない。"""
    return jsonify({"ok": True,
                    "enabled": tumblr_client.is_configured(),
                    "accounts": tumblr_client.public_accounts()})


@app.route("/api/mute", methods=["POST"])
def api_mute(default_source=None):
    """
    投稿主をミュートする／解除する。

    ミュートを持たない出自（X はカテゴリで出し分けるので持たない）は
    400 で断る。できる出自だけが `supports_mute` を名乗る。

    IG の場合は **ig-ray の accounts.is_muted を直接書く**ので向こうの
    画面とも揃う。書き込みは読み取りとは別の接続で行う（読む側は
    query_only のまま）。
    """
    username = (request.form.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"ok": False, "error": "usernameが必要です"}), 400

    # 出自の決め方。**フォームの source を最優先**にする。
    #
    # 以前は「接頭辞から引く → 駄目なら source」の順だった。X が
    # ミュートに対応していなかった頃は、接頭辞の無い名前が X と判定されても
    # 能力が無いので IG に落ちて、結果的に動いていた。X が対応した途端に
    # 接頭辞の無い名前が全部 X 行きになり、IGのミュートが効かなくなる。
    # 名前の形で出自を当てるのは、出自が増えると壊れる。
    name = (request.form.get("source") or default_source or "").strip().lower()
    if name:
        src = sources.by_name(name)
        if src is None:
            # 綴り違いを黙って X 行きにすると、別の出自を伏せたつもりで
            # 関係ない相手を伏せてしまう。知らない名前は断る。
            return jsonify({"ok": False,
                            "error": f"知らない出自です: {name}"}), 400
    else:
        # source が無いときだけ接頭辞で判断する（ig: など）
        src = sources.for_id(username)
    if src is None or not src.supports_mute:
        return jsonify({"ok": False,
                        "error": "この出自にミュートはありません"}), 400

    username = src.normalize_owner(username)
    if not username:
        return jsonify({"ok": False, "error": "usernameが必要です"}), 400
    if not src.available(db_ro()):
        return jsonify({"ok": False,
                        "error": f"{src.label} のアーカイブを読めません"}), 400

    raw = (request.form.get("muted") or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        target = True
    elif raw in ("0", "false", "off", "no"):
        target = False
    else:
        # 明示されていなければ今の状態を反転する
        target = not src.is_muted(db_ro(), username)

    if target:
        # 断る理由があるなら、それをそのまま画面に出す。
        # 「変更できませんでした」だけだと直し方が分からない。
        why = src.mute_refusal(db_ro(), username)
        if why:
            return jsonify({"ok": False, "error": why}), 400

    if not src.set_mute(username, target, request.form.get("reason") or None):
        return jsonify({"ok": False, "error": "ミュートを変更できませんでした"}), 500
    return jsonify({"ok": True, "muted": target, "username": username,
                    "source": src.name})


@app.route("/api/ig/mute", methods=["POST"])
def api_ig_mute():
    """
    旧エンドポイント。画面側は /api/mute を使う。古いタブ対策で残す。

    **出自を ig に固定する。** このURLは IG 専用だったので source を
    送ってこない。名前から当てる作りに任せると、接頭辞の無い名前が
    X 行きになって黙って別の出自を伏せてしまう。
    """
    return api_mute(default_source="ig")


@app.route("/mutes")
def mutes():
    """
    ミュート中のアカウント一覧。解除もここから。

    ミュートを持つ出自ぶんをタブで並べる。出自が増えても
    `supports_mute` を名乗れば勝手に並ぶ。

    出自ごとにミュートの意味が違うので、効果の文面と手入力欄の有無は
    能力（`mute_accepts_any`・`remove_effect`）から決める。
      X  … 監視していない相手のRTを伏せるだけ。取得は止まらない
      IG … 取得も表示も止まる。対象は監視対象の中だけ
    """
    conn = db_ro()
    groups = []
    for src in sources.all_sources():
        if not src.supports_mute or _unused(src):
            continue
        ok = src.available(conn)
        rows = []
        if ok:
            for a in src.muted_accounts(conn):
                a = dict(a)
                a["source"] = src.name
                rows.append(a)
        groups.append({
            "name": src.name,
            "label": src.display_label,
            "available": ok,
            "accounts": rows,
            "accepts_any": src.mute_accepts_any,
        })
    return render_template("mutes.html", groups=groups)


@app.route("/ig-mutes")
def ig_mutes():
    """旧URL。ブックマークが切れないよう恒久リダイレクトで残す。"""
    return redirect(url_for("mutes"), code=301)


@app.route("/api/tumblr/presets")
def api_tumblr_presets():
    """
    Xの投稿主ごとに覚えてあるキャプション／タグを、まとめて1回で返す。
    画面を開いたときに読み込んでおき、tボタンを押した時点では通信しない
    （モーダルを開いてから値が後出しで書き換わるのを避けるため）。
    """
    conn = db()
    rows = conn.execute(
        "SELECT screen_name, caption, tags FROM tumblr_presets").fetchall()
    presets = {r["screen_name"]: {"caption": r["caption"], "tags": r["tags"]}
               for r in rows}
    # ig-ray 側のプリセットは起動時に import_ig_presets() で取り込み済み。
    # ここで ig-ray を読まないのは、X-Ray で消したものが復活しないようにするため。
    return jsonify({"ok": True, "presets": presets})


@app.route("/api/tumblr/preset/delete", methods=["POST"])
def api_tumblr_preset_delete():
    """覚えている内容を捨てて、次回から既定値（ハンドル名＋カテゴリ）に戻す。"""
    screen_name = (request.form.get("screen_name") or "").strip().lstrip("@")
    if not screen_name:
        return jsonify({"ok": False, "error": "screen_nameが必要です"}), 400
    conn = db()
    conn.execute("DELETE FROM tumblr_presets WHERE screen_name=?", (screen_name,))
    conn.commit()
    return jsonify({"ok": True, "screen_name": screen_name})


def _save_tumblr_preset(conn, screen_name, caption, tags):
    """投稿が通ったときだけ呼ぶ。失敗した内容は覚えない。"""
    if not screen_name:
        return
    conn.execute("""
        INSERT INTO tumblr_presets (screen_name, caption, tags, updated_at)
        VALUES (?,?,?,?)
        ON CONFLICT(screen_name) DO UPDATE SET
            caption=excluded.caption, tags=excluded.tags,
            updated_at=excluded.updated_at
    """, (screen_name, caption, tags, datetime.now(timezone.utc).isoformat()))
    conn.commit()


@app.route("/api/tumblr/post", methods=["POST"])
def api_tumblr_post():
    """
    Tumblr に直接投稿する。画像はローカルファイルをそのままアップロードするので、
    外部公開（トンネル）は不要。
    """
    if not tumblr_client.is_configured():
        return jsonify({"ok": False,
                        "error": "Tumblr投稿が未設定です（キーまたはアカウント）"}), 400

    tweet_id = (request.form.get("tweet_id") or "").strip()
    if not tweet_id:
        return jsonify({"ok": False, "error": "tweet_idが必要です"}), 400

    # IGの投稿も投稿できる。IG側のDBには一切書かず、読んだ画像を送るだけ。

    account = tumblr_client.find_account((request.form.get("account") or "").strip())
    if not account:
        return jsonify({"ok": False, "error": "投稿先アカウントが見つかりません"}), 400

    state = (request.form.get("state") or "published").strip()
    if state not in tumblr_client.VALID_STATES:
        return jsonify({"ok": False, "error": f"stateが不正です: {state}"}), 400

    # 添付する画像の添字（未指定なら全部）
    raw_idx = (request.form.get("indices") or "").strip()
    indices = None
    if raw_idx:
        try:
            # 重複は潰しつつ、渡された順序は保つ（添付順になる）
            seen = set()
            indices = []
            for x in raw_idx.split(","):
                x = x.strip()
                if x == "":
                    continue
                n = int(x)
                if n not in seen:
                    seen.add(n)
                    indices.append(n)
        except ValueError:
            return jsonify({"ok": False, "error": "indicesが不正です"}), 400
        if not indices:
            return jsonify({"ok": False, "error": "画像が選択されていません"}), 400

    # 添付する実ファイルの取り出しは出自に委譲する。
    # 以前は IG 用と X 用の分岐がここに並んでいて、IG 側は
    # 「ig-ray から引く → 無ければブックマークのコピーを使う」の
    # 二段構えも含めてこの関数の中に書いてあった。
    src = sources.for_id(tweet_id)
    if src is None:
        return jsonify({"ok": False, "error": "出自が分かりません"}), 400

    # 読みは読み取り専用の接続（query_only が立っている）、
    # X-Ray 側のブックマークは書き込める接続から引く。
    paths, source_url, screen_name = src.post_media(
        db_ro(), db(), tweet_id, indices)
    if not paths:
        return jsonify({"ok": False,
                        "error": "投稿できるローカル画像がありません"}), 400

    raw_caption = (request.form.get("caption") or "").strip()
    raw_tags = (request.form.get("tags") or "").strip()

    # リンクは投稿ごとに違うので、保存するのは本文（raw_caption）だけにして
    # ここで毎回その投稿のURLから巻き直す。
    caption = raw_caption
    if caption and source_url:
        caption = f'<a href="{source_url}">{caption}</a>'
    tags = [t.strip() for t in raw_tags.split(",") if t.strip()]

    res = tumblr_client.create_photo_post(
        account, paths, caption=caption, tags=tags, state=state, source_url=source_url)
    if not res.get("ok"):
        return jsonify(res), 502

    # 投稿が通ってから覚える。失敗した内容を残すと次回それが出てきて紛らわしい。
    # **保存先は常に X-Ray 側のDB。** IG の投稿でも ig-ray のDBには書かない
    # （読み取り専用を崩さないため）。キーは ig: 付きなので衝突しない。
    try:
        _save_tumblr_preset(db(), screen_name, raw_caption, raw_tags)
    except Exception as e:
        # 覚えられなくても投稿自体は成功している。ここで500にはしない。
        print(f"[!] Tumblrプリセットの保存に失敗: {e}")

    res["label"] = account["label"]
    res["count"] = len(paths)
    res["screen_name"] = screen_name
    res["saved_caption"] = raw_caption
    res["saved_tags"] = raw_tags
    return jsonify(res)


# ---------------------------------------------------------------------------
# 動画（v77）
# ---------------------------------------------------------------------------
#
# サムネイルを押すまで何も落とさない。押されたらその場で取りに行き、
# 置き場に入れてから <video> で再生する。詳しい理由は app/videos.py。


def _video_entry(conn, tweet_id, index):
    """その投稿の index 本目の動画dict。無ければ None。"""
    try:
        row = conn.execute("SELECT video_json FROM tweets WHERE tweet_id = ?",
                           (tweet_id,)).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        items = json.loads(row["video_json"] or "[]")
    except ValueError:
        return None
    return items[index] if 0 <= index < len(items) else None


@app.route("/api/video/fetch", methods=["POST"])
def api_video_fetch():
    """再生ボタン。落としてから再生用のURLを返す。"""
    tweet_id = (request.form.get("tweet_id") or "").strip()
    try:
        index = int(request.form.get("index") or 0)
    except ValueError:
        return jsonify({"ok": False, "error": "indexが不正です"}), 400
    if not videos.is_safe_id(tweet_id):
        return jsonify({"ok": False, "error": "tweet_idが必要です"}), 400

    if videos.have(tweet_id, index):
        videos.touch(tweet_id, index)
        return jsonify({"ok": True, "url": url_for("serve_video",
                                                   tweet_id=tweet_id,
                                                   index=index),
                        "detail": "取得済み"})

    entry = _video_entry(db_ro(), tweet_id, index)
    if entry is None:
        return jsonify({"ok": False, "error": "その動画が見つかりません"}), 404
    variants = videos.variants_of(entry)
    if not variants:
        # v77 より前に取り込んだ投稿には mp4 のURLが入っていない
        return jsonify({"ok": False, "fallback": entry.get("url") or "",
                        "error": "この投稿にはmp4のURLが残っていません"
                                 "（v77より前の取得分）"}), 409

    ok, detail = videos.fetch(tweet_id, index, variants)
    if not ok:
        return jsonify({"ok": False, "error": detail,
                        "fallback": entry.get("url") or ""}), 502
    return jsonify({"ok": True, "detail": detail,
                    "url": url_for("serve_video", tweet_id=tweet_id,
                                   index=index)})


@app.route("/video/<tweet_id>/<int:index>")
def serve_video(tweet_id, index):
    """
    落とし済みの動画を返す。**Range に対応する**（conditional=True）。
    対応していないと、シークができないどころか Safari では再生も始まらない。
    """
    if not videos.is_safe_id(tweet_id):
        abort(404)
    path = videos.local_path(tweet_id, index)
    if not os.path.isfile(path):
        abort(404)
    videos.touch(tweet_id, index)
    return send_file(path, mimetype="video/mp4", conditional=True)


@app.route("/api/video/delete", methods=["POST"])
def api_video_delete():
    """置き場から消す。押せばまた落ちてくるので、取り返しはつく。"""
    tweet_id = (request.form.get("tweet_id") or "").strip()
    try:
        index = int(request.form.get("index") or 0)
    except ValueError:
        return jsonify({"ok": False, "error": "indexが不正です"}), 400
    ok, size = videos.delete(tweet_id, index)
    if not ok:
        return jsonify({"ok": False, "error": "見つかりませんでした"}), 404
    return jsonify({"ok": True, "freed": size})


@app.route("/api/media/delete", methods=["POST"])
def api_media_delete():
    """
    画像を削除する。サーバー上の実ファイルも消える（復元不可）。

    tweet_id + index  → その1枚
    tweet_id + all=1  → そのポストの画像を全部
    """
    tweet_id = (request.form.get("tweet_id") or "").strip()
    if not tweet_id:
        return jsonify({"ok": False, "error": "tweet_idが必要です"}), 400

    _src = sources.for_id(tweet_id)
    if _src is None or not _src.supports_media_delete:
        # 外から繋いでいるアーカイブは読むだけ。ここから先は X-Ray 自身の
        # テーブルを前提にしているので、通すとデータを壊す。
        # 画面側でもボタンを出していないが、直接叩かれても拒否する。
        return jsonify({"ok": False,
                        "error": "IGの投稿はX-Rayからは変更できません"}), 400

    conn = db()
    delete_all = (request.form.get("all") or "").strip().lower() in ("1", "true", "on", "yes")

    if delete_all:
        res = cache_utils.delete_all_media(conn, tweet_id)
        if not res.get("ok"):
            return jsonify(res), 404
        return jsonify(res)

    raw = (request.form.get("index") or "").strip()
    try:
        index = int(raw)
    except ValueError:
        return jsonify({"ok": False, "error": "indexが不正です"}), 400

    res = cache_utils.delete_media(conn, tweet_id, index)
    if not res.get("ok"):
        code = 404 if "見つかりません" in res.get("error", "") else 400
        return jsonify(res), code
    return jsonify(res)


@app.route("/bookmarks")
def bookmarks():
    """
    ブックマーク一覧。

    整形は format_tweet に通す。以前はこの画面だけ同じ整形を自前で
    組み立てていて（画像の出し分け・base64・JSTの変換・スペースURLの
    検出が二重にあった）、片方だけ直す事故が起きる形だった。
    ブックマーク表に無い列（自己リプライ）だけ後から埋める。
    """
    conn = db()
    rows = conn.execute("""
        SELECT * FROM bookmarks ORDER BY bookmarked_at DESC
    """).fetchall()

    deleted = cache_utils.deleted_urls(conn)
    tweets = []
    for r in rows:
        d = format_tweet(dict(r), deleted=deleted)
        # この画面に並ぶのは全部ブックマーク済み。
        # bookmarked_ids を引き直すより素直。
        d["is_bookmarked"] = True
        # ブックマーク表は自己リプライを持たない（元ツイートが消えても
        # 残すためのコピーなので、連なりは追えない）。
        d["self_reply"] = None
        tweets.append(d)

    return render_template("bookmarks.html", tweets=tweets, categories=get_categories())


@app.route("/gallery")
def gallery():
    # 動画タブ（v77）。落とし済みの動画を並べ、見る・消すができる。
    # こちらは**置き場にあるものが正**なので、カテゴリでは絞らない
    # （投稿が消えたあとの動画も出したいため。DBに無くても置き場にはある）。
    if request.args.get("kind") == "video":
        conn = db_ro()
        items = videos.listing(conn)
        return render_template(
            "gallery_videos.html",
            items=items,
            total_bytes=sum(i["bytes"] for i in items),
            cap_gb=videos.CAP_GB,
            categories=get_categories(),
            current_category=request.args.get("category", "all"),
            current_source=source_arg(),
            ig_available=ig_on(),
            show_r18=request.args.get("r18", "0") == "1",
        )

    category = request.args.get("category", "all")
    source = source_arg()
    show_r18 = request.args.get("r18", "0") == "1"
    page = page_arg()
    offset = (page - 1) * PER_PAGE

    conn = db_ro()

    rows = timeline_rows(conn, category, PER_PAGE + 1, offset,
                         show_r18=show_r18, require_media=True, source=source)

    has_next = len(rows) > PER_PAGE
    rows = rows[:PER_PAGE]
    rows = sources.attach_media_all(conn, rows)

    # 画像を平坦化（1画像=1グリッドアイテム）
    deleted = cache_utils.deleted_urls(conn)
    gallery_items = []
    for r in rows:
        d = dict(r)
        media = json.loads(d.get("media_json") or "[]")
        local = json.loads(d.get("local_media_json") or "[]")
        for i, remote in enumerate(media):
            if remote in deleted:
                continue
            lp = local[i] if i < len(local) else None
            gallery_items.append({
                "media_index": i,
                "img": lp if lp else remote,
                "screen_name": d["screen_name"],
                "display_name": d["display_name"],
                "url": d["url"],
                "tweet_id": d["tweet_id"],
                "idx": i + 1,                      # 何枚目か（ファイル名用）
                "created_at": d["created_at"],
                "source": d.get("source", "x"),
            })

    next_url = (
        url_for("gallery", category=category, page=page + 1, source=source,
                **({"r18": 1} if show_r18 else {})) if has_next else None
    )
    if request.args.get("partial") == "1":
        return render_template("_gallery_items.html", items=gallery_items, next_url=next_url)

    return render_template(
        "gallery.html",
        next_url=next_url,
        items=gallery_items,
        categories=get_categories(),
        current_category=category,
        current_source=source,
        ig_available=ig_on(),
        show_r18=show_r18,
        page=page,
        has_next=has_next,
    )


@app.route("/search")
def search():
    """
    本文の検索。

    どの出自も**本文の部分一致**で引く。全文検索（FTS5）は使わない —
    既定のトークナイザが日本語の部分一致を1件も返さないため
    （sources.XSource の注記に実測値あり）。

    ブックマークも対象にする。ブックマークは元が消えても残す仕組みなのに、
    **消えた投稿は検索から外れていた**（tweets から消えるため）。
    残しているのに探せないのでは意味が無い。
    """
    q = (request.args.get("q") or "").strip()
    results = []
    if not q:
        return render_template("search.html", results=results, query=q,
                               categories=get_categories())

    conn = db()
    ro = db_ro()
    bookmarked_ids = get_bookmarked_ids(conn)
    deleted_media = cache_utils.deleted_urls(conn)
    seen = set()

    for src in sources.active(ro, "all"):
        try:
            rows = src.search(ro, q, limit=SEARCH_LIMIT)
            rows = src.attach_media(ro, rows)
        except Exception as e:
            print(f"[!] {src.name} の検索に失敗（他の出自で続行）: "
                  f"{type(e).__name__}: {e}")
            continue
        for r in rows:
            if r.get("tweet_id") in seen:
                continue
            seen.add(r.get("tweet_id"))
            results.append(format_tweet(r, bookmarked_ids, deleted_media))

    # ブックマークのうち、元の表から引けなかったもの。
    # 元が消えていてもここには内容のコピーが残っている。
    try:
        for r in conn.execute("""
            SELECT * FROM bookmarks WHERE content LIKE ?
            ORDER BY created_at DESC LIMIT ?
        """, (f"%{q}%", SEARCH_LIMIT)):
            d = dict(r)
            if d.get("tweet_id") in seen:
                continue
            seen.add(d.get("tweet_id"))
            d = format_tweet(d, bookmarked_ids, deleted_media)
            d["is_bookmarked"] = True
            d["self_reply"] = None
            results.append(d)
    except Exception as e:
        print(f"[!] ブックマークの検索に失敗: {type(e).__name__}: {e}")

    results.sort(key=utc_key, reverse=True)
    results = results[:SEARCH_LIMIT]

    return render_template("search.html", results=results, query=q, categories=get_categories())


@app.route("/user/<screen_name>")
def user_profile(screen_name):
    """
    投稿主のページ。出自は screen_name の接頭辞で決まる（ig: など）。

    以前は IG 用に `_ig_user_profile()` という**ページ丸ごとのコピー**が
    あり、射影・統計・描画が二重になっていた。出自ごとに違うのは
    「プロフィールの引き方」「統計の取り方」「投稿の引き方」だけなので、
    そこだけを Source に委譲する。
    """
    date_from = request.args.get("from", "")
    date_to = request.args.get("to", "")
    page = page_arg()
    offset = (page - 1) * PER_PAGE

    src = sources.for_id(screen_name)
    if src is None:
        return "アカウントが見つかりません", 404

    # 外部のアーカイブを読む出自は ATTACH 済みの読み取り専用接続が要る。
    conn = db_ro() if src.id_prefix else db()
    if not src.available(conn):
        return f"{src.label} のアーカイブを読めません", 404

    owner = src.normalize_owner(screen_name)
    acc = src.owner_profile(conn, owner)
    if not acc:
        return "アカウントが見つかりません", 404

    rows = src.owner_rows(conn, owner, PER_PAGE + 1, offset,
                          date_from=date_from, date_to=date_to)
    stats = _finish_stats(src.owner_stats(conn, owner))

    has_next = len(rows) > PER_PAGE
    rows = sources.attach_media_all(conn, rows[:PER_PAGE])
    tweets = [format_tweet(r, get_bookmarked_ids(conn),
                           cache_utils.deleted_urls(conn)) for r in rows]

    next_url = (
        url_for("user_profile", screen_name=screen_name, page=page + 1,
                **{"from": date_from, "to": date_to}) if has_next else None
    )
    if request.args.get("partial") == "1":
        return render_template("_feed.html", tweets=tweets, next_url=next_url)

    return render_template(
        "user.html", account=acc, tweets=tweets, stats=stats,
        date_from=date_from, date_to=date_to, page=page,
        has_next=has_next, next_url=next_url)


def _finish_stats(stats):
    """
    1日あたり投稿数と日付の表示用。出自に関係なく同じ計算なので
    ここでまとめる（以前はX用とIG用に同じ式が2箇所あった）。
    保存期間ベースのベストエフォート。
    """
    stats = dict(stats or {})
    stats["per_day"] = None
    try:
        if stats.get("oldest") and stats.get("newest") and stats.get("total"):
            o = datetime.fromisoformat(stats["oldest"].replace("Z", "+00:00"))
            n = datetime.fromisoformat(stats["newest"].replace("Z", "+00:00"))
            stats["per_day"] = round(stats["total"] / max(1, (n - o).days), 1)
            stats["oldest_jst"] = o.astimezone(JST).strftime("%Y-%m-%d")
            stats["newest_jst"] = n.astimezone(JST).strftime("%Y-%m-%d")
    except Exception:
        pass
    return stats


def _dir_size(path):
    """ディレクトリの合計サイズと件数をベストエフォートで取得"""
    return cache_utils.dir_stats(path)


def _fmt_size(n):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


@app.route("/storage")
def storage():
    # DB本体サイズ
    db_size = 0
    for suffix in ["", "-wal", "-shm"]:
        p = DB_PATH + suffix
        if os.path.exists(p):
            db_size += os.path.getsize(p)

    # inodeを共有カウントし、ハードリンク重複を二重に数えない。
    # 永続を先に数えるので cache_size は「キャッシュを消せば実際に空く容量」になる。
    seen = set()
    persist_size, persist_count = cache_utils.dir_stats(IMAGES_DIR, seen)
    cache_size, cache_count = cache_utils.dir_stats(CACHE_DIR, seen)
    img_size = persist_size + cache_size
    img_count = persist_count + cache_count

    # 動画は画像と桁が違うので、まとめずに分けて出す（v77）。
    # 置き場は CACHE_DIR/videos なので、上の cache_size には既に入っている。
    video_bytes = videos.total_bytes()
    video_count = len(videos.entries())

    # キャッシュのうち保持期間を超えている分（削除見込み）
    stale = cache_utils.cleanup_cache(dry_run=True)

    # ディスク使用量
    try:
        du = shutil.disk_usage(os.path.dirname(DB_PATH) or "/")
        disk_total, disk_used, disk_free = du.total, du.used, du.free
    except Exception:
        disk_total = disk_used = disk_free = 0

    # 統計
    conn = db()
    tweet_count = conn.execute("SELECT COUNT(*) c FROM tweets").fetchone()["c"]
    bookmark_count = conn.execute("SELECT COUNT(*) c FROM bookmarks").fetchone()["c"]

    # IGアーカイブの内訳。**容量は ig-ray 側の持ち物**なので、
    # X-Ray の「消せば空く容量」とは混ぜずに別枠で出す。
    ig_info = None
    ro = db_ro()
    if ig_on():
        st = ig_bridge.stats(ro)
        if st:
            ig_size, ig_count = cache_utils.dir_stats(ig_bridge.IG_CACHE_DIR, set())
            ig_info = {"posts": st["posts"], "accounts": st["accounts"],
                       "size": _fmt_size(ig_size), "count": ig_count,
                       "path": ig_bridge.IG_CACHE_DIR}

    th_info = th_bridge.summary(ro) if th_bridge.is_attached(ro) else None
    if th_info:
        th_size, th_count = cache_utils.dir_stats(th_bridge.MEDIA_DIR, set())
        th_info.update(size=_fmt_size(th_size), count=th_count)

    return render_template(
        "storage.html",
        th=th_info,
        video_bytes=video_bytes, video_count=video_count,
        ig=ig_info,
        db_size=_fmt_size(db_size),
        img_size=_fmt_size(img_size),
        img_count=img_count,
        persist_size=_fmt_size(persist_size),
        persist_count=persist_count,
        cache_size=_fmt_size(cache_size),
        cache_count=cache_count,
        stale_count=stale["deleted"],
        stale_size=_fmt_size(stale["freed"]),
        retention_days=cache_utils.CACHE_RETENTION_DAYS,
        persist_categories=PERSIST_CATEGORIES,
        total_size=_fmt_size(db_size + img_size),
        disk_total=_fmt_size(disk_total),
        disk_used=_fmt_size(disk_used),
        disk_free=_fmt_size(disk_free),
        disk_pct=round(disk_used / disk_total * 100, 1) if disk_total else 0,
        tweet_count=tweet_count,
        bookmark_count=bookmark_count,
    )


@app.route("/api/cache/cleanup", methods=["POST"])
def api_cache_cleanup():
    """
    キャッシュ手動削除。
      days 未指定 → CACHE_RETENTION_DAYS（既定30日）より古いものを削除
      days=0      → 全削除
    ブックマーク参照中の画像は保護され、削除後にDBのパスも同期される。
    """
    raw = request.form.get("days")
    try:
        days = None if raw in (None, "") else max(0, int(raw))
    except ValueError:
        return jsonify({"ok": False, "error": "daysが不正です"}), 400

    res = cache_utils.cleanup_cache(days=days)
    return jsonify({
        "ok": True,
        "deleted": res["deleted"],
        "kept": res["kept"],
        "kept_shared": res.get("kept_shared", 0),
        "freed": _fmt_size(res["freed"]),
        "synced": res["synced"],
        "days": res["days"],
    })


@app.route("/status")
def status():
    conn = db()
    logs = conn.execute("""
        SELECT * FROM scrape_log ORDER BY run_at DESC LIMIT 50
    """).fetchall()
    # 巡回そのものと出口IPの記録。アカウント単位のログに混ぜて出すと
    # 「__run__ というアカウントが失敗している」ように見えるので表を分ける。
    runs = conn.execute("""
        SELECT run_at, kind, status, message FROM run_log
        ORDER BY id DESC LIMIT 20
    """).fetchall()
    accounts = conn.execute("""
        SELECT screen_name, display_name, last_scraped_at FROM accounts
        ORDER BY last_scraped_at DESC
    """).fetchall()

    # IGの過去投稿さかのぼり（バックフィル）の進み具合。
    # ig-ray の CLI でしか見えなかったので、止まっても気づけなかった。
    ro = db_ro()
    ig_backfill = ig_bridge.backfill_jobs(ro) if ig_on() else []

    return render_template("status.html", logs=logs, runs=runs,
                           accounts=accounts, ig_backfill=ig_backfill,
                           th=(th_bridge.summary(ro)
                               if th_bridge.is_attached(ro) else None),
                           # 通知が飛んだ／飛ばなかった記録。
                           # 鳴らないときに気づく手段がここしかない
                           notify_log=notify.recent(ro, 20))


if __name__ == "__main__":
    # ig-ray から引き継ぐプリセットの取り込み。失敗しても画面は出したいので
    # ここで握る（取り込めなければ印が付かず、次の起動でまた試す）。
    try:
        import_ig_presets()
    except Exception as e:
        print(f"[!] Tumblrプリセットの取り込みに失敗: {type(e).__name__}: {e}")

    # Flaskの開発サーバーは本番非推奨。waitressがあればそちらを使う。
    try:
        from waitress import serve
        print("[*] waitress で起動: 0.0.0.0:5000")
        serve(app, host="0.0.0.0", port=5000, threads=8)
    except ImportError:
        print("[!] waitress未インストール。開発サーバーで起動します。")
        app.run(host="0.0.0.0", port=5000, debug=False)
