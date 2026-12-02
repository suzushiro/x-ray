"""
指定のアカウントが指定のワードを投稿したら、n8n に知らせる（v68）。

    X-Ray（取得）→ n8n（Webhook）→ Discord

**Discordへは直接送らない。** 宛先や文面の組み立ては n8n 側の仕事で、
ここは「条件に当たった」ことと材料を渡すだけ。そのぶん、Discord以外
（メールでもLINEでも）へ流したくなっても X-Ray は触らずに済む。

設計で気をつけたこと:

  - **同じ投稿で二度鳴らさない。** 取得は15分おきに回り、いいね数の
    更新で同じ行に何度も触る。送信前に記録を作り、作れなかったら
    送らない（UNIQUE制約で弾く）。
  - **古い投稿で鳴らさない。** ルールを足した瞬間に過去ぶんが
    まとめて飛ぶと通知が信用されなくなる。ルール作成時刻より後の
    投稿だけを見る。
  - **通知で取得を止めない。** n8n が落ちていても巡回は続ける。
    例外はここで止めて、記録に残すだけにする。
"""
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timezone

# 送信のタイムアウト（秒）。n8n が応答しなくても巡回を待たせない
TIMEOUT_SEC = float(os.environ.get("NOTIFY_TIMEOUT_SEC", "10"))
# 本文をDiscordへ載せるときの長さ。長文がそのまま流れると読めない
BODY_LIMIT = int(os.environ.get("NOTIFY_BODY_LIMIT", "140"))
USER_AGENT = "x-ray-notify/1"

# 全角のカンマ・読点でも区切れるようにする（日本語で書くとこちらが自然）
_SPLIT = re.compile(r"[,、，]")


def split_keywords(raw):
    """カンマ区切りのワードを配列にする。空は落とす。"""
    return [w.strip() for w in _SPLIT.split(raw or "") if w.strip()]


def matched_keywords(content, keywords):
    """
    当たったワードを返す。**どれか1つ当たればよい**（OR）。

    大文字小文字は区別しない。ワードが空のルールは「そのアカウントの
    投稿すべて」の意味になる（画面にもそう出す）。
    """
    if not keywords:
        return []          # 空＝全部当たり。呼ぶ側が区別する
    low = (content or "").lower()
    return [w for w in keywords if w.lower() in low]


def rule_hits(content, keywords, match_all=False):
    """
    このルールが鳴るか。鳴るなら当たったワード、鳴らないなら **None**。

    空配列（ワード無しのルール＝全投稿が対象）と「当たらなかった」を
    取り違えないよう、鳴らないときは None を返す。

    `match_all` は「**全部含むときだけ**」（AND）。既定は OR。
    「です」のような短い語を混ぜると OR では丁寧語の投稿すべてに
    当たるので、絞りたいときに選ぶ。
    """
    if not keywords:
        return []                      # ワード無し＝全投稿が対象
    hits = matched_keywords(content, keywords)
    if not hits:
        return None
    if match_all and len(hits) < len(keywords):
        return None                    # 1語でも欠けたら鳴らさない
    return hits


def is_retweet(content):
    """通常リポストか。本文が `RT @name:` で始まる。"""
    return bool(re.match(r"^RT @[A-Za-z0-9_]{1,15}:", content or ""))


def build_message(rule, post, matched):
    """
    Discordにそのまま流せる形。固定文＋本文＋リンク。

    n8n 側で組み直したいときのために、材料は別フィールドでも渡す。
    """
    parts = []
    if rule.get("message"):
        parts.append(rule["message"])
    body = (post.get("content") or "").strip()
    if body:
        if len(body) > BODY_LIMIT:
            body = body[:BODY_LIMIT].rstrip() + "…"
        parts.append(body)
    if post.get("url"):
        parts.append(post["url"])
    return "\n".join(parts)


def load_rules(conn, screen_name=None):
    """有効なルール。アカウント名の大文字小文字は区別しない。"""
    sql = "SELECT * FROM notify_rules WHERE enabled = 1"
    args = []
    if screen_name:
        sql += " AND LOWER(screen_name) = LOWER(?)"
        args.append(screen_name)
    try:
        rows = conn.execute(sql + " ORDER BY id", args).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for r in rows:
        d = dict(r)
        d["keywords"] = split_keywords(d.get("keywords"))
        out.append(d)
    return out


def _claim(conn, rule_id, tweet_id, matched=""):
    """
    送る権利を取る。**先に記録を作ってから送る。**

    逆にすると、送った直後に落ちたとき記録が残らず、次の巡回で
    もう一度鳴る。UNIQUE に弾かれたら、誰かがもう送っている。

    `matched` は**なぜ鳴ったか**。これが残っていないと、
    「ワードと関係なく飛んでいる」を確かめる手段が無い（v70で追加）。
    """
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO notify_log"
            " (rule_id, tweet_id, status, matched, sent_at)"
            " VALUES (?,?,'sending',?,?)",
            (rule_id, tweet_id, matched,
             datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return cur.rowcount > 0
    except sqlite3.OperationalError:
        # matched 列がまだ無い古いDB。通知そのものは止めない
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO notify_log"
                " (rule_id, tweet_id, status, sent_at) VALUES (?,?,'sending',?)",
                (rule_id, tweet_id, datetime.now(timezone.utc).isoformat()))
            conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error:
            return False
    except sqlite3.Error:
        return False


def _finish(conn, rule_id, tweet_id, status, detail=""):
    try:
        conn.execute(
            "UPDATE notify_log SET status=?, detail=?, sent_at=?"
            " WHERE rule_id=? AND tweet_id=?",
            (status, detail[:300], datetime.now(timezone.utc).isoformat(),
             rule_id, tweet_id))
        if status == "ok":
            conn.execute(
                "UPDATE notify_rules SET last_fired_at=?,"
                " fire_count = COALESCE(fire_count, 0) + 1 WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), rule_id))
        conn.commit()
    except sqlite3.Error:
        pass


# 取得用のプロキシを通さないための開き口。
#
# worker には HTTP_PROXY / HTTPS_PROXY が入っている。X の取得だけを
# 専用回線から出すためのもので、**n8n は身内の宛先なので通す理由が無い**。
# 既定の urlopen は環境変数を見にいくので、LAN内の n8n（192.168.x.x など）
# まで取得用プロキシへ投げてしまい、届かない。
# NO_PROXY は localhost と 127.0.0.1 しか見ていないので、これに頼れない。
#
# どうしてもプロキシ経由で出したいときのために NOTIFY_PROXY を見る。
def _opener():
    proxy = os.environ.get("NOTIFY_PROXY", "").strip()
    handler = urllib.request.ProxyHandler(
        {"http": proxy, "https": proxy} if proxy else {})
    return urllib.request.build_opener(handler)


def post_json(url, payload, timeout=None):
    """
    JSONをPOSTする。(ok, 詳細)。

    **requests は入れない。** worker のイメージを増やしたくないので
    標準ライブラリだけで済ませる。
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8",
                 "User-Agent": USER_AGENT})
    try:
        with _opener().open(req, timeout=timeout or TIMEOUT_SEC) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, f"{type(e.reason).__name__ if e.reason else 'URLError'}: {e.reason}"
    except Exception as e:                      # タイムアウト等
        return False, f"{type(e).__name__}: {e}"


def payload_for(rule, post, matched, version=""):
    """n8n へ渡す中身。"""
    return {
        # そのまま Discord に流せる完成形
        "message": build_message(rule, post, matched),
        # 組み直したいとき用の材料
        "text": rule.get("message") or "",
        "rule": {
            "id": rule.get("id"),
            "screen_name": rule.get("screen_name"),
            "keywords": rule.get("keywords") or [],
            # どの当たり方で鳴ったか。n8n 側で文面を変えたいとき用
            "match": "all" if rule.get("match_all") else "any",
            "matched": matched,
        },
        "post": post,
        "source": "x-ray",
        "version": version or os.environ.get("APP_VERSION", ""),
    }


def process(conn, screen_name, posts, version="", sender=None):
    """
    取り込んだばかりの投稿を見て、当たったら送る。

    `posts` は辞書の配列（tweet_id / content / url / created_at / …）。
    **新しく保存できたものだけ**を渡すこと。更新しただけの行を渡すと、
    いいね数が動くたびに鳴る。

    戻り値: 送れた件数。
    """
    rules = load_rules(conn, screen_name)
    if not rules or not posts:
        return 0
    send = sender or post_json
    sent = 0
    for rule in rules:
        born = rule.get("created_at") or ""
        for post in posts:
            content = post.get("content") or ""
            if rule.get("skip_rt") and is_retweet(content):
                continue
            # ルールより前の投稿では鳴らさない。足した瞬間に
            # 過去ぶんがまとめて飛ぶと、通知が信用されなくなる
            if born and (post.get("created_at") or "") < born:
                continue
            hits = rule_hits(content, rule["keywords"],
                             match_all=bool(rule.get("match_all")))
            if hits is None:
                continue
            tid = str(post.get("tweet_id") or "")
            # 何に当たったのかを残す。ワード無しのルールは「全投稿」
            why = "/".join(hits) if hits else "全投稿"
            if not tid or not _claim(conn, rule["id"], tid, why):
                continue
            url = (rule.get("webhook_url") or "").strip()
            if not url:
                _finish(conn, rule["id"], tid, "error", "Webhook URLが空")
                continue
            ok, detail = send(url, payload_for(rule, post, hits, version))
            _finish(conn, rule["id"], tid, "ok" if ok else "error", detail)
            if ok:
                sent += 1
    return sent


def recent(conn, limit=20):
    """直近の送信結果。状態画面に出す。"""
    try:
        return [dict(r) for r in conn.execute("""
            SELECT l.sent_at, l.status, l.detail, l.tweet_id,
                   COALESCE(l.matched, '') AS matched,
                   r.screen_name, r.message
            FROM notify_log l LEFT JOIN notify_rules r ON r.id = l.rule_id
            ORDER BY l.sent_at DESC LIMIT ?""", (limit,))]
    except sqlite3.OperationalError:
        # matched 列がまだ無い古いDB
        try:
            return [dict(r, matched="") for r in conn.execute("""
                SELECT l.sent_at, l.status, l.detail, l.tweet_id,
                       r.screen_name, r.message
                FROM notify_log l LEFT JOIN notify_rules r ON r.id = l.rule_id
                ORDER BY l.sent_at DESC LIMIT ?""", (limit,))]
        except sqlite3.Error:
            return []
    except sqlite3.Error:
        return []
