"""Threads / 取得を始める前の確認。手動・巡回・深堀りで同じものを通る。"""

import contextlib
import fcntl
import os

import client
import net
import session
import store


class Refuse(Exception):
    """始める条件がそろっていない。"""


@contextlib.contextmanager
def ready(login=False, wait=False, sleep=(4.0, 9.0)):
    """
    (Client, DB接続) を渡す。確認の順番は、外に出ないものから。
    中で Stop が出たら休みを記録し、ログイン情報の更新分は必ず書き戻す。
    """
    if not os.access(session.DATA, os.W_OK):
        raise Refuse("th-data/ に書けません。サーバーで `mkdir -p th-data` をしてから、"
                     "持ち主を自分にしてください")
    cookies = session.load() if login else None
    if login and not cookies:
        raise Refuse("ログイン情報がありません。th-import-cookies を先に実行してください")
    with open(os.path.join(session.DATA, ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            raise Refuse("別の取得が動いています。終わってから試してください") from None
        conn = store.connect()
        try:
            left = store.resting(conn, login)
            if left:
                raise Refuse(f"休み中です（あと {left / 3600:.1f}時間）。前回、続けると"
                             "悪化する失敗がありました")
            eg = net.check_egress()
            print(f"[{'+' if eg['ok'] else '!'}] 出口: {eg['reason']}", flush=True)
            if not eg["ok"]:
                raise Refuse("出口を確かめられないので中止します")
            cl = client.Client(cookies, sleep)
            try:
                yield cl, conn
            except client.Stop as e:
                store.rest(conn, e.scope)
                raise
            finally:
                # サーバーが更新した分を引き継ぐ。無効にされたときは触らない
                fresh = {k: v for k, v in cl.cookies().items() if k in session.NAMES}
                if cookies and fresh.get("sessionid"):
                    session.save({**cookies, **fresh})
        finally:
            conn.close()


def stopped(e):
    what = "Threads の取得を全部" if e.scope == "all" else "ログインを使う取得を"
    print(f"\n[!] ここで打ち切りました。{what}{store.REST_HOURS}時間休みます", flush=True)


def media_mode():
    m = os.environ.get("TH_MEDIA", "").strip().lower() or "all"
    return m if m in ("all", "image", "none") else "all"
