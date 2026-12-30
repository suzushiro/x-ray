"""
Threads / 受け取った JSON を読む。**通信はしない**（検査しやすくするため）。

画面の HTML にも、裏の GraphQL の応答にも、投稿は同じ形で入っている。

    thread_items: [ {post: {...}}, {post: {...}} ]     … ひと続きの投稿

入れ物の階層は Threads 側の都合でよく変わるので、道順は決め打ちせず
`thread_items` という名前を探して拾う。
"""

import json
import re

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SCRIPT = re.compile(
    r'<script\b[^>]*type="application/json"[^>]*>(.*?)</script>', re.S)


def walk(node):
    """入れ子を全部たどって dict を順に返す（再帰の深さ制限に当たらない形）。"""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def blobs(html):
    out = []
    for raw in _SCRIPT.findall(html):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def tokens(html):
    def m(pat):
        r = re.search(pat, html)
        return r.group(1) if r else ""
    return {"lsd": m(r'\["LSD",\[\],\{"token":"([^"]+)"'),
            "dtsg": m(r'\["DTSGInitialData",\[\],\{"token":"([^"]+)"'),
            "rev": m(r'"server_revision":(\d+)')}


def queries(data):
    """ページが使っている問い合わせ。{名前: (doc_id, variables)}"""
    out = {}
    for d in walk(data):
        name, qid = d.get("queryName"), d.get("queryID")
        if name and qid and str(qid).isdigit():
            out.setdefault(name, (str(qid), d.get("variables") or {}))
    return out


def groups(data):
    """投稿のかたまり（1つのスレッド）の一覧。"""
    out = []
    for d in walk(data):
        items = d.get("thread_items")
        if isinstance(items, list):
            g = [i["post"] for i in items
                 if isinstance(i, dict) and isinstance(i.get("post"), dict)]
            if g:
                out.append(g)
    return out


def timeline(data):
    """
    タブの一覧そのもの（mediaData）。戻り値は (件数, 続きの印) か None。
    続きの印が空文字なら、そこで終わり。None なら**終わりかどうか分からない**
    （印が欠けている）。終わりと決めつけると、途中なのに完了になる。

    「0件」と「読めなかった」を分けるのに使う。リポストを一度もしない人の
    タブは本当に空で、それを毎回エラーにすると本物の故障が埋もれる。
    """
    for d in walk(data):
        m = d.get("mediaData")
        if isinstance(m, dict) and isinstance(m.get("edges"), list):
            pi = m.get("page_info") or {}
            cur = None
            if pi.get("has_next_page") is False:
                cur = ""
            elif pi.get("has_next_page") and pi.get("end_cursor"):
                cur = str(pi["end_cursor"])
            return len(m["edges"]), cur
    return None


def profile(data, username):
    want = username.lower()
    for d in walk(data):
        if (str(d.get("username") or "").lower() == want and d.get("pk")
                and ("follower_count" in d or "text_post_app_is_private" in d
                     or "biography" in d)):
            return {"pk": str(d["pk"]), "username": d["username"],
                    "full_name": d.get("full_name") or "",
                    "private": bool(d.get("text_post_app_is_private"))}
    return None


def _info(p):
    return p.get("text_post_app_info") or {}


def _share(p):
    return _info(p).get("share_info") or {}


def _best(cands):
    """一番大きい画像。並び順は当てにしない。"""
    ok = [c for c in cands or [] if isinstance(c, dict) and c.get("url")]
    return max(ok, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0),
               default=None)


def _media(p):
    out = []
    for m in p.get("carousel_media") or [p]:
        img = _best((m.get("image_versions2") or {}).get("candidates"))
        vids = [v for v in m.get("video_versions") or [] if v.get("url")]
        if vids:
            v = max(vids, key=lambda x: x.get("width") or 0)
            out.append({"type": "video", "url": v["url"],
                        "thumb": img["url"] if img else ""})
        elif img:
            out.append({"type": "image", "url": img["url"],
                        "width": img.get("width"), "height": img.get("height")})
    return out


def post(p):
    """投稿1件 → 保存する形。code / 投稿者が無いものは None（消えた投稿など）。"""
    user = p.get("user") or {}
    code, username = str(p.get("code") or ""), str(user.get("username") or "")
    if not CODE_RE.match(code) or not USERNAME_RE.match(username):
        return None
    info = _info(p)
    rep = info.get("reply_to_author") or {}
    quoted = _share(p).get("quoted_post") or {}
    return {
        "code": code, "pk": str(p.get("pk") or ""),
        "username": username, "user_pk": str(user.get("pk") or ""),
        "full_name": user.get("full_name") or "",
        "avatar_url": user.get("profile_pic_url") or "",
        "text": (p.get("caption") or {}).get("text") or "",
        "posted_at": int(p.get("taken_at") or 0) or None,
        "url": f"https://www.threads.com/@{username}/post/{code}",
        "like_count": p.get("like_count") or 0,
        "reply_count": info.get("direct_reply_count") or 0,
        "repost_count": info.get("repost_count") or 0,
        "quote_count": info.get("quote_count") or 0,
        "reply_to": rep.get("username") or "",
        "is_reply": bool(info.get("is_reply") or rep),
        "quote_code": str(quoted.get("code") or ""),
        "media": _media(p),
        "raw": p,
    }


def feed(thread_groups, username, user_pk=""):
    """
    かたまりの一覧 → (監視対象のフィード, 保存すべき投稿, 無関係だった数)

    kind の意味:
      post    … 本人の投稿            self … 本人のスレッドの続き
      reply   … 本人が他の人に返した   repost … 本人がリポストした（中身は他人の投稿）
      context … 返信先など、文脈として付いてきた他人の投稿
    引用元は投稿の側（quote_code）に持つ。中身は「保存すべき投稿」に入れる。

    **本人が1つも出てこないかたまりは捨てる。** ログイン中のページには
    「おすすめ」など監視対象と関係ない投稿も入りうるため。
    """
    want = username.lower()
    items, posts, unrelated = [], {}, 0

    def mine(p):
        u = p.get("user") or {}
        if user_pk and u.get("pk"):
            return str(u["pk"]) == user_pk      # 改名しても追える
        return str(u.get("username") or "").lower() == want

    def keep(p):
        n = post(p)
        if n:
            posts.setdefault(n["code"], n)
            q = _share(p).get("quoted_post")
            if isinstance(q, dict):
                nq = post(q)
                if nq:
                    posts.setdefault(nq["code"], nq)
        return n

    for g in thread_groups:
        if not any(mine(p) for p in g):
            unrelated += 1
            continue
        head, prev = "", None
        for pos, p in enumerate(g):
            inner = _share(p).get("reposted_post")
            if isinstance(inner, dict):
                if mine(p):
                    n = keep(inner)
                    if n:
                        items.append({"kind": "repost", "code": n["code"],
                                      "thread": n["code"], "pos": 0, "parent": "",
                                      "at": int(p.get("taken_at") or 0) or None})
                continue
            n = keep(p)
            if not n:
                prev = None         # 消えた投稿をまたいで親子にしない
                continue
            head = head or n["code"]
            if not mine(p):
                kind = "context"
            elif prev is not None and mine(prev):
                kind = "self"
            elif n["is_reply"] and n["reply_to"].lower() == n["username"].lower():
                kind = "self"
            elif n["is_reply"] or prev is not None:
                kind = "reply"
            else:
                kind = "post"
            items.append({"kind": kind, "code": n["code"], "thread": head,
                          "pos": pos, "at": n["posted_at"],
                          "parent": str((prev or {}).get("code") or "")})
            prev = p
    return items, posts, unrelated
