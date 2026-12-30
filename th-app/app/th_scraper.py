"""
Threads / 1人ずつ手で取る。取れ方を調べるときにも使う。**既定はログインなし。**

  docker compose run --rm th-scrape ユーザー名 --diag     # 保存せず様子を見る
  docker compose run --rm th-scrape ユーザー名 --media    # 画像と動画も保存
  docker compose run --rm th-scrape ユーザー名 --login    # ログインして見る
"""

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import client
import common
import parse
import store

MAX_TARGETS = 5         # テスト版の歯止め
JST = timezone(timedelta(hours=9))
LABEL = {"post": "投稿", "self": "続き", "reply": "返信", "repost": "リポスト",
         "context": "（返信先）"}


def show(items, posts):
    for i in items:
        p = posts[i["code"]]
        at = (datetime.fromtimestamp(i["at"], JST).strftime("%m/%d %H:%M")
              if i["at"] else "--/-- --:--")
        text = " ".join(p["text"].split())
        text = text[:36] + ("…" if len(text) > 36 else "")
        extra = "".join(f" [{k}{n}]" for k, n in Counter(
            {"image": "画像", "video": "動画"}[m["type"]] for m in p["media"]).items())
        if p["quote_code"]:
            extra += " [引用]"
        who = f"@{p['username']}: " if i["kind"] in ("repost", "context") else ""
        print(f"    {at} {LABEL[i['kind']]:　<5}{who}{text}{extra}")


def scrape(cl, conn, target, tabs, diag=False, media="none"):
    """
    1アカウント分。Stop は呼び出し側まで上げる。戻り値:
      ok … 取れたタブの数 / bad … 失敗したタブの数 / error … 最後の失敗
      missing … 見られない（Threads に無い・非公開）。残りのタブは見に行かない
      user … プロフィール（取れたとき）
    """
    print(f"\n== @{target} ==", flush=True)
    user = None
    res = {"ok": 0, "bad": 0, "error": "", "missing": False, "user": None}
    for tab in tabs:
        try:
            r = cl.tab(target, tab, user)
            user = res["user"] = r["user"]
            items, posts, other = parse.feed(r["groups"], target,
                                             (user or {}).get("pk", ""))
            mine = [i for i in items if i["kind"] != "context"]
            if diag:
                print(f"  [{tab}] 経路: {r['via']} / "
                      f"{json.dumps(r['diag'], ensure_ascii=False)}")
                print(f"    本人分: {dict(Counter(LABEL[i['kind']] for i in mine))}"
                      f" / 無関係で捨てたかたまり: {other}")
                show(items, posts)
                res["ok"] += 1
                continue
            if user and user["private"] and not mine:
                res["missing"] = True
                raise client.ThreadsError("非公開アカウントです（フォローしていないと見えません）")
            if not user:
                res["missing"] = True
                raise client.ThreadsError("プロフィールが見つかりません（"
                                          + json.dumps(r["diag"], ensure_ascii=False)
                                          + "）")
            empty = bool(r["timeline"]) and r["timeline"][0] == 0
            if not mine and not empty and r["via"] == "page":
                # **0件を成功扱いしない。** 画面の形が変わっても同じ見た目になる
                raise client.ThreadsError(
                    "投稿が読めませんでした（" + json.dumps(
                        r["diag"], ensure_ascii=False) + "）")
            new = store.save(conn, target, items, posts)
            store.log(conn, target, tab, "ok", r["via"], len(mine), new)
            print(f"  [+] {tab}: {len(mine)}件（新規 {new}件）")
            res["ok"] += 1
            show(items, posts)
            if media != "none" and posts:
                ok, ng = store.save_media(conn, list(posts), videos=media == "all")
                print(f"    メディア: {ok}件保存" + (f" / {ng}件失敗" if ng else ""))
        except client.ThreadsError as e:
            if not diag:
                store.log(conn, target, tab, "error", str(e))
            print(f"  [!] {tab}: {e}")
            if isinstance(e, client.Stop):
                raise
            res["bad"] += 1
            res["error"] = f"{tab}: {e}"[:300]
            if isinstance(e, (client.NotFound, client.Hidden)):
                res["missing"] = True
            if res["missing"]:
                break           # 居ない人の残りのタブは見に行かない
    return res


def run(a):
    targets = [t.lstrip("@") for t in a.targets]
    wrong = [t for t in targets if not parse.USERNAME_RE.match(t)]
    if wrong:
        print(f"[!] ユーザー名の形ではありません: {', '.join(wrong)}")
        return 2
    if len(targets) > MAX_TARGETS:
        print(f"[!] テスト版は一度に{MAX_TARGETS}人までです")
        return 2
    tabs = a.tabs.split(",")
    if set(tabs) - set(client.TABS):
        print(f"[!] --tabs は {','.join(client.TABS)} から選んでください")
        return 2

    try:
        with common.ready(login=a.login) as (cl, conn):
            print("[*] " + ("ログインあり" if a.login else "ログインなし")
                  + ("・診断のみ（保存しません）" if a.diag else ""))
            bad = sum(scrape(cl, conn, t, tabs, a.diag,
                             "all" if a.media else "none")["bad"] for t in targets)
            print(f"\n[*] 終わり（通信 {cl.requests}回"
                  + (f" / 失敗 {bad}件" if bad else "") + "）")
            return 1 if bad else 0
    except client.Stop as e:
        common.stopped(e)
    except common.Refuse as e:
        print(f"[!] {e}")
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Threads の取得テスト")
    ap.add_argument("targets", nargs="+", metavar="ユーザー名")
    ap.add_argument("--login", action="store_true", help="ログインして見る")
    ap.add_argument("--anon", action="store_true", help=argparse.SUPPRESS)  # b2 までの名残
    ap.add_argument("--diag", action="store_true", help="保存せず、取れ方だけ出す")
    ap.add_argument("--media", action="store_true", help="画像と動画も保存する")
    ap.add_argument("--tabs", default="threads,replies,reposts")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
