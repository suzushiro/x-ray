"""
投稿の「出自」（X / Instagram）を1枚の境界にまとめる。

## なぜこれがあるのか

IG を取り込んだとき、IG側だけが `ig_bridge` というモジュールを持ち、
X側のSQLは `web.py` に直書きのままだった。この非対称のせいで、機能を
足すたびに「X用の分岐」と「IG用の分岐」が web.py に溜まっていった。
v54 時点で IG 分岐を持つルートは13本、IGの17列射影は**3箇所に複製**され、
カテゴリ件数の集計はほぼ同形のGROUP BYが2本あった。

ここに置くのは「どのソースも同じ質問に答えられる」という約束だけ。
web.py は**ソースを並べてループする**ようになり、ソースごとの違いは
このファイルの中だけで閉じる。3つめのソース（Tumblr、Bluesky など）を
足すときは、ここに1クラス足せば一覧・検索・件数に乗る。

## 列の約束

`POST_COLUMNS` が唯一の正。1行が (共通列名, X側の式, IG側の式) で、
**共通名・X式・IG式が横に並ぶ**ので、列を足すときに片方だけ直して
しまう事故が起きない。以前は共通名の一覧（TL_COLUMNS）とX射影とIG射影が
離れた場所にあり、`quoted_json` が共通名から漏れて引用RTが黙って
壊れたことがある。

UNION ALL は列名ではなく**位置**で対応するので、並びがずれると
「いいね数の所に返信数が出る」ような壊れ方をする。射影は必ず
`projection()` から作ること。手書きしてはいけない。
"""

import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone

import ig_bridge
import th_bridge


# (共通列名, X側の式, IG側の式)
#
# IG に無い概念（引用RT・動画の別配列など）は NULL を入れて列数と並びを
# 揃える。NULL を入れるのは手抜きではなく、UNION の位置対応を保つため。
POST_COLUMNS = [
    ("source",            "'x'",                 "'ig'"),
    ("tweet_id",          "t.tweet_id",          "'{id_prefix}' || p.shortcode"),
    ("screen_name",       "t.screen_name",       "p.owner_username"),
    ("display_name",      "a.display_name",      "a.full_name"),
    ("content",           "t.content",           "p.caption"),
    ("created_at",        "t.created_at",        "p.date_utc"),
    ("url",               "t.url",
     "'{post_url_prefix}' || p.shortcode || '/'"),
    ("like_count",        "t.like_count",        "p.likes"),
    # IGにリポストの概念は無い
    ("retweet_count",     "t.retweet_count",     "0"),
    ("reply_count",       "t.reply_count",       "p.comments"),
    ("media_json",        "t.media_json",        "p.media_json"),
    # IGの動画は media_json の中に入っている（別列を持たない）
    ("video_json",        "t.video_json",        "NULL"),
    # IGのローカル画像は attach_media() が後から解決する
    ("local_media_json",  "t.local_media_json",  "NULL"),
    ("categories",        "a.categories",        "a.categories_json"),
    ("profile_image_url", "a.profile_image_url", "a.profile_pic_local"),
    ("reply_to_tweet_id", "t.reply_to_tweet_id", "NULL"),
    # IGに引用RTの概念は無い
    ("quoted_json",       "t.quoted_json",       "NULL"),
]

COLUMN_NAMES = tuple(c[0] for c in POST_COLUMNS)

# UNION した結果を外側で並べ替えるときに使う列並び
TL_COLUMNS = ",\n    ".join(COLUMN_NAMES)

# 並び替えのキー。created_at をそのまま文字列比較してはいけない。
# X と IG で保存形式のオフセットが揃っておらず（+09:00 と +00:00 が混在しうる）、
# 素の文字列ソートだと時系列が狂う。strftime はオフセットを畳んで UTC に
# 正規化するので、これを通した値で並べる。
TL_ORDER = "strftime('%Y-%m-%dT%H:%M:%S', created_at)"


class Source:
    """
    1つの出自。web.py はこの口だけを通して投稿を読む。

    サブクラスが埋めるもの:
      name / label       … 画面とクエリ文字列で使う識別子
      _col_index         … POST_COLUMNS の何番目の式を使うか（1=X, 2=IG）
      available(conn)    … いまこのリクエストで読めるか
      owns(post_id)      … そのIDがこのソースのものか
      from_sql()         … FROM 句
      filter_sql(...)    … カテゴリ・R18・メディア有無の絞り込み
      category_counts()  … カテゴリ別件数
    """

    name = ""
    label = ""
    # 幅に余裕のある場所（管理画面・ミュート画面）で使う正式な名前。
    # タイムラインの出自切り替えは横幅が無いので短い `label` のまま。
    # 空なら label を使う（出自を増やすとき書かなくてよい）。
    long_label = ""
    id_prefix = ""
    post_url_prefix = ""
    _col_index = 1

    # ---- 列 ----------------------------------------------------------

    def projection(self):
        """
        SELECT句の列並び。POST_COLUMNS から組み立てるので、
        ソース間で並びがずれることが構造的に起きない。
        """
        parts = []
        for row in POST_COLUMNS:
            name, expr = row[0], row[self._col_index]
            expr = expr.format(id_prefix=self.id_prefix,
                               post_url_prefix=self.post_url_prefix)
            parts.append(f"{expr} AS {name}")
        return ",\n           ".join(parts)

    def select_sql(self, where_sql="", params=(), from_sql=None):
        """
        このソースの投稿を共通列で返す SELECT。where_sql は WHERE 以降。

        from_sql を渡すと FROM 句を差し替える（全文検索で索引テーブルを
        JOIN する場合など）。列の射影は差し替えられない — そこが
        ずれると UNION の位置対応が壊れるため。
        """
        where = f"WHERE {where_sql}" if where_sql else ""
        return f"""
        SELECT {self.projection()}
        {from_sql or self.from_sql()}
        {where}
        """, list(params)

    def ordered_rows(self, conn, where_sql="", params=(), limit=200,
                     offset=0, from_sql=None):
        """共通列で、新しい順に取得する。"""
        sql, p = self.select_sql(where_sql, params, from_sql)
        wrapped = (f"SELECT * FROM ( {sql} ) "
                   f"ORDER BY {TL_ORDER} DESC LIMIT ? OFFSET ?")
        return [dict(r) for r in conn.execute(
            wrapped, (*p, limit, offset)).fetchall()]

    # ---- サブクラスが埋める ------------------------------------------

    def from_sql(self):
        raise NotImplementedError

    def attach(self, conn):
        """
        読み取り用コネクションに自分のデータを繋ぐ。繋ぐものが無ければ True。

        以前は web.py の db_ro() が `ig_bridge.attach()` を直接呼んでいた。
        出自を足しても接続時に繋がらず、一覧に出ない状態になっていた
        （名指しが1箇所残っていた）。
        """
        return True

    def available(self, conn):
        return True

    # True の出自は、使い始めるまで管理・ミュート画面にも出さない。
    # False なら「読めません」の枠を出す（設定ミスに気づけるように）
    hide_until_used = False

    def configured(self):
        """使うつもりがあるか。False なら切り替えの選択肢には出さない。"""
        return True

    def problem(self):
        """使うつもりがあるのに読めないときの理由。"""
        return ""

    def owns(self, post_id):
        return bool(post_id) and str(post_id).startswith(self.id_prefix)

    def feed_filter_sql(self, conn):
        """
        **どの一覧にも効く**絞り込み。投稿主のページにも効く。

        X のミュート（リポスト相手を伏せる）がこれ。伏せる相手は
        監視対象ではないので、その人のページというものが存在しない。
        """
        return "", []

    def visibility_sql(self, conn):
        """
        タイムラインと検索に効く絞り込み。既定は feed_filter_sql と同じ。

        IG の「監視対象だけ出す」はこちらだけに入れてある。投稿主の
        ページにも効かせると、監視を外した人のページが空になって
        「アーカイブごと消えた」ように見えるため。
        """
        return self.feed_filter_sql(conn)

    def filter_sql(self, conn, category="all", show_r18=False,
                   require_media=False):
        """(where_sql, params) を返す。絞り込み無しなら ("", [])。"""
        return "", []

    def text_where(self, q):
        """本文の部分一致。(where_sql, params)。"""
        raise NotImplementedError

    def search(self, conn, q, limit=200):
        """共通列で検索結果を返す。"""
        where, params = self.text_where(q)
        vis, vp = self.visibility_sql(conn)
        if vis:
            where = f"({where}) AND {vis}"
            params = list(params) + list(vp)
        return self.ordered_rows(conn, where, params, limit=limit)

    def owner_rows(self, conn, owner, limit, offset,
                   date_from=None, date_to=None):
        """1人ぶんの投稿。ユーザーページ用。"""
        where, params = [self.owner_where()], [owner]
        feed, fp = self.feed_filter_sql(conn)
        if feed:
            where.append(feed)
            params += list(fp)
        if date_from:
            where.append(f"{self.date_column()} >= ?")
            params.append(date_from)
        if date_to:
            where.append(f"{self.date_column()} <= ?")
            params.append(date_to + "T23:59:59")
        return self.ordered_rows(conn, " AND ".join(where), params,
                                 limit=limit, offset=offset)

    def category_counts(self, conn):
        """({カテゴリ: 件数}, 総件数) を返す。読めなければ ({}, 0)。"""
        return {}, 0

    def attach_media(self, conn, rows):
        """ページ分の行が確定してからローカル画像を解決する（N+1回避）。"""
        return rows

    # ---- 投稿主 ------------------------------------------------------

    def owner_profile(self, conn, owner):
        """
        投稿主のプロフィール。user.html に渡す dict、無ければ None。
        必要なキー: screen_name（URL用）/ handle（表示用）/ display_name /
        categories / categories_list / profile_image_url / source
        """
        raise NotImplementedError

    def owner_stats(self, conn, owner):
        """
        投稿主の統計。total / total_likes / total_rts / oldest / newest /
        with_media / with_video を埋める（取れないものは0やNone）。
        """
        raise NotImplementedError

    # ---- 書き込み・取り出し ------------------------------------------

    def bookmark_payload(self, ro, rw, post_id):
        """
        ブックマークに保存する1件を組み立てる。

        返すのは (列名→値 の dict, 確保した画像の枚数)。
        bookmarks への INSERT は呼び出し側が1箇所で行うので、
        ここでは**値を揃えることと、画像の実体を X-Ray 側に確保すること**
        だけをやる。見つからなければ (None, 0)。

        画像の実体をこちら側へ持ってくるのが肝。参照だけ持つと
        「ブックマークしたのに画像が消える」になる（元が消える／
        キャッシュの保持期間が切れる）。
        """
        raise NotImplementedError

    def post_media(self, ro, rw, post_id, indices=None):
        """
        Tumblr へ添付する実ファイルを返す。

        返すのは (ファイルパスの配列, 出典URL, 表示用の投稿主)。
        indices を渡されたら**その順序どおり**に返す
        （UIが選んだ順に番号を振って見せているため）。
        """
        raise NotImplementedError

    # ---- ミュート ----------------------------------------------------
    #
    # X にミュートは無い（カテゴリで出し分ける）。できる出自だけが名乗る。

    # 画像の手動削除。X-Ray 自身が持っているデータだけ消せる。
    # 外から ATTACH しているアーカイブに書くと向こうを壊す。
    supports_media_delete = False

    supports_mute = False

    # ミュートに「登録されていない名前」を手で足せるか。
    #   True  … 一覧に無い相手も伏せられる（XのRT元など）
    #   False … ミュート対象は監視対象の中だけ（IG）
    # 画面に手入力の欄を出すかどうかの判定に使う。
    mute_accepts_any = False

    @property
    def display_label(self):
        """広い場所で出す名前。"""
        return self.long_label or self.label

    def is_muted(self, conn, owner):
        return False

    def mute_refusal(self, conn, owner):
        """
        この相手をミュートできない理由。できるなら None。

        `set_mute` も自分で断るが、断る理由はそちらからは返らない。
        画面に「なぜ駄目か」を出すためにここで先に見る。
        """
        return None

    def set_mute(self, owner, muted, reason=None):
        return False

    def muted_accounts(self, conn):
        return []

    # ---- 監視対象の管理 ----------------------------------------------
    #
    # 画面から増やせる出自だけが supports_account_add を名乗る。
    # 外から読んでいるだけのアーカイブに書き込むと向こうを壊すので、
    # 能力で判定する（ミュートと同じ考え方）。

    supports_account_add = False

    # 監視をやめた相手を「アーカイブ」として残せるか。
    # 残せる出自では、やめても投稿・画像はそのまま見られる。
    supports_archive = False

    # 監視をやめたときに保存済みの投稿がどうなるか。
    # 画面で警告の文面を変えるために持つ（黙って消えるのが一番困る）。
    #   "delete" … 保存済みの投稿も消える（戻せない）
    #   "hide"   … 一覧から消えるだけ。登録し直せば戻る
    remove_effect = "hide"

    # さかのぼり取得（過去投稿）に対応しているか
    supports_backfill = False

    def list_accounts(self, conn):
        """
        監視対象の一覧。画面に出す形の dict を返す。

        キー: handle / display_name / categories(list) / last_at / source
        """
        return []

    def available_categories(self, conn):
        """カテゴリの選択肢。"""
        return []

    def add_account(self, handle, display_name="", categories=()):
        """(ok, エラー文) を返す。カテゴリは任意（後から付けられる）。"""
        return False, "この出自ではアカウントを追加できません"

    def update_account(self, handle, display_name=None, categories=None):
        """渡されたものだけ更新する。(ok, エラー文)。"""
        return False, "この出自ではアカウントを編集できません"

    def archived_accounts(self, conn):
        """監視をやめたが、投稿は残っている相手。"""
        return []

    def restore_account(self, handle):
        """監視を再開する。(ok, エラー文)。"""
        return False, "この出自は監視の再開に対応していません"

    def purge_account(self, handle):
        """保存済みの投稿ごと完全に消す。(ok, エラー文)。"""
        return False, "この出自は完全削除に対応していません"

    def remove_account(self, handle):
        """監視をやめる。(ok, エラー文)。効果は remove_effect のとおり。"""
        return False, "この出自ではアカウントを削除できません"

    def add_backfill(self, handle):
        """さかのぼり取得の対象に加える。(ok, エラー文)。"""
        return False, "この出自にさかのぼりはありません"

    # ---- メディアの配信 ----------------------------------------------

    def media_dirs(self):
        """
        `/media/<name>/<path>` で配信するディレクトリ（先に見つかった方を使う）。
        空なら配信しない。
        """
        return []

    def normalize_owner(self, owner):
        """画面やAPIから来た投稿主の表記を、このソース内部の形に直す。"""
        if self.id_prefix and str(owner).startswith(self.id_prefix):
            return str(owner)[len(self.id_prefix):]
        return owner

    # ---- 組み立て ----------------------------------------------------

    def timeline_sql(self, conn, category="all", show_r18=False,
                     require_media=False):
        where, params = self.filter_sql(conn, category, show_r18,
                                        require_media)
        return self.select_sql(where, params)

    def owner_where(self):
        raise NotImplementedError

    def date_column(self):
        raise NotImplementedError


class XSource(Source):
    """X（Twitter）。X-Ray 自身の tweets / accounts テーブル。"""

    supports_media_delete = True        # 自分のデータなので消せる
    name = "x"
    label = "X"
    id_prefix = ""          # XのツイートIDには接頭辞が付かない
    _col_index = 1

    def from_sql(self):
        return ("FROM tweets t\n"
                "        JOIN accounts a ON t.screen_name = a.screen_name")

    def owns(self, post_id):
        # 接頭辞が無いのが X。他のどのソースのものでもなければ X と見なす。
        # ここで「接頭辞が空だから常に True」にすると ig: のIDまで拾うので、
        # 判定は registry の for_id() が順番を保証する。
        return bool(post_id) and ":" not in str(post_id)

    def owner_where(self):
        return "t.screen_name = ?"

    def date_column(self):
        return "t.created_at"

    def filter_sql(self, conn, category="all", show_r18=False,
                   require_media=False):
        # カテゴリを選んでいるときは R18 で追加の絞り込みをしない（既存の挙動）。
        # 「all のときだけ R18 を伏せる」が元からの仕様で、タブで R18 を
        # 選べば出る。
        where, params = [], []
        vis, vp = self.visibility_sql(conn)
        if vis:
            where.append(vis)
            params += list(vp)
        if category == "all":
            if not show_r18:
                where.append("a.categories NOT LIKE '%\"R18\"%'")
        else:
            where.append("a.categories LIKE ?")
            params.append(f'%"{category}"%')
        if require_media:
            where.append("t.media_json IS NOT NULL AND t.media_json != '[]'")
        return " AND ".join(where), params

    def text_where(self, q):
        return "t.content LIKE ?", [f"%{q}%"]

    # --- ミュート（リポスト相手を伏せる） ---
    #
    # **監視対象はミュートできない。** 狙いは「自分が見ている人が
    # リポスト／引用した相手」を一覧に出さないことなので、監視している
    # 本人を伏せる用途ではない。伏せたいなら監視から外すほうが素直。
    #
    # リポストは2つの形で保存されている:
    #   引用RT … quoted_json に引用元の screen_name が入る
    #   通常RT … 本文が "RT @相手: ..." で始まる（列は持たない）
    # 両方を見る。

    supports_mute = True
    # Xのミュートは「監視していない相手のRTを伏せる」ためのものなので、
    # 一覧に無い名前を手で足せる
    mute_accepts_any = True

    def mute_refusal(self, conn, owner):
        # 監視対象は伏せない。取得は続くのに一覧に出てこない状態になる
        try:
            if conn.execute("SELECT 1 FROM accounts WHERE"
                            " LOWER(screen_name)=LOWER(?)",
                            ((owner or "").strip().lstrip("@"),)).fetchone():
                return "監視対象のアカウントはミュートできません"
        except sqlite3.Error:
            pass
        return None

    def _muted_set(self, conn):
        try:
            return {r["screen_name"].lower() for r in conn.execute(
                "SELECT screen_name FROM muted_accounts")}
        except sqlite3.Error:
            # 表がまだ無い（マイグレーション前）。伏せないだけで画面は出す
            return set()

    def feed_filter_sql(self, conn):
        names = sorted(self._muted_set(conn))
        if not names:
            return "", []
        ph = ",".join("?" * len(names))
        # 引用元の取り出しは json_extract。古いSQLiteで使えないときは
        # 伏せずに通す（画面が落ちるよりは出すほうがまし）。
        if _has_json1(conn):
            quoted = (f"LOWER(COALESCE("
                      f"json_extract(t.quoted_json, '$.screen_name'), ''))"
                      f" NOT IN ({ph})")
        else:
            quoted = "1=1"
        # 通常RT: "RT @名前: " を本文の先頭から取り出す
        plain = (f"LOWER(CASE WHEN t.content LIKE 'RT @%:%'"
                 f" THEN substr(t.content, 5, instr(t.content, ':') - 5)"
                 f" ELSE '' END) NOT IN ({ph})")
        params = list(names) * (2 if _has_json1(conn) else 1)
        return f"({quoted} AND {plain})", params

    def is_muted(self, conn, owner):
        return (owner or "").lower() in self._muted_set(conn)

    def muted_accounts(self, conn):
        # 列名は IG 側（ig_bridge.muted_accounts）と揃える。
        # 画面は出自を問わず同じテンプレートで出すので、
        # ここで名前が違うと理由だけ消えるような差が出る。
        try:
            return [dict(r) for r in conn.execute(
                "SELECT screen_name AS username, NULL AS full_name,"
                " COALESCE(reason, '') AS reason,"
                " COALESCE(muted_at, '') AS muted_at"
                " FROM muted_accounts ORDER BY screen_name")]
        except sqlite3.Error:
            return []

    def set_mute(self, owner, muted, reason=None):
        from db import get_conn
        owner = (owner or "").strip().lstrip("@")
        if not owner:
            return False
        conn = get_conn()
        try:
            if muted:
                # 監視対象は伏せない。見るために登録した人を一覧から
                # 消せてしまうと、取得は続くのに出てこない状態になる
                if conn.execute("SELECT 1 FROM accounts WHERE"
                                " LOWER(screen_name)=LOWER(?)",
                                (owner,)).fetchone():
                    return False
                conn.execute(
                    "INSERT INTO muted_accounts (screen_name, reason, muted_at)"
                    " VALUES (?,?,?)"
                    " ON CONFLICT(screen_name) DO UPDATE SET"
                    " reason=excluded.reason, muted_at=excluded.muted_at",
                    (owner, reason,
                     datetime.now(timezone.utc).isoformat()))
            else:
                conn.execute("DELETE FROM muted_accounts WHERE"
                             " LOWER(screen_name)=LOWER(?)", (owner,))
            conn.commit()
            return True
        except sqlite3.Error as e:
            print(f"[!] ミュートの変更に失敗: {e}")
            return False
        finally:
            conn.close()

    # 全文検索（FTS5）は使わない。
    #
    # 既定のトークナイザ（unicode61）は日本語の連なりを**ひとかたまりの
    # トークン**として扱うので、「猫」「写真」のような部分一致が
    # **1件も返らない**（実測）。本文が日本語主体の X-Ray では
    # 検索が機能していないのと同じだった。しかも例外を投げずに
    # 0件を返すので、LIKE へのフォールバックも働かなかった。
    #
    # trigram トークナイザは3文字以上なら引けるが、2文字以下は駄目で、
    # 索引は tweets 本体より大きい（23万行で本体25MBに対し30〜44MB）。
    # LIKE + LIMIT は同じ規模で 0.1ms、全件でも62msだったので、
    # 索引を持つ意味が無い。tweets_fts は v58 で撤去した。

    # --- 監視対象の管理（X） ---
    #
    # 真のマスタは data/accounts.json。DB の accounts はそれを流し込んだもの。
    # 片方だけ書くと、次の起動やシードで巻き戻るので必ず両方に書く。

    supports_account_add = True

    # 監視をやめても保存済みの投稿は消さない（v66）。
    #
    # v65までは行ごと消していた。タイムラインが accounts との
    # INNER JOIN なので「行を消す＝過去の投稿も見えなくなる」作りで、
    # **見るために集めたものを、見るのをやめた拍子に失っていた。**
    # いまは行を残して is_target=0 にするだけ。JOIN は成立したままなので、
    # アーカイブ分も今までどおり一覧・検索・投稿主のページに出る。
    supports_archive = True
    remove_effect = "archive"

    def _is_target(self, conn):
        """screen_name → 監視中か。古いDB（列が無い）では全部 True。"""
        try:
            return {r["screen_name"]: bool(r["is_target"]) for r in conn.execute(
                "SELECT screen_name, is_target FROM accounts")}
        except sqlite3.Error:
            return {}

    def list_accounts(self, conn):
        import seed_accounts
        accounts, _cats = seed_accounts._load_from_json()
        last = {r["screen_name"]: r["last_scraped_at"] for r in conn.execute(
            "SELECT screen_name, last_scraped_at FROM accounts")}
        live = self._is_target(conn)
        # アーカイブ済みはここに出さない（下の archived_accounts に回す）
        return [{"handle": sn, "display_name": dn, "categories": list(cats),
                 "last_at": last.get(sn), "source": self.name}
                for sn, dn, cats in accounts if live.get(sn, True)]

    def archived_accounts(self, conn):
        """
        監視をやめたが投稿は残っている相手。

        何件残っているかも出す。「消していない」と書くより、
        件数が見えるほうが安心できる。
        """
        try:
            rows = conn.execute(
                "SELECT screen_name, display_name, categories, archived_at"
                " FROM accounts WHERE is_target = 0"
                " ORDER BY archived_at DESC, screen_name").fetchall()
        except sqlite3.Error:
            return []
        if not rows:
            return []
        names = [r["screen_name"] for r in rows]
        ph = ",".join("?" * len(names))
        counts = {}
        try:
            counts = {r["screen_name"]: r["n"] for r in conn.execute(
                f"SELECT screen_name, COUNT(*) AS n FROM tweets"
                f" WHERE screen_name IN ({ph}) GROUP BY screen_name", names)}
        except sqlite3.Error:
            pass
        out = []
        for r in rows:
            out.append({
                "handle": r["screen_name"],
                "display_name": r["display_name"] or r["screen_name"],
                "categories": json.loads(r["categories"] or "[]"),
                "archived_at": (r["archived_at"] or "")[:16].replace("T", " "),
                "posts": counts.get(r["screen_name"], 0),
                "source": self.name,
            })
        return out

    def available_categories(self, conn):
        import seed_accounts
        _accounts, cats = seed_accounts._load_from_json()
        return list(cats)

    def _write(self, accounts, cats):
        import seed_accounts
        seed_accounts.save_to_json(accounts, cats)

    def add_account(self, handle, display_name="", categories=()):
        import seed_accounts
        from db import get_conn
        handle = (handle or "").strip().lstrip("@")
        if not handle:
            return False, "ユーザー名を入れてください"
        accounts, cats = seed_accounts._load_from_json()
        if any(a[0].lower() == handle.lower() for a in accounts):
            return False, f"@{handle} は既に登録済みです"

        # 表示名は任意。空ならユーザー名を使う（後から編集できる）。
        # X のスクレイパーは accounts.display_name を更新しないので、
        # ここで入れた値がそのまま画面に出る。
        display_name = (display_name or "").strip() or handle
        categories = list(categories or [])

        accounts.append((handle, display_name, categories))
        self._write(accounts, cats)

        conn = get_conn()
        try:
            conn.execute("""
                INSERT INTO accounts (screen_name, display_name, categories)
                VALUES (?,?,?)
                ON CONFLICT(screen_name) DO UPDATE SET
                    display_name=excluded.display_name,
                    categories=excluded.categories
            """, (handle, display_name,
                  json.dumps(categories, ensure_ascii=False)))
            conn.commit()
        finally:
            conn.close()
        return True, ""

    def update_account(self, handle, display_name=None, categories=None):
        import seed_accounts
        from db import get_conn
        handle = (handle or "").strip().lstrip("@")
        accounts, cats = seed_accounts._load_from_json()
        found = False
        out = []
        for sn, dn, cs in accounts:
            if sn.lower() == handle.lower():
                found = True
                if display_name is not None and display_name.strip():
                    dn = display_name.strip()
                if categories is not None:
                    cs = list(categories)
                sn_keep, dn, cs = sn, dn, cs
                out.append((sn_keep, dn, cs))
            else:
                out.append((sn, dn, cs))
        if not found:
            return False, f"@{handle} は登録されていません"
        self._write(out, cats)

        new = next(a for a in out if a[0].lower() == handle.lower())
        conn = get_conn()
        try:
            conn.execute(
                "UPDATE accounts SET display_name=?, categories=?"
                " WHERE screen_name=?",
                (new[1], json.dumps(new[2], ensure_ascii=False), new[0]))
            conn.commit()
        finally:
            conn.close()
        return True, ""

    def remove_account(self, handle):
        """
        巡回をやめる。**何も消さない。**

        accounts.json からは外さない。表示名とカテゴリを覚えたまま
        戻せるようにするため（JSONはいま知っている相手の台帳で、
        巡回するかどうかは別の話）。
        """
        from db import get_conn
        handle = (handle or "").strip().lstrip("@")
        if not handle:
            return False, "ユーザー名を入れてください"
        conn = get_conn()
        try:
            cur = conn.execute(
                "UPDATE accounts SET is_target = 0, archived_at = ?"
                " WHERE screen_name = ? AND is_target = 1",
                (datetime.now(timezone.utc).isoformat(), handle))
            conn.commit()
            if not cur.rowcount:
                return False, f"@{handle} は監視していません"
        except sqlite3.Error as e:
            return False, f"やめられませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()
        return True, ""

    def restore_account(self, handle):
        """巡回を再開する。カテゴリは覚えたままなので付け直しは要らない。"""
        from db import get_conn
        handle = (handle or "").strip().lstrip("@")
        conn = get_conn()
        try:
            cur = conn.execute(
                "UPDATE accounts SET is_target = 1, archived_at = NULL"
                " WHERE screen_name = ?", (handle,))
            conn.commit()
            if not cur.rowcount:
                return False, f"@{handle} は登録されていません"
        except sqlite3.Error as e:
            return False, f"戻せませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()
        return True, ""

    def purge_account(self, handle):
        """
        保存済みの投稿ごと完全に消す。**戻せない。**

        v65までの「削除」と同じ。画像のファイル自体はここでは消さない
        （どの投稿からも参照されなくなった画像は、ストレージ画面の
        掃除でまとめて落とす）。
        """
        import seed_accounts
        from db import get_conn
        handle = (handle or "").strip().lstrip("@")
        if not handle:
            return False, "ユーザー名を入れてください"
        accounts, cats = seed_accounts._load_from_json()
        self._write([a for a in accounts if a[0] != handle], cats)
        conn = get_conn()
        try:
            conn.execute("DELETE FROM accounts WHERE screen_name=?", (handle,))
            conn.execute("DELETE FROM tweets WHERE screen_name=?", (handle,))
            conn.commit()
        finally:
            conn.close()
        return True, ""

    def owner_profile(self, conn, owner):
        acc = conn.execute("SELECT * FROM accounts WHERE screen_name = ?",
                           (owner,)).fetchone()
        if not acc:
            return None
        d = dict(acc)
        d["handle"] = d["screen_name"]
        d["categories_list"] = json.loads(d.get("categories") or "[]")
        d["source"] = self.name
        return d

    def owner_stats(self, conn, owner):
        # **一覧と同じ絞り込みを掛ける。** ミュートで隠した投稿を数に
        # 入れると「4投稿」と書いてあるのに2件しか出ない、になる。
        where, params = self.feed_filter_sql(conn)
        cond = " AND " + where if where else ""
        st = dict(conn.execute(f"""
            SELECT COUNT(*) as total,
                   COALESCE(SUM(t.like_count), 0) as total_likes,
                   COALESCE(SUM(t.retweet_count), 0) as total_rts,
                   MIN(t.created_at) as oldest,
                   MAX(t.created_at) as newest
            FROM tweets t WHERE t.screen_name = ?{cond}
        """, (owner, *params)).fetchone() or {})
        m = conn.execute(f"""
            SELECT
              COALESCE(SUM(CASE WHEN t.media_json IS NOT NULL
                                 AND t.media_json != '[]' THEN 1 ELSE 0 END), 0)
                AS with_media,
              COALESCE(SUM(CASE WHEN t.video_json IS NOT NULL
                                 AND t.video_json != '[]' THEN 1 ELSE 0 END), 0)
                AS with_video
            FROM tweets t WHERE t.screen_name = ?{cond}
        """, (owner, *params)).fetchone()
        st["with_media"] = m["with_media"]
        st["with_video"] = m["with_video"]
        return st

    def bookmark_payload(self, ro, rw, post_id):
        import cache_utils
        row = rw.execute("""
            SELECT t.*, a.display_name, a.categories, a.profile_image_url
            FROM tweets t JOIN accounts a ON t.screen_name = a.screen_name
            WHERE t.tweet_id = ?
        """, (post_id,)).fetchone()
        if not row:
            return None, 0
        d = dict(row)

        # キャッシュ → 永続へ昇格（ブックマークした画像は消えないようにする）
        promoted = 0
        try:
            local_paths = json.loads(d.get("local_media_json") or "[]")
        except Exception:
            local_paths = []
        if any(p and p.startswith("/cache/") for p in local_paths):
            local_paths, promoted = cache_utils.promote(local_paths)
            d["local_media_json"] = json.dumps(local_paths, ensure_ascii=False)
            rw.execute("UPDATE tweets SET local_media_json=? WHERE tweet_id=?",
                       (d["local_media_json"], post_id))
        return {
            "tweet_id": d["tweet_id"], "screen_name": d["screen_name"],
            "display_name": d["display_name"], "content": d["content"],
            "created_at": d["created_at"], "url": d["url"],
            "media_json": d.get("media_json"),
            "local_media_json": d.get("local_media_json"),
            "video_json": d.get("video_json"),
            "categories": d.get("categories"),
            "profile_image_url": d.get("profile_image_url"),
            "quoted_json": d.get("quoted_json"),
        }, promoted

    def post_media(self, ro, rw, post_id, indices=None):
        import media_utils
        paths = media_utils.local_image_paths(post_id, rw, indices)
        row = rw.execute(
            "SELECT url, screen_name FROM tweets WHERE tweet_id=?",
            (post_id,)).fetchone() or rw.execute(
            "SELECT url, screen_name FROM bookmarks WHERE tweet_id=?",
            (post_id,)).fetchone()
        url = (row["url"] if row else "") or ""
        owner = (row["screen_name"] if row else "") or ""
        return paths, url, owner

    def media_dirs(self):
        from cache_utils import CACHE_DIR, IMAGES_DIR
        return [IMAGES_DIR, CACHE_DIR]

    def category_counts(self, conn):
        # accounts.categories の組み合わせは高々アカウント数ぶんしか無いので
        # GROUP BY で畳める。カテゴリ数ぶん COUNT+LIKE をループすると
        # （categories はJSON文字列なのでインデックスが効かず）毎回
        # フルスキャン×N回になる。
        counts, total = {}, 0
        for r in conn.execute("""
            SELECT a.categories AS cats, COUNT(*) AS cnt
            FROM tweets t
            JOIN accounts a ON t.screen_name = a.screen_name
            GROUP BY a.categories
        """):
            total += r["cnt"]
            for c in _json_list(r["cats"]):
                counts[c] = counts.get(c, 0) + r["cnt"]
        return counts, total


class IgSource(Source):
    """
    Instagram。ig-ray のDBを ATTACH して読む。

    データの出入り（ATTACH・キャッシュのパス解決・ミュート・健康状態）は
    `ig_bridge` が持ち、ここは「どういうSQLで共通列にするか」だけを持つ。
    """

    name = "ig"
    label = "IG"              # タイムラインの切り替えは幅が無いので短く
    long_label = "Instagram"  # 管理画面・ミュート画面はこちら
    _col_index = 2

    def __init__(self, bridge):
        self._b = bridge
        self.id_prefix = bridge.ID_PREFIX
        self.post_url_prefix = bridge.POST_URL_PREFIX

    @property
    def schema(self):
        return self._b.SCHEMA

    def from_sql(self):
        s = self.schema
        return (f"FROM {s}.posts p\n"
                f"        LEFT JOIN {s}.accounts a "
                f"ON p.owner_username = a.username")

    def attach(self, conn):
        return self._b.attach(conn)

    def configured(self):
        return self._b.configured()

    def problem(self):
        return self._b.IG_LAST_ERROR or self._b.IG_DB_REASON

    def available(self, conn):
        # この接続に実際に ATTACH できているかを見る。
        # リクエスト状態（flask の g）に頼らないので、テストや CLI から
        # 素の接続を渡しても同じ答えになる。
        # sqlite3.Connection には属性を付けられない（__dict__ が無い）ので、
        # 接続に印を付ける方式は取れない。
        return self._b.is_attached(conn)

    def owner_where(self):
        return "p.owner_username = ?"

    def date_column(self):
        return "p.date_utc"

    def visibility_sql(self, conn):
        # 監視対象外とミュートを伏せる。一覧・検索・ユーザーページの
        # どれでも効かせる必要がある。
        return self._b.hidden_owner_sql(conn)

    def text_where(self, q):
        return "p.caption LIKE ?", [f"%{q}%"]

    def filter_sql(self, conn, category="all", show_r18=False,
                   require_media=False):
        hide_sql, params = self.visibility_sql(conn)
        clauses = [hide_sql] if hide_sql else []
        params = list(params)

        # カテゴリの絞り込みは X 側と同じ規則にする。
        # ig-ray の categories_json も同じ「JSON配列の文字列」なので LIKE が効く。
        if category == "all":
            if not show_r18:
                clauses.append(
                    "COALESCE(a.categories_json,'') NOT LIKE '%\"R18\"%'")
        else:
            clauses.append("a.categories_json LIKE ?")
            params.append(f'%"{category}"%')

        if require_media:
            clauses.append("p.media_json IS NOT NULL AND p.media_json != '[]'")
        return " AND ".join(clauses), params

    def category_counts(self, conn):
        # 表示には出ているのに件数に入っていないと「photographer 0件」なのに
        # 写真が並ぶ、という食い違いになる。
        counts, total = {}, 0
        try:
            hide_sql, params = self._b.hidden_owner_sql(conn)
            where = f"WHERE {hide_sql} " if hide_sql else ""
            s = self.schema
            for r in conn.execute(f"""
                SELECT a.categories_json AS cats, COUNT(*) AS cnt
                FROM {s}.posts p
                LEFT JOIN {s}.accounts a ON p.owner_username = a.username
                {where}GROUP BY a.categories_json
            """, params):
                total += r["cnt"]
                for c in _json_list(r["cats"]):
                    counts[c] = counts.get(c, 0) + r["cnt"]
        except Exception as e:
            print(f"[!] IGの件数集計に失敗: {type(e).__name__}: {e}")
            return {}, 0
        return counts, total

    def attach_media(self, conn, rows):
        return self._b.attach_media(conn, rows)

    def media_dirs(self):
        return [self._b.IG_CACHE_DIR] if self._b.IG_CACHE_DIR else []

    # --- 監視対象の管理（IG） ---
    #
    # ig-ray の accounts テーブルを直接書く。CLI（`ig-accounts add`）と
    # 同じ表なので、どちらから入れても同じ状態になる。
    # 読み取り用の接続は query_only なので、書くときだけ別に開く。

    supports_account_add = True
    supports_backfill = True

    # 監視をやめても投稿は消さない。is_target を 0 にするだけなので、
    # 登録し直せば一覧に戻る（カテゴリも残る）。
    #
    # ただし **一覧からは消える**。表示は is_target=1 のホワイトリストで
    # 絞っているため。消えるのが「ファイルごと」ではなく「表示から」だと
    # 分かるように、画面の文面を remove_effect で変える。
    supports_archive = True
    remove_effect = "hide"

    def list_accounts(self, conn):
        if not self.available(conn):
            return []
        S = self.schema
        cols = self._b._columns(conn, "accounts")
        muted = "COALESCE(is_muted, 0)" if "is_muted" in cols else "0"
        rows = conn.execute(f"""
            SELECT a.username, a.full_name, a.categories_json,
                   {muted} AS is_muted,
                   (SELECT MAX(date_utc) FROM {S}.posts p
                     WHERE p.owner_username = a.username) AS last_at
            FROM {S}.accounts a
            WHERE COALESCE(a.is_target, 0) = 1
            ORDER BY a.username
        """).fetchall()
        return [{"handle": r["username"],
                 "display_name": r["full_name"] or r["username"],
                 "categories": _json_list(r["categories_json"]),
                 "muted": bool(r["is_muted"]),
                 "last_at": r["last_at"], "source": self.name}
                for r in rows]

    def available_categories(self, conn):
        """
        選択肢は X 側と同じものを出す。IG 側に別の一覧を持たせると
        同じ意味のカテゴリが2つに分かれて、絞り込みが噛み合わなくなる。
        """
        import seed_accounts
        _accounts, cats = seed_accounts._load_from_json()
        used = set()
        if self.available(conn):
            for a in self.list_accounts(conn):
                used.update(a["categories"])
        return sorted(set(cats) | used)

    def add_account(self, handle, display_name="", categories=()):
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        if not handle:
            return False, "ユーザー名を入れてください"
        conn = self._b.write_conn()
        if conn is None:
            return False, "IGのアーカイブに書き込めません"
        try:
            # 書き込み用接続には ATTACH が無いので columns_of を使う。
            # _columns（スキーマ名付き）だと黙って空集合になり、
            # 「対応していません」と誤って断ってしまう。
            cols = self._b.columns_of(conn, "accounts")
            if "is_target" not in cols:
                return False, "このIGのDBは監視対象の管理に対応していません"
            cur = conn.execute(
                "SELECT COALESCE(is_target,0) AS t FROM accounts"
                " WHERE username=?", (handle,)).fetchone()
            if cur and cur["t"]:
                return False, f"@{handle} は既に登録済みです"

            cats = json.dumps(list(categories or []), ensure_ascii=False)
            sets = ["is_target = 1"]
            params = []
            # 既存の行を戻すときは、カテゴリを渡されていなければ触らない。
            # 行を残しているのは「カテゴリごと戻せる」ようにするためなので、
            # 無条件に上書きすると残した意味が無くなる（実際に消した）。
            if "categories_json" in cols and categories:
                sets.append("categories_json = ?")
                params.append(cats)
            if display_name and "full_name" in cols:
                sets.append("full_name = ?")
                params.append(display_name.strip())

            if cur:
                # 以前に外したアカウント。行を残しているので戻すだけ
                conn.execute(
                    f"UPDATE accounts SET {', '.join(sets)} WHERE username=?",
                    (*params, handle))
            else:
                fields = ["username", "is_target"]
                values = [handle, 1]
                if "categories_json" in cols:
                    fields.append("categories_json")
                    values.append(cats)
                if display_name and "full_name" in cols:
                    fields.append("full_name")
                    values.append(display_name.strip())
                conn.execute(
                    f"INSERT INTO accounts ({', '.join(fields)})"
                    f" VALUES ({', '.join('?' * len(fields))})", values)
            conn.commit()
            return True, ""
        except Exception as e:
            return False, f"追加できませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()

    def update_account(self, handle, display_name=None, categories=None):
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        conn = self._b.write_conn()
        if conn is None:
            return False, "IGのアーカイブに書き込めません"
        try:
            cols = self._b.columns_of(conn, "accounts")
            sets, params = [], []
            if categories is not None and "categories_json" in cols:
                sets.append("categories_json = ?")
                params.append(json.dumps(list(categories), ensure_ascii=False))
            if display_name is not None and display_name.strip() \
                    and "full_name" in cols:
                sets.append("full_name = ?")
                params.append(display_name.strip())
            if not sets:
                return True, ""
            cur = conn.execute(
                f"UPDATE accounts SET {', '.join(sets)} WHERE username=?",
                (*params, handle))
            conn.commit()
            if not cur.rowcount:
                return False, f"@{handle} は登録されていません"
            return True, ""
        except Exception as e:
            return False, f"編集できませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()

    def archived_accounts(self, conn):
        """
        監視をやめたが、投稿は残っている相手。

        IGは X と違い、やめると**一覧からは消える**（表示を監視対象に
        絞っているため）。投稿主のページからは今までどおり見られる。
        """
        if not self.available(conn):
            return []
        S = self.schema
        try:
            rows = conn.execute(
                f"SELECT username, full_name, categories_json FROM {S}.accounts"
                f" WHERE COALESCE(is_target, 1) = 0 ORDER BY username").fetchall()
        except sqlite3.Error:
            return []
        out = []
        for r in rows:
            n = 0
            try:
                n = conn.execute(f"SELECT COUNT(*) FROM {S}.posts"
                                 " WHERE owner_username = ?",
                                 (r["username"],)).fetchone()[0]
            except sqlite3.Error:
                pass
            out.append({
                "handle": r["username"],
                "display_name": r["full_name"] or r["username"],
                "categories": json.loads(r["categories_json"] or "[]"),
                "archived_at": "",
                "posts": n,
                "source": self.name,
            })
        return out

    def restore_account(self, handle):
        """監視を再開する。カテゴリは残っているので付け直しは要らない。"""
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        conn = self._b.write_conn()
        if conn is None:
            return False, "IGのアーカイブに書き込めません"
        try:
            cur = conn.execute(
                "UPDATE accounts SET is_target = 1 WHERE username=?", (handle,))
            conn.commit()
            if not cur.rowcount:
                return False, f"@{handle} は登録されていません"
            return True, ""
        except Exception as e:
            return False, f"戻せませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()

    def remove_account(self, handle):
        """
        監視をやめる。**行も投稿も消さない**（is_target を 0 にするだけ）。

        CLI の `remove` は accounts から行を消すが、ここでは残す。
        カテゴリを覚えたまま戻せるようにするため。
        """
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        conn = self._b.write_conn()
        if conn is None:
            return False, "IGのアーカイブに書き込めません"
        try:
            cur = conn.execute(
                "UPDATE accounts SET is_target = 0 WHERE username=?",
                (handle,))
            conn.commit()
            if not cur.rowcount:
                return False, f"@{handle} は登録されていません"
            return True, ""
        except Exception as e:
            return False, f"外せませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()

    def add_backfill(self, handle):
        """
        さかのぼり取得の対象に加える。**取得は始まらない。**

        常駐ワーカー（ig-backfill-worker）を上げたときに進む。
        ここで勝手に始めないのは、イテレータを生かしたまま常駐させる
        必要があり、1回こっきりの起動では毎回1ページ目を取り直して
        リクエストが倍増するため。
        """
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        conn = self._b.write_conn()
        if conn is None:
            return False, "IGのアーカイブに書き込めません"
        try:
            if not self._b.columns_of(conn, "backfill_jobs"):
                return False, "このIGのDBはさかのぼりに対応していません"
            cur = conn.execute(
                "SELECT status FROM backfill_jobs WHERE username=?",
                (handle,)).fetchone()
            if cur:
                return False, (f"@{handle} は既に登録済みです"
                               f"（状態: {cur['status']}）")
            conn.execute(
                "INSERT INTO backfill_jobs (username, status) VALUES (?, ?)",
                (handle, "queued"))
            conn.commit()
            return True, ""
        except Exception as e:
            return False, f"登録できませんでした: {type(e).__name__}: {e}"
        finally:
            conn.close()

    def owner_profile(self, conn, owner):
        acc = conn.execute(
            f"SELECT username, full_name, categories_json, profile_pic_local "
            f"FROM {self.schema}.accounts WHERE username = ?",
            (owner,)).fetchone()
        if not acc:
            return None
        return {"screen_name": self.id_prefix + owner,   # URL用（ig: 付き）
                "handle": owner,                        # 画面に出す名前
                "display_name": acc["full_name"] or owner,
                "categories": acc["categories_json"],
                "categories_list": json.loads(acc["categories_json"] or "[]"),
                "profile_image_url": acc["profile_pic_local"],
                "source": self.name}

    def owner_stats(self, conn, owner):
        S = self.schema
        st = dict(conn.execute(f"""
            SELECT COUNT(*) AS total, COALESCE(SUM(likes), 0) AS total_likes,
                   0 AS total_rts, MIN(date_utc) AS oldest,
                   MAX(date_utc) AS newest
            FROM {S}.posts WHERE owner_username = ?
        """, (owner,)).fetchone() or {})
        st["with_media"] = conn.execute(f"""
            SELECT COALESCE(SUM(CASE WHEN media_json IS NOT NULL
                                      AND media_json != '[]' THEN 1 ELSE 0 END), 0)
                   AS n
            FROM {S}.posts WHERE owner_username = ?
        """, (owner,)).fetchone()["n"]
        # is_video のような列は ig-ray 側の都合で有無が変わる。
        # 統計が1つ欠けるだけでページごと落とさない。
        try:
            st["with_video"] = conn.execute(
                f"SELECT COALESCE(SUM(is_video), 0) AS n FROM {S}.posts "
                "WHERE owner_username = ?", (owner,)).fetchone()["n"]
        except Exception:
            st["with_video"] = 0
        return st

    def bookmark_payload(self, ro, rw, post_id):
        """
        IG の投稿を X-Ray のブックマークにコピーする。

        画像は **X-Ray 側の永続領域に実体をコピーする。**
        ig-ray のキャッシュは向こうの保持期間で消えるので、参照だけ持つと
        「ブックマークしたのに画像が消える」になる。X 側がキャッシュから
        永続へ昇格させているのと同じ考え方。
        コピー先は X-Ray の持ち物なので、読み取り専用の前提は崩れない。

        **ig-ray 側には書かない。**
        """
        from cache_utils import IMAGES_DIR
        if not self.available(ro):
            return None, 0
        code = self._b.shortcode_of(post_id)
        S = self.schema
        row = ro.execute(
            f"SELECT p.shortcode, p.owner_username, p.caption, p.date_utc,"
            f" p.likes, p.comments, p.media_json, a.full_name,"
            f" a.categories_json, a.profile_pic_local "
            f"FROM {S}.posts p LEFT JOIN {S}.accounts a"
            f" ON p.owner_username = a.username WHERE p.shortcode = ?",
            (code,)).fetchone()
        if not row:
            return None, 0

        try:
            media = json.loads(row["media_json"] or "[]")
        except (TypeError, ValueError):
            media = []
        remotes = [m.get("image_url") or "" for m in media
                   if isinstance(m, dict)]

        by_index = {}
        for r in ro.execute(
            f"SELECT media_index, local_path FROM {S}.media_index "
            f"WHERE shortcode=?", (code,)
        ):
            if r["local_path"]:
                by_index[r["media_index"]] = r["local_path"]

        locals_out, copied = [], 0
        os.makedirs(IMAGES_DIR, exist_ok=True)
        for i, m in enumerate(media):
            idx = m.get("index", i) if isinstance(m, dict) else i
            src = self._b.local_file(by_index.get(idx, ""))
            if not src:
                locals_out.append(None)
                continue
            ext = os.path.splitext(src)[1] or ".jpg"
            name = f"ig_{code}_{idx}{ext}"
            dst = os.path.join(IMAGES_DIR, name)
            try:
                if not os.path.exists(dst):
                    shutil.copyfile(src, dst)
                    copied += 1
                locals_out.append(f"/images/{name}")
            except Exception as e:
                print(f"[!] IG画像のコピーに失敗 {src}: {type(e).__name__}: {e}")
                locals_out.append(None)

        return {
            "tweet_id": post_id,
            "screen_name": row["owner_username"],
            "display_name": row["full_name"] or row["owner_username"],
            "content": row["caption"],
            "created_at": row["date_utc"],
            "url": f"{self._b.POST_URL_PREFIX}{code}/",
            "media_json": json.dumps(remotes, ensure_ascii=False),
            "local_media_json": json.dumps(locals_out, ensure_ascii=False),
            "video_json": None,
            "categories": row["categories_json"],
            "profile_image_url": row["profile_pic_local"],
            "quoted_json": None,
        }, copied

    def post_media(self, ro, rw, post_id, indices=None):
        """
        ig-ray 側の実体を優先し、無ければ X-Ray のブックマークに
        コピーしてある実体を使う。向こうの保持期間で元が消えても
        投稿できるようにするため。
        """
        from cache_utils import IMAGES_DIR
        if self.available(ro):
            info = self._b.post_info(ro, post_id, indices)
            if info and info["paths"]:
                return (info["paths"], info["source_url"],
                        self.id_prefix + info["owner"])

        row = rw.execute(
            "SELECT url, screen_name, local_media_json FROM bookmarks "
            "WHERE tweet_id=?", (post_id,)).fetchone()
        if not row:
            return [], "", ""
        try:
            locals_ = json.loads(row["local_media_json"] or "[]")
        except (TypeError, ValueError):
            locals_ = []
        order = [i for i, p in enumerate(locals_) if p]
        if indices is not None:
            order = [i for i in indices if i in order]
        paths = []
        for i in order:
            fp = os.path.join(IMAGES_DIR, os.path.basename(locals_[i]))
            if os.path.exists(fp) and fp not in paths:
                paths.append(fp)
        return (paths, row["url"] or "",
                self.id_prefix + (row["screen_name"] or ""))

    # --- ミュート。ig-ray の accounts.is_muted を直接書くので向こうの画面とも揃う ---

    supports_mute = True

    def is_muted(self, conn, owner):
        if not self.available(conn):
            return False
        r = conn.execute(
            f"SELECT COALESCE(is_muted,0) AS m FROM {self.schema}.accounts "
            "WHERE username=?", (owner,)).fetchone()
        return bool(r["m"]) if r else False

    def set_mute(self, owner, muted, reason=None):
        return self._b.set_mute(owner, muted, reason)

    def muted_accounts(self, conn):
        return self._b.muted_accounts(conn)

    def normalize_owner(self, owner):
        """ig: が付いていても受ける。"""
        return self._b.shortcode_of(owner) or owner


class ThSource(Source):
    """
    Threads。th-data/threads.db を ATTACH して読む。

    投稿の中身（posts）と、誰のところに出たか（feed）が分かれている。
    画面の1行は feed の1行。リポストは X と同じ「RT @相手: 本文」の形に
    そろえるので、カードの見た目はそのまま使える。
    """

    name = "th"
    hide_until_used = True
    label = "TH"
    long_label = "Threads"

    # POST_COLUMNS の並びのまま、Threads 側の式を当てる。
    # 書き忘れると projection() が KeyError で落ちる（黙って欠けない）。
    EXPR = {
        "source": "'th'",
        "tweet_id": "CASE WHEN f.kind='repost' THEN 'th:' || f.target || '~'"
                    " || f.code ELSE 'th:' || f.code END",
        "screen_name": "f.target",
        "display_name": "COALESCE(NULLIF(g.display_name,''), NULLIF(g.full_name,''),"
                        " CASE WHEN f.kind<>'repost' THEN NULLIF(p.full_name,'') END,"
                        " f.target)",
        "content": "CASE WHEN f.kind='repost' THEN 'RT @' || p.username || ': '"
                   " || COALESCE(p.text,'') ELSE COALESCE(p.text,'') END",
        "created_at": "COALESCE(strftime('%Y-%m-%dT%H:%M:%S+00:00', f.at,"
                      " 'unixepoch'), f.first_seen)",
        "url": "p.url",
        "like_count": "COALESCE(p.like_count, 0)",
        "retweet_count": "COALESCE(p.repost_count, 0)",
        "reply_count": "COALESCE(p.reply_count, 0)",
        # 画像・動画・引用元は、ページが決まってから attach_media() が入れる
        "media_json": "p.media_json",
        "video_json": "NULL",
        "local_media_json": "NULL",
        "categories": "COALESCE(g.categories, '[]')",
        "profile_image_url": "CASE WHEN COALESCE(g.avatar,'')<>''"
                             " THEN '/media/th/' || g.avatar END",
        "reply_to_tweet_id": "CASE WHEN f.kind<>'repost' AND f.parent<>''"
                             " THEN 'th:' || f.parent END",
        "quoted_json": "NULL",
    }

    def __init__(self, bridge):
        self._b = bridge
        self.id_prefix = bridge.ID_PREFIX

    def projection(self):
        return ",\n           ".join(f"{self.EXPR[n]} AS {n}" for n in COLUMN_NAMES)

    def from_sql(self):
        s = self._b.SCHEMA
        # 自分への返信は「投稿」と「返信」の両方のタブに出る。1つにまとめる
        # （リポストは別もの。自分の投稿をリポストした行は両方出す）。
        return f"""FROM (
            SELECT target, code, MIN(kind) AS kind, parent, at, first_seen
            FROM {s}.feed WHERE kind IN ('post','self','reply') GROUP BY target, code
            UNION ALL
            SELECT target, code, kind, parent, at, first_seen
            FROM {s}.feed WHERE kind = 'repost'
        ) f JOIN {s}.posts p ON p.code = f.code
        LEFT JOIN {s}.targets g ON g.username = f.target"""

    def attach(self, conn):
        return self._b.attach(conn)

    def available(self, conn):
        return self._b.is_attached(conn)

    def configured(self):
        return self._b.configured()

    def problem(self):
        return self._b.LAST_ERROR

    def normalize_owner(self, owner):
        # 取得側は小文字で持っている
        return super().normalize_owner(str(owner or "")).lower()

    def owner_where(self):
        return "f.target = ?"

    def date_column(self):
        return self.EXPR["created_at"]

    def visibility_sql(self, conn):
        return "COALESCE(g.muted, 0) = 0", []

    def text_where(self, q):
        return "p.text LIKE ?", [f"%{q}%"]

    def filter_sql(self, conn, category="all", show_r18=False,
                   require_media=False):
        where, params = [self.visibility_sql(conn)[0]], []
        if category == "all":
            if not show_r18:
                where.append("COALESCE(g.categories,'') NOT LIKE '%\"R18\"%'")
        else:
            where.append("g.categories LIKE ?")
            params.append(f'%"{category}"%')
        if require_media:
            # 動画だけの投稿はギャラリーに出す画像が無い
            where.append("p.media_json LIKE '%\"type\": \"image\"%'")
        return " AND ".join(where), params

    def category_counts(self, conn):
        counts, total = {}, 0
        for r in conn.execute(
                f"SELECT g.categories AS cats, COUNT(*) AS cnt {self.from_sql()}"
                f" WHERE {self.visibility_sql(conn)[0]} GROUP BY g.categories"):
            total += r["cnt"]
            for c in _json_list(r["cats"]):
                counts[c] = counts.get(c, 0) + r["cnt"]
        return counts, total

    def attach_media(self, conn, rows):
        return self._b.fill(conn, rows) if self.available(conn) else rows

    def media_dirs(self):
        return [self._b.MEDIA_DIR] if self._b.MEDIA_DIR else []

    # --- 投稿主 ---

    def owner_profile(self, conn, owner):
        s = self._b.SCHEMA
        g = conn.execute(f"SELECT * FROM {s}.targets WHERE username=?",
                         (owner,)).fetchone()
        # 監視対象から外しても、保存済みの投稿は見られる
        if not g and not conn.execute(f"SELECT 1 FROM {s}.feed WHERE target=? LIMIT 1",
                                      (owner,)).fetchone():
            return None
        g = dict(g) if g else {}
        return {"screen_name": self.id_prefix + owner, "handle": owner,
                "display_name": g.get("display_name") or g.get("full_name") or owner,
                "categories": g.get("categories") or "[]",
                "categories_list": _json_list(g.get("categories")),
                "profile_image_url": self._b.local(g.get("avatar"))[0],
                "source": self.name}

    def owner_stats(self, conn, owner):
        return dict(conn.execute(f"""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN f.kind<>'repost' THEN p.like_count END), 0)
                       AS total_likes,
                   0 AS total_rts,
                   MIN({self.date_column()}) AS oldest,
                   MAX({self.date_column()}) AS newest,
                   COALESCE(SUM(p.media_json LIKE '%"type": "image"%'), 0) AS with_media,
                   COALESCE(SUM(p.media_json LIKE '%"type": "video"%'), 0) AS with_video
            {self.from_sql()} WHERE f.target = ?""", (owner,)).fetchone())

    # --- ブックマークと Tumblr ---

    def _one(self, conn, post_id):
        if not self.available(conn):
            return None
        who, code = self._b.split_id(post_id)
        where, params = (("f.kind='repost' AND f.target=? AND f.code=?", [who, code])
                         if who else ("f.kind<>'repost' AND f.code=?", [code]))
        rows = self.ordered_rows(conn, where, params, limit=1)
        return self._b.fill(conn, rows)[0] if rows else None

    def bookmark_payload(self, ro, rw, post_id):
        """画像は X-Ray 側へコピーする（th-data を消しても残るように）。"""
        from cache_utils import IMAGES_DIR
        d = self._one(ro, post_id)
        if not d:
            return None, 0
        code = self._b.split_id(post_id)[1]
        paths = self._b.media_of(self._b.posts(ro, [code])[code])[2]
        os.makedirs(IMAGES_DIR, exist_ok=True)
        locals_out, copied = [], 0
        for i, src in enumerate(paths):
            if not src:
                locals_out.append(None)
                continue
            name = f"th_{code}_{i}{os.path.splitext(src)[1] or '.jpg'}"
            dst = os.path.join(IMAGES_DIR, name)
            try:
                if not os.path.exists(dst):
                    shutil.copyfile(src, dst)
                    copied += 1
                locals_out.append(f"/images/{name}")
            except OSError as e:
                print(f"[!] Threads画像のコピーに失敗: {type(e).__name__}")
                locals_out.append(None)
        d["local_media_json"] = json.dumps(locals_out)
        keep = ("tweet_id", "screen_name", "display_name", "content", "created_at",
                "url", "media_json", "local_media_json", "video_json",
                "categories", "profile_image_url", "quoted_json")
        return {k: d[k] for k in keep}, copied

    def post_media(self, ro, rw, post_id, indices=None):
        from cache_utils import IMAGES_DIR
        d = self._one(ro, post_id)
        if d:
            code = self._b.split_id(post_id)[1]
            paths = self._b.media_of(self._b.posts(ro, [code])[code])[2]
        else:
            d = rw.execute("SELECT url, screen_name, local_media_json FROM bookmarks"
                           " WHERE tweet_id=?", (post_id,)).fetchone()
            if not d:
                return [], "", ""
            paths = [os.path.join(IMAGES_DIR, os.path.basename(p)) if p else None
                     for p in _json_list(d["local_media_json"])]
        order = range(len(paths)) if indices is None else indices
        out = [paths[i] for i in order
               if 0 <= i < len(paths) and paths[i] and os.path.exists(paths[i])]
        return (list(dict.fromkeys(out)), d["url"] or "",
                self.id_prefix + (d["screen_name"] or ""))

    # --- 監視対象の設定。取得側（th-targets）と同じ表を書く ---

    supports_mute = True
    supports_account_add = True
    supports_archive = True
    remove_effect = "archive"

    def _write(self, sql, params, missing="登録されていません"):
        """(ok, エラー文)。"""
        conn = self._b.write_conn()
        if conn is None:
            return False, "Threads のアーカイブに書き込めません"
        try:
            with conn:
                n = conn.execute(sql, params).rowcount
            return (True, "") if n else (False, missing)
        except sqlite3.Error as e:
            return False, f"変更できませんでした: {type(e).__name__}"
        finally:
            conn.close()

    def _accounts(self, conn, enabled):
        if not self.available(conn):
            return []
        s = self._b.SCHEMA
        return conn.execute(f"""
            SELECT g.*, (SELECT COUNT(*) FROM {s}.feed f WHERE f.target=g.username
                          AND f.kind<>'context') AS n
            FROM {s}.targets g WHERE g.enabled=? ORDER BY g.username""",
                            (enabled,)).fetchall()

    def _row(self, r):
        return {"handle": r["username"],
                "display_name": r["display_name"] or r["full_name"] or r["username"],
                "categories": _json_list(r["categories"]), "source": self.name}

    def list_accounts(self, conn):
        return [{**self._row(r), "muted": bool(r["muted"]), "last_at": r["last_ok"]}
                for r in self._accounts(conn, 1)]

    def archived_accounts(self, conn):
        # 自動で休みになった人もここに並ぶ。理由（note）も出す
        return [{**self._row(r), "archived_at": "", "posts": r["n"],
                 "note": r["note"]} for r in self._accounts(conn, 0)]

    def available_categories(self, conn):
        import seed_accounts
        _accounts, cats = seed_accounts._load_from_json()
        used = {c for on in (0, 1) for r in self._accounts(conn, on)
                for c in _json_list(r["categories"])}
        return sorted(set(cats) | used)

    def add_account(self, handle, display_name="", categories=()):
        handle = self.normalize_owner((handle or "").strip().lstrip("@"))
        if not re.fullmatch(r"[a-z0-9._]{1,30}", handle):
            return False, "ユーザー名は英数字と . _ で30文字までです"
        cats = json.dumps(list(categories or []), ensure_ascii=False)
        # 休みの人を足したら巡回に戻す。カテゴリは渡されたときだけ変える
        return self._write(
            "INSERT INTO targets (username, categories, added_at) VALUES (?,?,?)"
            " ON CONFLICT(username) DO UPDATE SET enabled=1, note='', missing=0,"
            " categories=CASE WHEN excluded.categories='[]' THEN categories"
            " ELSE excluded.categories END WHERE enabled=0",
            (handle, cats, datetime.now(timezone.utc).isoformat()),
            f"@{handle} は既に登録済みです")

    def update_account(self, handle, display_name=None, categories=None):
        if categories is None:
            return True, ""
        return self._write("UPDATE targets SET categories=? WHERE username=?",
                           (json.dumps(list(categories), ensure_ascii=False),
                            self.normalize_owner(handle)))

    def remove_account(self, handle):
        return self._write("UPDATE targets SET enabled=0, note='画面で停止'"
                           " WHERE username=? AND enabled=1",
                           (self.normalize_owner(handle),), "監視していません")

    def restore_account(self, handle):
        return self._write("UPDATE targets SET enabled=1, note='', missing=0"
                           " WHERE username=?", (self.normalize_owner(handle),))

    def is_muted(self, conn, owner):
        if not self.available(conn):
            return False
        r = conn.execute(f"SELECT muted FROM {self._b.SCHEMA}.targets"
                         " WHERE username=?", (owner,)).fetchone()
        return bool(r and r["muted"])

    def mute_refusal(self, conn, owner):
        r = conn.execute(f"SELECT 1 FROM {self._b.SCHEMA}.targets WHERE username=?",
                         (owner,)).fetchone()
        return None if r else "監視対象に登録されていないのでミュートできません"

    def set_mute(self, owner, muted, reason=None):
        return self._write(
            "UPDATE targets SET muted=?, muted_at=?, mute_reason=? WHERE username=?",
            (int(muted), datetime.now(timezone.utc).isoformat() if muted else None,
             reason if muted else None, owner))[0]

    def muted_accounts(self, conn):
        if not self.available(conn):
            return []
        return [dict(r) for r in conn.execute(
            "SELECT username, COALESCE(NULLIF(display_name,''), full_name) AS full_name,"
            " COALESCE(mute_reason,'') AS reason, COALESCE(muted_at,'') AS muted_at"
            f" FROM {self._b.SCHEMA}.targets WHERE muted=1 ORDER BY username")]


_JSON1 = {}


def _has_json1(conn):
    """この接続で json_extract が使えるか。一度だけ調べて覚える。"""
    key = id(conn)
    if key not in _JSON1:
        try:
            conn.execute("SELECT json_extract('{\"a\":1}', '$.a')")
            _JSON1[key] = True
        except sqlite3.Error:
            _JSON1[key] = False
        if len(_JSON1) > 64:
            _JSON1.clear()
    return _JSON1[key]


def _json_list(s):
    try:
        v = json.loads(s or "[]")
        return v if isinstance(v, list) else []
    except Exception:
        return []


# --- 登録 -------------------------------------------------------------
#
# ここに足したソースが、一覧・検索・カテゴリ件数に自動で乗る。
# web.py を触る必要は無い（dev/sources_check.py がそれを検査している）。

_REGISTRY = []


def register(source):
    """
    ソースを登録する。**同じ名前なら差し替える**（積み増さない）。

    最初は web.py の読み込み時に append していた。テストが環境変数を
    変えて web を再importするたびに同じソースが積まれ、8重に登録されて
    UNION ALL が8回重なり、同じ投稿が8件ずつ出た。
    足し算で持つと「何回読み込まれたか」に答えが依存する。
    """
    for i, s in enumerate(_REGISTRY):
        if s.name == source.name:
            _REGISTRY[i] = source
            return source
    _REGISTRY.append(source)
    return source


def reset():
    """登録を空にする（テスト用）。"""
    _REGISTRY.clear()


def all_sources():
    return tuple(_REGISTRY)


def names():
    """?source= で受け付ける値。"all" は全ソースの混合。"""
    return ("all",) + tuple(s.name for s in _REGISTRY)


def by_name(name):
    for s in _REGISTRY:
        if s.name == name:
            return s
    return None


def name_for_id(post_id, default="x"):
    """投稿IDから出自名。分からなければ default。"""
    s = for_id(post_id)
    return s.name if s else default


def for_id(post_id):
    """
    投稿IDからソースを決める。接頭辞を持つソースを先に見る。
    X は接頭辞が無いので、最後の受け皿になる。
    """
    for s in _REGISTRY:
        if s.id_prefix and s.owns(post_id):
            return s
    for s in _REGISTRY:
        if not s.id_prefix and s.owns(post_id):
            return s
    return None


def active(conn, selected="all"):
    """
    このリクエストで実際に読むソース。

    selected が1つのソース名ならそれだけ（読めなければ空）。
    "all" なら読めるソース全部。
    """
    if selected and selected != "all":
        s = by_name(selected)
        return (s,) if s and s.available(conn) else ()
    return tuple(s for s in _REGISTRY if s.available(conn))


def union_timeline_sql(conn, sources, category="all", show_r18=False,
                       require_media=False):
    """
    複数ソースを時系列に混ぜる SQL。

    UNION の ORDER BY には式を書けない（SQLiteは結果列の名前か番号しか
    受け付けない）。外側のSELECTで包んでから並べ替える。
    """
    if not sources:
        return None, []
    parts, params = [], []
    for s in sources:
        sql, p = s.timeline_sql(conn, category, show_r18, require_media)
        parts.append(f"SELECT {TL_COLUMNS} FROM ( {sql} )")
        params += p
    body = "\n            UNION ALL\n            ".join(parts)
    return f"""
        SELECT * FROM (
            {body}
        )
        ORDER BY {TL_ORDER} DESC
        LIMIT ? OFFSET ?
    """, params


def attach_all(conn):
    """
    読み取り用コネクションに、登録されている出自を全部繋ぐ。
    繋げた出自の名前を返す。

    どれかが失敗しても他は繋ぐ。片方の都合で画面全体を落とさない。
    """
    ok = []
    for s in _REGISTRY:
        try:
            if s.attach(conn):
                ok.append(s.name)
        except Exception as e:
            print(f"[!] {s.name} に接続できません: {type(e).__name__}: {e}")
    return ok


def attach_media_all(conn, rows):
    """行の出自ごとに、そのソースのローカル画像解決を通す。"""
    for s in _REGISTRY:
        try:
            rows = s.attach_media(conn, rows)
        except Exception as e:
            print(f"[!] {s.name} のメディア解決に失敗: {type(e).__name__}: {e}")
    return rows


def category_counts_all(conn, categories_list, selected="all"):
    """カテゴリ別件数。読めるソースぶんを足し合わせる。"""
    counts = {c: 0 for c in categories_list}
    total = 0
    for s in active(conn, selected):
        got, n = s.category_counts(conn)
        total += n
        for c, v in got.items():
            if c in counts:
                counts[c] += v
    return counts, total


# 既定の登録。web.py ではなくここでやる。
# 読み込み側で register() を呼ぶ形にしていたら、テストが web を
# 再importするたびに積み増さった（上の register() の注記参照）。
register(XSource())
register(IgSource(ig_bridge))
register(ThSource(th_bridge))
