"""
Threads / 外に出る口はここだけ。

セッションの作り方を1か所に寄せる。**プロキシは環境変数任せにせず明示で渡す。**
環境変数だと「入れ忘れたコンテナが黙って普段の回線から出る」事故に気づけない。
"""

import ipaddress
import os

from curl_cffi import requests

IP_URL = "https://api.ipify.org"
CONTINUE = ("match", "unchecked", "proxy_ip_changed")


def proxy_url():
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""


def new_session(use_proxy=True):
    """クッキーの入っていない素のセッション。CDN 用とIP確認にもこれを使う。"""
    p = proxy_url() if use_proxy else ""
    return requests.Session(impersonate="chrome", proxy=p or None,
                            trust_env=False, timeout=30)


def _ip(use_proxy=True):
    try:
        with new_session(use_proxy) as s:
            body = s.get(IP_URL, timeout=20).text.strip()
        ipaddress.ip_address(body)      # 200 でもエラー本文が来ることがある
        return body
    except Exception:
        return None


def check_egress(expected=None):
    """
    出口IPの照合。判定の考え方は X / IG と同じ。

    期待と違うだけでは止めない（住宅回線のIPはときどき変わる）。
    **プロキシを外した出口と比べて、同じなら迂回しているので止める。**
    """
    if expected is None:
        expected = os.environ.get("TH_EXPECT_EGRESS_IP", "")
    expected = expected.strip()

    def out(verdict, reason):
        return {"ok": verdict in CONTINUE, "verdict": verdict, "reason": reason}

    if not expected:
        return out("unchecked", "期待する出口IPが未設定なので照合しません"
                                "（EXPECTED_EGRESS_IP）")
    ip = _ip()
    if ip is None:
        return out("unreachable", "出口IPを取得できません。回線かプロキシが不調です")
    if ip == expected:
        return out("match", "出口IPは期待どおりです")
    if not proxy_url():
        return out("no_proxy", "出口IPが期待と違い、プロキシも設定されていません")
    direct = _ip(use_proxy=False)
    if direct is None:
        return out("undetermined", "出口IPが期待と違い、迂回していないか確認できません")
    if direct == ip:
        return out("bypassed", "プロキシを迂回しています")
    return out("proxy_ip_changed", "プロキシは効いていますが、出口IPが期待と違います。"
                                   "回線側のIPが変わったものとして続けます")


if __name__ == "__main__":
    r = check_egress()
    print(f"[{'+' if r['ok'] else '!'}] {r['verdict']}: {r['reason']}")
    raise SystemExit(0 if r["ok"] else 1)
