"""
Threads / 1画面ずつ取りに行く。

順番:
  1. プロフィールの画面をふつうに開く。最初の数件は HTML に埋まっている
  2. 無ければ、その画面が使っている問い合わせ（GraphQL）を1回だけ送る

1 で済むならそれが一番ブラウザに近く、Threads の内部IDが変わっても壊れない。
"""

import json
import random
import time

import net
import parse

BASE = "https://www.threads.com"
APP_ID = "238260118697367"      # threads.com 自身がページに埋めている公開値

# タブ → (URLの末尾, 問い合わせの名前, 予備の doc_id)
# 予備は 2026-10 時点の値（出典: github.com/kayetsx/threads-web-api, MIT）。
# **Threads の都合で変わる。** ページに書かれていればそちらを使う。
TABS = {
    "threads": ("", "BarcelonaProfileThreadsTabDirectQuery", "28553068377729420"),
    "replies": ("/replies", "BarcelonaProfileRepliesTabDirectQuery",
                "28723581390660409"),
    "reposts": ("/reposts", "BarcelonaProfileRepostsTabDirectQuery",
                "28828043590170414"),
}

# 予備の doc_id を使うときに要る表示フラグ（出典は同上）。1 が True。
_FLAGS = (
    "ShouldShowFediverseLists=1 HasSERPHeader=0 HasCommunityGreenDot=0 "
    "HasCommunityBobbleheads=1 HasCommunityTrendingBadging=0 IsLoggedIn=1 "
    "ShouldFetchPostAuthorFullName=0 HasDearAlgoConsumption=1 "
    "HasMetaAiContentAttachments=0 MessagesHasLiveChatMessaging=0 HasEventBadge=0 "
    "HasBestOfThreads=1 MessagingHasMetaAIBot=0 GenAIRepliesEnabled=1 "
    "IsSearchDiscoveryEnabled=0 HasCommunities=1 HasGameScoreShare=1 "
    "HasPublicViewCountCard=1 HasCommunityEmojiUpdateCard=1 "
    "HasCommunityEntityCard=1 HasScorecardCommunity=1 HasSportTeamAllegianceCard=1 "
    "HasNewspaperLinkStyle=0 HasMessaging=1 OptionalCookiesEnabled=1 "
    "ShouldFulfillLightboxQuery=1 CanSeeSponsoredContent=0 HasWebFavicons=0 "
    "IsCrawler=0 HasDearAlgoWebProduction=0 HasCommunityTopContributors=0 "
    "HasUnseenReplies=0 HasCustomLikesConsumption=0 HasViewerReplied=1 "
    "HasPrivateRepliesDeprecation=1 HasGhostPostEmojiActivation=0 "
    "HasGhostPostProduction=0 HasPodcastTranscriptConsumption=1 "
    "HasPodcastV2Consumption=1 HasNewsletterLinkPreview=0 "
    "ShouldShowFediverseM075Features=1 IsInternalUser=0 "
    "ShouldShowFediverseM1Features=1 IsLoggedOut=0 HasPodcastV2Production=0 "
    "HasInsightsProfileM2=1 HasCommunitiesOrLoggedOut=1 HasProfileSelfReplyContext=1 "
    "HasPostAuthorNotifControls=1 HasCommunityNoteWriteEntrypoint=0 "
    "HasPermalinkIndentation=0 HasCommunityPermalinkPivots=0 HasInsightsPermalinkUFI=1 "
    "IsShareToIGEnabled=0 HasDearAlgoProduction=0")
FLAGS = {f"__relay_internal__pv__Barcelona{k}relayprovider": v == "1"
         for k, v in (p.split("=") for p in _FLAGS.split())}


class ThreadsError(Exception):
    """このタブだけの失敗。次へ進んでよい。"""


class NotFound(ThreadsError):
    pass


class Stop(ThreadsError):
    """**続けると悪化する**失敗。残りの対象も含めてその場でやめる。"""


class Client:
    def __init__(self, cookies=None, sleep=(4.0, 9.0)):
        self.logged_in = bool(cookies)
        self.sleep = sleep
        self.requests = 0
        self.tokens = {"lsd": "", "dtsg": "", "rev": ""}
        self.s = net.new_session()
        for k, v in (cookies or {}).items():
            self.s.cookies.set(k, v, domain=".threads.com", path="/", secure=True)

    def cookies(self):
        """今のクッキー。サーバーが更新した分も入る。"""
        return {c.name: c.value for c in self.s.cookies.jar
                if c.domain.lstrip(".").endswith("threads.com") and c.value}

    def _send(self, method, path, **kw):
        if self.requests:
            time.sleep(random.uniform(*self.sleep))
        self.requests += 1
        try:
            r = self.s.request(method, BASE + path, **kw)
        except Exception as e:
            if "Redirect" in type(e).__name__:
                # 弾かれたセッションは転送がぐるぐる回る。叩き続けない
                raise Stop("転送が繰り返されました。ブラウザで threads.com を"
                           "開いて状態を確かめてください") from None
            # 例外の文にはプロキシの住所が入りうるので型名だけ出す
            raise ThreadsError(f"通信に失敗しました（{type(e).__name__}）") from None
        url = str(r.url).split("?")[0]
        if r.status_code == 429:
            raise Stop("アクセス過多（429）です。24時間は動かさないでください")
        if any(w in url for w in ("/challenge", "/checkpoint", "/suspended")):
            raise Stop("本人確認を求められています。ブラウザで threads.com を開いて"
                       "済ませてから、クッキーを取り直してください")
        if "/login" in url:
            if self.logged_in:
                raise Stop("ログイン画面に戻されました。クッキーを取り直してください")
            raise ThreadsError("ログインを求められました（--anon では見られません）")
        if not url.startswith(BASE):
            raise ThreadsError("threads.com の外へ飛ばされました")
        if self.logged_in and not self.cookies().get("sessionid"):
            raise Stop("セッションが無効にされました。クッキーを取り直してください")
        if r.status_code == 404:
            raise NotFound("見つかりません（改名・削除、または未開設）")
        if r.status_code >= 400:
            raise ThreadsError(f"HTTP {r.status_code}")
        return r

    def page(self, path):
        html = self._send("GET", path, headers={
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8"}).text
        for k, v in parse.tokens(html).items():
            if v:
                self.tokens[k] = v
        return html

    def graphql(self, name, doc_id, variables, referer):
        t = self.tokens
        r = self._send("POST", "/graphql/query", data={
            "av": self.cookies().get("ds_user_id", "0"),
            "__user": "0", "__a": "1", "__comet_req": "29",
            "fb_dtsg": t["dtsg"], "lsd": t["lsd"],
            "jazoest": "2" + str(sum(map(ord, t["dtsg"]))),
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": name,
            "server_timestamps": "true",
            "variables": json.dumps(variables, separators=(",", ":")),
            "doc_id": doc_id,
        }, headers={
            "Accept": "*/*", "Origin": BASE, "Referer": BASE + referer,
            "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "X-IG-App-ID": APP_ID, "X-FB-LSD": t["lsd"],
            "X-FB-Friendly-Name": name,
            "X-CSRFToken": self.cookies().get("csrftoken", ""),
        })
        body = r.text
        if body.startswith("for (;;);"):
            body = body[len("for (;;);"):]
        try:
            d = json.loads(body)
        except ValueError:
            raise ThreadsError("JSON でない応答が返りました") from None
        errs = d.get("errors")
        if errs:
            e = errs[0] if isinstance(errs, list) else errs
            msg = str(e.get("message") or e)[:120]
            low = msg.lower()
            if e.get("requires_reauth") or "login_required" in low:
                raise Stop("ログインし直しを求められました。クッキーを取り直してください")
            if any(w in low for w in ("rate limit", "too many", "few minutes")):
                raise Stop("アクセス過多です。24時間は動かさないでください")
            raise ThreadsError(f"問い合わせが断られました: {msg}"
                               "（doc_id が古い可能性があります）")
        if not d.get("data"):
            raise ThreadsError("応答に data がありません")
        return d["data"]

    def tab(self, username, tab, user=None):
        """
        1つのタブを取る。戻り値は dict:
          groups / user / via（page か graphql）/ diag（中身の無い診断情報）
        """
        suffix, qname, fallback = TABS[tab]
        path = f"/@{username}{suffix}"
        html = self.page(path)
        data = parse.blobs(html)
        user = parse.profile(data, username) or user
        qs = parse.queries(data)
        got = parse.groups(data)
        diag = {"tab": tab, "html_kb": len(html) // 1024, "json": len(data),
                "ログイン扱い": bool(self.tokens["dtsg"]),
                "プロフィール": bool(user), "画面内の投稿": sum(map(len, got)),
                "問い合わせ名": sorted(q for q in qs if "Profile" in q)}
        # 「おすすめ」だけ入っている場合に、取れたと勘違いしない
        related = parse.feed(got, username, (user or {}).get("pk", ""))[0]
        out = {"groups": got, "user": user, "via": "page", "diag": diag}
        if related or not self.logged_in or (user and user["private"]):
            return out
        if not user:
            raise ThreadsError("プロフィールが読めませんでした"
                               f"（{json.dumps(diag, ensure_ascii=False)}）")
        if not self.tokens["dtsg"]:
            raise Stop("ログインが効いていません。クッキーを取り直してください")
        if qname in qs:
            doc_id, variables = qs[qname]
            diag["doc_id"] = "ページ記載"
        else:
            doc_id = fallback
            variables = {**FLAGS, "userID": user["pk"], "first": 10}
            if tab == "threads":
                variables["allow_page_info_for_lox_user"] = False
            diag["doc_id"] = "予備"
        res = self.graphql(qname, doc_id, variables, path)
        out["groups"], out["via"] = parse.groups(res), "graphql"
        diag["問い合わせの投稿"] = sum(map(len, out["groups"]))
        return out
