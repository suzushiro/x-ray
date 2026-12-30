"""
ミュート（/mutes と /api/mute）の検査。

v61 で:
  - X にもミュートを追加した。**取得は止めず、RTの表示だけ伏せる**
  - 監視対象はミュートできない（取得は続くのに出てこない状態を作らない）
  - /mutes を出自タブ（X / Instagram）にした
  - 画面の「IG」表記を広い場所では「Instagram」にした

確かめること:
  - Xのミュートで通常RT・引用RTが一覧から消え、本人の投稿は残る
  - 監視対象のミュートは断る
  - /api/mute は **フォームの source を優先**する（接頭辞で当てない）
  - /mutes に出自ごとのタブと枠が出る。Instagram と表記する
  - 旧い表記（IGミュート）や旧い関数（igMute/igUnmute）が残っていない
  - カードのミュートボタンは、Xでは RT元・引用元があるときだけ出る
"""
import json
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("MUTE_CHECK_DIR") or tempfile.mkdtemp(prefix="mutechk")
for sub in ("images", "cache", "igcache"):
    os.makedirs(os.path.join(BASE, sub), exist_ok=True)
os.environ.update({
    "DB_PATH": os.path.join(BASE, "data.db"),
    "IMAGES_DIR": os.path.join(BASE, "images"),
    "CACHE_DIR": os.path.join(BASE, "cache"),
    "TWITTER_COOKIES_FILE": os.path.join(BASE, "cookies.txt"),
    "ACCOUNTS_JSON_PATH": os.path.join(BASE, "accounts.json"),
    "IG_DB_PATH": os.path.join(BASE, "ig_ray.db"),
    "IG_CACHE_DIR": os.path.join(BASE, "igcache"),
    "TWSCRAPE_DB": os.path.join(BASE, "pool.db"),
})
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import db                                                # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


db.init_db()
json.dump({"categories": ["art"], "accounts": []},
          open(os.environ["ACCOUNTS_JSON_PATH"], "w"), ensure_ascii=False)

# ---- 下ごしらえ -------------------------------------------------------
# 監視対象は artist ひとり。その人の投稿が4件:
#   1 … 本人の投稿
#   2 … spammer の引用RT
#   3 … spammer の通常RT
#   4 … 本人の投稿
# ミュートで消えるのは 2 と 3 だけ。
conn = db.get_conn()
conn.execute("INSERT INTO accounts (screen_name, display_name, categories)"
             " VALUES ('artist', 'アーティスト', '[\"art\"]')")
rows = [
    ("1", "artist", "いつもの絵", "2026-01-04T10:00:00+00:00", None),
    ("2", "artist", "これはひどい", "2026-01-03T10:00:00+00:00",
     json.dumps({"screen_name": "spammer", "display_name": "宣伝",
                 "content": "買って", "url": "https://x.com/spammer/status/9"})),
    ("3", "artist", "RT @spammer: 買って", "2026-01-02T10:00:00+00:00", None),
    ("4", "artist", "新作です", "2026-01-01T10:00:00+00:00", None),
]
for tid, who, body, when, quoted in rows:
    conn.execute(
        "INSERT INTO tweets (tweet_id, screen_name, content, created_at,"
        " url, quoted_json, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (tid, who, body, when, f"https://x.com/{who}/status/{tid}",
         quoted, "2026-01-05T00:00:00+00:00"))
conn.commit()
conn.close()

# IG側も読める状態にする（タブが2つ並ぶのを確かめたい）
ig = sqlite3.connect(os.environ["IG_DB_PATH"])
ig.executescript("""
CREATE TABLE accounts (username TEXT PRIMARY KEY, full_name TEXT,
  categories_json TEXT, profile_pic_local TEXT, is_target INTEGER DEFAULT 1,
  is_muted INTEGER DEFAULT 0, mute_reason TEXT, muted_at TEXT);
CREATE TABLE posts (shortcode TEXT PRIMARY KEY, owner_username TEXT,
  caption TEXT, date_utc TEXT, likes INTEGER, comments INTEGER,
  media_json TEXT);
CREATE TABLE media_index (shortcode TEXT, media_index INTEGER,
  local_path TEXT, PRIMARY KEY (shortcode, media_index));
CREATE TABLE scrape_log (username TEXT, status TEXT, message TEXT,
  started_at TEXT, ended_at TEXT);
INSERT INTO accounts (username, full_name, categories_json, is_target)
  VALUES ('photog', '写真家', '["art"]', 1);
INSERT INTO scrape_log (username, status, message, started_at, ended_at)
  VALUES ('photog', 'ok', '', '2026-01-05T00:00:00+00:00',
          '2026-01-05T00:01:00+00:00');
""")
ig.commit()
ig.close()

import web                                               # noqa: E402

cl = web.app.test_client()


def post(url, **data):
    return cl.post(url, data=data).get_json()


def ids_on_home():
    """トップに出ている投稿のIDを拾う。"""
    h = cl.get("/").get_data(as_text=True)
    import re
    # 引用元のURL（spammer/status/9）まで拾わないよう投稿主で絞る
    return sorted(set(re.findall(r'artist/status/(\d+)"', h)))


# ---------------------------------------------------------------------
print("== [1] Xのミュートで RT だけ消える ==")

check("ミュート前は4件", ids_on_home() == ["1", "2", "3", "4"],
      str(ids_on_home()))

r = post("/api/mute", username="spammer", source="x", muted="1")
check("spammer をミュートできる", r.get("ok"), str(r))
check("RTと引用RTが消える", ids_on_home() == ["1", "4"], str(ids_on_home()))
# 件数も一覧と揃える。数だけ4のままだと「4投稿」で2件しか出ない
u = cl.get("/user/artist").get_data(as_text=True)
import re as _re
_total = _re.search(r'<b>(\d+)</b> 投稿', u)
check("投稿数も隠したぶんを引く", bool(_total) and _total.group(1) == "2",
      _total.group(0) if _total else "見つからない")

r = post("/api/mute", username="spammer", source="x", muted="0")
check("解除できる", r.get("ok"), str(r))
check("解除で4件に戻る", ids_on_home() == ["1", "2", "3", "4"],
      str(ids_on_home()))

# ---------------------------------------------------------------------
print("\n== [2] 監視対象はミュートできない ==")

r = post("/api/mute", username="artist", source="x", muted="1")
check("監視対象のミュートは断る", not r.get("ok"), str(r))
check("断る理由を返す", "監視対象" in (r.get("error") or ""), str(r))
check("artist の投稿は残る", "1" in ids_on_home(), str(ids_on_home()))
check("@付きでも断る",
      not post("/api/mute", username="@artist", source="x",
               muted="1").get("ok"))
check("大文字でも断る",
      not post("/api/mute", username="ARTIST", source="x",
               muted="1").get("ok"))

# 本人のページは伏せない（ミュートは一覧の話）
r = post("/api/mute", username="spammer", source="x", muted="1")
check("下ごしらえ: 再ミュート", r.get("ok"), str(r))

# ---------------------------------------------------------------------
print("\n== [3] 出自はフォームの source で決める ==")

# 接頭辞の無い名前を IG に送ったら IG に入る。Xの表に混ざらない。
r = post("/api/mute", username="photog", source="ig", muted="1")
check("IGのミュートができる", r.get("ok"), str(r))
def x_muted():
    """Xのミュート表を読む。row_factory を付けないと dict() が壊れる。"""
    c = sqlite3.connect(os.environ["DB_PATH"])
    c.row_factory = sqlite3.Row
    try:
        return web.sources.by_name("x").muted_accounts(c)
    finally:
        c.close()


x_names = [a["username"] for a in x_muted()]
check("photog はXの表に入らない", "photog" not in x_names, str(x_names))
check("spammer はXの表にいる", "spammer" in x_names, str(x_names))

# 旧URLは出自を ig に固定したまま
r = post("/api/ig/mute", username="photog", muted="0")
check("旧URLはIGに向く", r.get("ok"), str(r))

check("知らない出自は断る",
      not post("/api/mute", username="who", source="nosuch",
               muted="1").get("ok"))
check("username なしは断る",
      not post("/api/mute", source="x", muted="1").get("ok"))

# ---------------------------------------------------------------------
print("\n== [4] /mutes の見た目 ==")

h = cl.get("/mutes").get_data(as_text=True)
for s_ in web.sources.all_sources():
    if s_.supports_mute and not web._unused(s_):
        check(f"{s_.name} のタブが出る", f'data-src="{s_.name}"' in h)
        check(f"{s_.name} の枠が出る", f'data-pane="{s_.name}"' in h)
    else:
        check(f"{s_.name} の枠は出さない", f'data-pane="{s_.name}"' not in h)

check("Instagram と書く", "Instagram" in h)
check("ミュート中の spammer が出る", "@spammer" in h, "")
check("解除ボタンが source を渡す", "'spammer', 'x', 0" in h)
check("Xには手入力欄がある", 'data-add="x"' in h)
check("IGには手入力欄を出さない", 'data-add="ig"' not in h)
check("Xの効果を説明する", "取得そのものは止まりません" in h)
check("IGの効果を説明する", "取得も表示もされません" in h)

nav = cl.get("/").get_data(as_text=True)
# v64でナビは線のアイコンになった。名前は aria-label / title で持つ
check("ナビにミュートへの導線がある",
      'href="/mutes"' in nav and 'aria-label="Mutes"' in nav)
check("ナビに旧表記が無い", "IGミュート" not in nav)

# ---------------------------------------------------------------------
print("\n== [5] 旧い名前が残っていない ==")

tpl = os.path.join(HERE, "..", "app", "templates")
blob = ""
for fn in sorted(os.listdir(tpl)):
    if fn.endswith(".html"):
        blob += open(os.path.join(tpl, fn)).read()
for old in ("igMute(", "igUnmute(", "IGミュート", "IG-Ray と共有"):
    check(f"{old} が残っていない", old not in blob)

# ---------------------------------------------------------------------
print("\n== [6] カードのミュートボタン ==")

# ミュート中だとそのRT自体が一覧から消えるので、まず解除してから見る
post("/api/mute", username="spammer", source="x", muted="0")
h = cl.get("/user/artist").get_data(as_text=True)
check("引用RTにボタンが出る", "muteFromCard(this, 'spammer', 'x')" in h)
# 出るのは RT(3) と 引用RT(2) のぶんだけ。本人の投稿(1,4)には出ない。
# `_scripts.html` の関数定義を数えないよう `this,` まで含めて数える。
check("ボタンは2つだけ", h.count("muteFromCard(this,") == 2,
      str(h.count("muteFromCard(this,")))
check("監視対象を狙うボタンは出さない",
      "muteFromCard(this, 'artist'" not in h)

# ---------------------------------------------------------------------
print("\n== [7] 名前の出し分け ==")

x_, ig_ = web.sources.by_name("x"), web.sources.by_name("ig")
check("Xは短い名前のまま", (x_.label, x_.display_label) == ("X", "X"),
      f"{x_.label}/{x_.display_label}")
check("IGは狭い場所では IG", ig_.label == "IG", ig_.label)
check("IGは広い場所では Instagram", ig_.display_label == "Instagram",
      ig_.display_label)
mg = cl.get("/manage").get_data(as_text=True)
import re as _re
ig_tab = _re.search(r'data-src="ig"[^>]*>([^<]*)<', mg)
check("管理画面のタブに ig の枠がある", bool(ig_tab))
check("そのタブの字は Instagram",
      bool(ig_tab) and ig_tab.group(1).strip().startswith("Instagram"),
      ig_tab.group(1).strip() if ig_tab else "")
check("管理画面の見出しも Instagram",
      "Instagram の監視対象を追加" in mg)
check("管理画面に単独の IG タブが無い", ">IG<" not in mg)
# 列名を見るには1件入っている必要がある（[6]で解除したので入れ直す）
post("/api/mute", username="spammer", source="x", muted="1")
check("ミュートの列名が出自で揃う",
      sorted(x_muted()[0].keys())
      == ["full_name", "muted_at", "reason", "username"],
      str(sorted(x_muted()[0].keys())))

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
