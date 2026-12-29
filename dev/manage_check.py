"""
監視対象の管理（/manage と /api/account/*、/api/backfill/add）の検査。

v59 までは **X のアカウントしか画面から追加できなかった**。IGは CLI
（`ig-accounts add`）だけで、web からIGのDBに書く経路はミュートの1本だけ。

v60 で:
  - 出自ごとの追加・編集・監視解除を `Source` の能力にした
  - カテゴリを**任意**にし、後から編集できるようにした（X側も同様）
  - さかのぼり登録を web からできるようにした（**追加とは別操作**）

確かめること:
  - カテゴリなしで追加でき、後から付けられる／外せる
  - 消え方が出自によって違うこと（X=保存済みも消える / IG=一覧から消えるだけ）
  - IGの監視解除は戻せる。**カテゴリも残る**
  - さかのぼり登録が追加とは別で、二重登録を断る
  - 能力の無い出自を指定したら断る
"""
import json
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("MANAGE_CHECK_DIR") or tempfile.mkdtemp(prefix="mgchk")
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
json.dump({"categories": ["art", "news", "R18"], "accounts": []},
          open(os.environ["ACCOUNTS_JSON_PATH"], "w"), ensure_ascii=False)

ig = sqlite3.connect(os.environ["IG_DB_PATH"])
ig.executescript("""
CREATE TABLE accounts (username TEXT PRIMARY KEY, full_name TEXT,
  categories_json TEXT, profile_pic_local TEXT, is_target INTEGER DEFAULT 1,
  is_muted INTEGER DEFAULT 0, mute_reason TEXT);
CREATE TABLE posts (shortcode TEXT PRIMARY KEY, owner_username TEXT,
  caption TEXT, date_utc TEXT, likes INTEGER, comments INTEGER,
  media_json TEXT);
CREATE TABLE backfill_jobs (username TEXT PRIMARY KEY, status TEXT,
  posts_seen INTEGER DEFAULT 0);
CREATE TABLE media_index (shortcode TEXT, media_index INTEGER,
  local_path TEXT, PRIMARY KEY (shortcode, media_index));
""")
ig.commit()
ig.close()

import web                                               # noqa: E402

cl = web.app.test_client()


def post(url, **data):
    # werkzeug のテストクライアントは dict を受ける。値がリストなら
    # 同じ名前で複数送られる（categories がそれ）。
    return cl.post(url, data=data).get_json()


def x_json():
    return json.load(open(os.environ["ACCOUNTS_JSON_PATH"]))["accounts"]


def x_db(handle):
    c = db.get_conn()
    r = c.execute("SELECT display_name, categories FROM accounts"
                  " WHERE screen_name=?", (handle,)).fetchone()
    c.close()
    return dict(r) if r else None


def ig_row(handle="iguser"):
    c = sqlite3.connect(os.environ["IG_DB_PATH"])
    c.row_factory = sqlite3.Row
    r = c.execute("SELECT username, full_name, categories_json, is_target"
                  " FROM accounts WHERE username=?", (handle,)).fetchone()
    c.close()
    return dict(r) if r else None


def jobs():
    c = sqlite3.connect(os.environ["IG_DB_PATH"])
    r = [tuple(x) for x in c.execute(
        "SELECT username, status FROM backfill_jobs ORDER BY username")]
    c.close()
    return r


# ---------------------------------------------------------------------
print("== [1] 画面に出自ごとの枠が出る ==")

h = cl.get("/manage").get_data(as_text=True)
check("Xの枠がある", 'data-pane="x"' in h)
check("IGの枠がある", 'data-pane="ig"' in h)
check("出自の切り替えがある", h.count('class="src-tab') >= 2,
      str(h.count('class="src-tab')))
check("カテゴリが任意だと書いてある", "任意" in h)
# IGの表示名は取得時に入るので入力欄を出さない
check("Xには表示名の欄がある", 'class="f-name"' in h)
check("IGの枠には表示名の欄を出さない",
      h.count('class="f-name"') == 1, str(h.count('class="f-name"')))

# 書き換えの残骸が残っていないこと。
# 出自ごとの枠に置き換えたあと、**旧い一覧の節が丸ごと残っていて**
# 画面の一番下に「登録済みアカウント（0件）」という空の枠が出ていた。
# テンプレートは構文が通ってしまうので、検査で見るしかない。
check("旧い一覧の節が残っていない", 'id="account-list"' not in h)
check("旧い削除ボタンが残っていない", "deleteAccount(" not in h)
check("空の節が出ていない", "登録済みアカウント（0件）" not in h)
# 「登録済み」の見出しは出自の枠の中だけに出る
_panes = h.count('class="src-pane')
check("見出しは出自の数だけ", h.count("の登録済み（") == _panes,
      f"見出し {h.count('の登録済み（')} / 枠 {_panes}")
# クッキーは X の取得に使うもの。IGの枠に出ていると紛らわしい
# 素で数えるとHTMLコメント（<!-- クッキー更新 -->）まで拾う。見出しを数える
check("クッキー更新はXの枠の中だけ", h.count("🍪 クッキー更新") == 1,
      str(h.count("🍪 クッキー更新")))
_x_pane = h[h.index('data-pane="x"'):h.index('data-pane="ig"')]
check("クッキー更新がXの枠に入っている", "クッキー更新" in _x_pane)

# ---------------------------------------------------------------------
print("\n== [2] X: カテゴリなしで追加して後から付ける ==")

r = post("/api/account/add", source="x", screen_name="@jack")
check("カテゴリなしで追加できる", r.get("ok"), str(r))
check("@ を外して保存する", [a["screen_name"] for a in x_json()] == ["jack"],
      str(x_json()))
check("表示名が空ならユーザー名を使う",
      x_json()[0]["display_name"] == "jack", str(x_json()))
check("カテゴリは空のまま", x_json()[0]["categories"] == [], str(x_json()))
check("DBにも入る", x_db("jack") is not None, str(x_db("jack")))

r = post("/api/account/update", source="x", screen_name="jack",
         display_name="Jack D", set_categories="1",
         categories=["art", "news"])
check("後から表示名とカテゴリを付けられる", r.get("ok"), str(r))
check("accounts.json が更新される",
      x_json()[0]["display_name"] == "Jack D"
      and x_json()[0]["categories"] == ["art", "news"], str(x_json()))
# 片方だけ書くと次のシードで巻き戻るので両方に書く
check("DBも同時に更新される",
      x_db("jack")["display_name"] == "Jack D"
      and json.loads(x_db("jack")["categories"]) == ["art", "news"],
      str(x_db("jack")))

r = post("/api/account/update", source="x", screen_name="jack",
         set_categories="1")
check("カテゴリを全部外せる", x_json()[0]["categories"] == [], str(x_json()))
check("表示名は消えない", x_json()[0]["display_name"] == "Jack D",
      str(x_json()))

check("重複は断る",
      not post("/api/account/add", source="x", screen_name="jack").get("ok"))
check("空のユーザー名は断る",
      not post("/api/account/add", source="x", screen_name=" ").get("ok"))
check("居ないアカウントの編集は断る",
      not post("/api/account/update", source="x",
               screen_name="nobody").get("ok"))

# ---------------------------------------------------------------------
print("\n== [3] IG: 追加と編集 ==")

r = post("/api/account/add", source="ig", screen_name="iguser",
         categories=["art"])
check("IGのアカウントを追加できる", r.get("ok"), str(r))
check("is_target が立つ", ig_row()["is_target"] == 1, str(ig_row()))
check("カテゴリが入る", json.loads(ig_row()["categories_json"]) == ["art"],
      str(ig_row()))

r = post("/api/account/update", source="ig", screen_name="iguser",
         set_categories="1", categories=["news", "art"])
check("カテゴリを編集できる",
      json.loads(ig_row()["categories_json"]) == ["news", "art"],
      str(ig_row()))

# ig: 付きのIDで来ても受ける（画面の他の場所はその形で渡す）
r = post("/api/account/update", source="ig", screen_name="ig:iguser",
         set_categories="1", categories=["art"])
check("ig: 付きでも受ける", r.get("ok") and
      json.loads(ig_row()["categories_json"]) == ["art"], str(r))

check("IGの重複も断る",
      not post("/api/account/add", source="ig",
               screen_name="iguser").get("ok"))

h = cl.get("/manage").get_data(as_text=True)
check("一覧に出る", "iguser" in h)
check("カテゴリ未設定だと分かる",
      "カテゴリ未設定" in h, "jack がカテゴリ空なので出るはず")

# ---------------------------------------------------------------------
print("\n== [4] さかのぼり登録は追加とは別操作 ==")

# 追加しただけでジョブは作らない。「登録しただけで過去が来る」と
# 誤解されると、来ないことが不具合に見える。
check("追加ではジョブを作らない", jobs() == [], str(jobs()))

r = post("/api/backfill/add", source="ig", screen_name="iguser")
check("登録できる", r.get("ok"), str(r))
check("queued で入る", jobs() == [("iguser", "queued")], str(jobs()))

r = post("/api/backfill/add", source="ig", screen_name="iguser")
check("二重登録を断る", not r.get("ok"), str(r))
check("いまの状態を添えて断る", "queued" in str(r.get("error", "")), str(r))

r = post("/api/backfill/add", source="x", screen_name="jack")
check("さかのぼりが無い出自は断る", not r.get("ok"), str(r))
check("X側に登録ボタンを出さない",
      cl.get("/manage").get_data(as_text=True).count("さかのぼり登録") >= 1)

# 画面側が「登録しただけでは始まらない」と伝えること
h = cl.get("/manage").get_data(as_text=True)
check("まだ始まらないと書いてある", "取得はまだ始まりません" in h)
check("常駐ワーカーの上げ方を書いてある", "ig-backfill-worker" in h)

# ---------------------------------------------------------------------
print("\n== [5] 監視をやめたときの消え方が出自で違う ==")

x_src = web.sources.by_name("x")
ig_src = web.sources.by_name("ig")
# v66から X は「止めるだけ・消さない」。消すのは別操作（完全に削除）。
check("Xは止めても残る", x_src.remove_effect == "archive", x_src.remove_effect)
check("IGは一覧から消えるだけ", ig_src.remove_effect == "hide")

h = cl.get("/manage").get_data(as_text=True)
check("ボタンは「巡回を停止」", "巡回を停止" in h)
check("「削除」単体のボタンは出さない",
      ">削除<" not in h.replace("\n", "").replace(" ", ""))
check("Xは消えないと説明する", "消えません" in h)
check("IGは消えないと説明する", "消しません" in h)

# IG: 戻せること。行を残しているのはカテゴリごと戻すため
r = post("/api/account/delete", source="ig", screen_name="iguser")
check("IGの監視をやめられる", r.get("ok"), str(r))
check("効果を返す", r.get("effect") == "hide", str(r))
check("行は残る", ig_row() is not None)
check("is_target が下がる", ig_row()["is_target"] == 0, str(ig_row()))
check("カテゴリは残っている",
      json.loads(ig_row()["categories_json"]) == ["art"], str(ig_row()))

r = post("/api/account/add", source="ig", screen_name="iguser")
check("登録し直せる", r.get("ok"), str(r))
# ここを間違えて一度カテゴリを消した。行を残す意味が無くなる
check("再登録でカテゴリが消えない",
      json.loads(ig_row()["categories_json"]) == ["art"], str(ig_row()))

# X: 止めても消えない（v66）。消すのは「完全に削除」のほう。
#    止めたあと何が残るかは dev/archive_check.py が詳しく見ている。
c = db.get_conn()
c.execute("INSERT INTO tweets (tweet_id, screen_name, content, created_at,"
          " url, media_json, local_media_json, fetched_at)"
          " VALUES ('1','jack','x','2026-01-01T00:00:00+09:00','u','[]','[]','x')")
c.commit()
c.close()
r = post("/api/account/delete", source="x", screen_name="jack")
check("Xの巡回を止められる", r.get("ok"), str(r))
c = db.get_conn()
n_acc = c.execute("SELECT COUNT(*) AS n FROM accounts"
                  " WHERE screen_name='jack'").fetchone()["n"]
n_tw = c.execute("SELECT COUNT(*) AS n FROM tweets"
                 " WHERE screen_name='jack'").fetchone()["n"]
c.close()
check("accounts の行は残る", n_acc == 1, str(n_acc))
check("ツイートも残る", n_tw == 1, str(n_tw))
check("accounts.json にも残る", x_json() != [], str(x_json()))

# 完全削除は今までどおり消える
r = post("/api/account/purge", source="x", screen_name="jack")
check("完全削除ができる", r.get("ok"), str(r))
c = db.get_conn()
n_acc = c.execute("SELECT COUNT(*) AS n FROM accounts"
                  " WHERE screen_name='jack'").fetchone()["n"]
n_tw = c.execute("SELECT COUNT(*) AS n FROM tweets"
                 " WHERE screen_name='jack'").fetchone()["n"]
c.close()
check("accounts から消える", n_acc == 0, str(n_acc))
check("ツイートも消える", n_tw == 0, str(n_tw))
check("accounts.json からも消える", x_json() == [], str(x_json()))

# ---------------------------------------------------------------------
print("\n== [6] 能力の無い出自は断る ==")

check("知らない出自は断る",
      not post("/api/account/add", source="nosuch",
               screen_name="x").get("ok"))
check("source を省くとX扱い",
      post("/api/account/add", screen_name="defaulted").get("ok"))
check("そのXに入っている", "defaulted" in [a["screen_name"] for a in x_json()],
      str(x_json()))

# 追加できない出自は /manage に枠を出さない
for s_ in web.sources.all_sources():
    if not s_.supports_account_add:
        check(f"{s_.name} の枠を出さない",
              f'data-pane="{s_.name}"' not in cl.get("/manage").get_data(
                  as_text=True))

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
