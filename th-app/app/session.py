"""
Threads / ログインセッションの出し入れ。

`sessionid` は**パスワードなしでログインできる値**。ファイルは 600、
画面とログには値を出さない。控えも作らない。
"""

import json
import os

DATA = os.environ.get("TH_DATA", "/data")
COOKIES_TXT = os.path.join(DATA, "cookies.txt")
SESSION_FILE = os.path.join(DATA, "session.json")

DOMAINS = ("threads.com", "threads.net")
# 持ち歩くのはこれだけ。広告・計測用のクッキーは要らない
NAMES = ("sessionid", "csrftoken", "ds_user_id", "mid", "ig_did", "rur",
         "dpr", "wd")


def _host_is(domain, base):
    d = domain.lstrip(".").lower()
    return d == base or d.endswith("." + base)


def parse_cookies_txt(text):
    """
    Netscape 形式から Threads のクッキーを抜く。戻り値は (dict, 見つけたドメイン)。

    **Instagram のクッキーは使わない。** 同じアカウントでもログインは別で、
    流用すると Threads 側には出所の怪しいセッションに見える。
    """
    found, seen = {d: {} for d in DOMAINS}, set()
    for line in text.splitlines():
        # HttpOnly のクッキーは行頭に印が付く。sessionid がまさにそれなので、
        # コメントと一緒に捨てると「sessionid が無い」になる
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, name, value = parts[0], parts[5], parts[6].strip()
        seen.add(domain.lstrip("."))
        for base in DOMAINS:
            if _host_is(domain, base) and name in NAMES and value:
                found[base][name] = value
    for base in DOMAINS:                # threads.com を優先。混ぜない
        if found[base].get("sessionid"):
            return found[base], seen
    return {}, seen


def save(cookies, path=None):
    path = path or SESSION_FILE
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cookies, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load(path=None):
    try:
        with open(path or SESSION_FILE) as f:
            c = json.load(f)
        return c if c.get("sessionid") else None
    except FileNotFoundError:
        return None


def main():
    if not os.path.exists(COOKIES_TXT):
        print("[!] th-data/cookies.txt がありません。")
        print("    threads.com にログインしたブラウザから Netscape 形式で書き出して、")
        print("    この名前で置いてください（手順は docs/threads.md）。")
        return 1
    with open(COOKIES_TXT, encoding="utf-8-sig") as f:
        cookies, seen = parse_cookies_txt(f.read())
    if not cookies:
        print("[!] Threads の sessionid が見つかりません。")
        if any(_host_is(d, "instagram.com") for d in seen):
            print("    Instagram のクッキーは入っていますが、それは使えません。")
            print("    **threads.com を開いてログインした状態**で書き出してください。")
        return 1
    save(cookies)
    import store
    conn = store.connect()
    store.clear_rest(conn, "login")     # 新しいログインなので、休みは終わり
    conn.close()
    print(f"[+] 取り込みました: {', '.join(sorted(cookies))}（値は表示しません）")
    print("    元の th-data/cookies.txt はもう要らないので消してください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
