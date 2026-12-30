"""
Threads / 定期巡回。**ログインは使わない。**

各タブの新しい数件だけを見る。過去の投稿は backfill.py（要ログイン）の仕事。
"""

import os
import random
import signal
import sys
import time

import client
import common
import store
import th_scraper

GIVE_UP = 3             # この回数続けて見つからなければ休みにする
MIN_INTERVAL = 3600


def interval():
    try:
        v = int(os.environ.get("TH_INTERVAL", "") or 10800)
    except ValueError:
        v = 10800
    return max(MIN_INTERVAL, v)


def run_once():
    """1周。戻り値は (うまくいった人数, 対象の人数)。"""
    with common.ready(wait=True) as (cl, conn):
        names = [r[0] for r in conn.execute(
            "SELECT username FROM targets WHERE enabled=1 AND muted=0")]
        if not names:
            print("[!] 監視対象がありません（th-targets add か th-import-ig で登録）")
            return 0, 0
        random.shuffle(names)       # 途中で止まったとき、同じ人ばかり後回しにしない
        ok, missing = 0, []
        for u in names:
            res = th_scraper.scrape(cl, conn, u, list(client.TABS),
                                    media=common.media_mode())
            if res["ok"]:
                ok += 1
                with conn:
                    conn.execute(
                        "UPDATE targets SET last_ok=?, missing=0, last_error=?,"
                        " full_name=COALESCE(NULLIF(?, ''), full_name)"
                        " WHERE username=?",
                        (store.now(), res["error"],
                         (res["user"] or {}).get("full_name", ""), u))
                if common.media_mode() != "none":
                    store.save_avatar(conn, u)
            else:
                with conn:
                    conn.execute("UPDATE targets SET last_error=? WHERE username=?",
                                 (res["error"], u))
                if res["missing"]:
                    missing.append(u)
        give_up(conn, missing, ok)
        store.prune_log(conn)
        store.log(conn, None, None, "ok" if ok else "error",
                  f"{ok}/{len(names)}人", ok, 0)
        print(f"\n[*] 1周終わり: {ok}/{len(names)}人（通信 {cl.requests}回）", flush=True)
        return ok, len(names)


def give_up(conn, missing, ok):
    """
    見られない人（Threads に無い・非公開）を休みにする。次の2つは守る。

      ・同じ周で誰か1人でも取れていること。全滅は相手側の変更か故障で、
        ここで数えると**全員を休みにしてしまう**
      ・一度でも取れたことのある人は休みにしない（一時的に消えただけかもしれない）
    """
    if not ok:
        return
    with conn:
        for u in missing:
            conn.execute("UPDATE targets SET missing=missing+1 WHERE username=?"
                         " AND last_ok IS NULL", (u,))
        for r in conn.execute("SELECT username, last_error FROM targets"
                              " WHERE enabled=1 AND"
                              " missing>=?", (GIVE_UP,)).fetchall():
            conn.execute("UPDATE targets SET enabled=0, note=? WHERE username=?",
                         ("自動で休止: " + ("非公開" if "非公開" in (r[1] or "")
                                       else "Threads に見つからない"), r[0]))
            print(f"[*] @{r[0]} は見られないので休みにしました")


def wait_left(conn):
    """
    次まで何秒か。**前回の時刻を DB で覚える。** コンテナの再起動や
    作り直しのたびに1周走ると、短い間隔で叩くことになるため。
    """
    last = float(store.get_meta(conn, "last_run", "0"))
    return max(0, last + interval() - time.time(), store.resting(conn, False))


def note(msg):
    """周ごと失敗したことを記録に残す。ログを見ないと分からない、を避ける。"""
    try:
        conn = store.connect()
        store.log(conn, None, None, "error", msg)
        conn.close()
    except Exception as e:
        print(f"[!] 記録に失敗: {type(e).__name__}", flush=True)


def main():
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    print(f"Threads巡回: {interval() / 3600:.1f}時間ごと・ログインなし・"
          f"メディア {common.media_mode()}", flush=True)
    while True:
        conn = store.connect()
        left = wait_left(conn)
        if left:
            conn.close()
            time.sleep(min(left + random.uniform(0, 600), 6 * 3600))
            continue
        store.set_meta(conn, "last_run", time.time())
        conn.close()
        print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---", flush=True)
        try:
            run_once()
        except client.Stop as e:
            common.stopped(e)
            note(str(e))
        except common.Refuse as e:
            print(f"[!] {e}", flush=True)
            note(str(e))
        except Exception as e:      # 1周の失敗で常駐を落とさない
            print(f"[!] 失敗しました: {type(e).__name__}: {e}", flush=True)
            note(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
