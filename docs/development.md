# 開発

検査の走らせ方、ファイルの分かれ方、スキーマの変え方。

← [README に戻る](../README.md)

---

## 検証用スクリプト（dev/）

コンテナには含まれない（`Dockerfile.*` は `app/` のみ COPY する）開発用ツール。

### まとめて走らせる（v57）

```bash
python dev/run_all.py              # 全部（30スイート・30秒ほど）
python dev/run_all.py route ig     # 名前に含まれるものだけ
python dev/run_all.py --list       # 一覧
python dev/run_all.py -v           # 落ちたスイートの出力も出す
python dev/run_all.py --json       # 機械で読む形
```

環境変数とダミーデータは**ランナーが用意する**。1スイートにつき
使い捨てのディレクトリを作って `seed_dummy.py` を流すので、
走らせる順番に依存しない。終了コードは失敗があれば1。

出力の例:

```
  通過    x-ray/route_check    51件   0.3秒
  失敗    x-ray/ig_check       2件失敗 5.1秒
  依存欠け x-ray/scraper_check  twscrape  0.1秒

=== 通過 24 / 失敗 1 / 依存欠け 1  （計 26 件）===
```

**依存欠けは検査の失敗と区別する。** `ModuleNotFoundError` を本物の
失敗と同じ見た目にすると、コンテナを作り直した直後に取り違える
（実際に取り違えて、無関係なコードを疑った）。

#### なぜランナーを作ったか

それまではスイートを手で並べて回し、**合否を人間が目で見ていた**。

- `dev/` 配下は環境変数8個と `seed_dummy.py` の用意が要る。忘れると
  「no such table: tweets」という、変更とは無関係な失敗に見える
- `ig-app/dev/` 配下は合否の文言が `PASS n / FAIL n` で `dev/` 側と違う
- スイート名を手で並べていたので**追加したものが漏れた**。
  `.js` の2本（`extension_check` / `tumblr_ui_check`）は長い間
  一度も走っていなかった
- `grep 失敗` で判定していたため、「取得に失敗したら止める」のような
  **項目名に「失敗」を含む通過**を失敗と誤判定した

ランナー自身の合否判定は `dev/runner_check.py` が検査している。
他の25スイートの合否をこれが決めるので、ここが間違っていると
「全部通っている」という嘘が出る。わざと落ちる／依存が無い／
途中で死ぬ／紛らわしい語を含むスイートを作って分類を確かめている。

### 個別に走らせる

```bash
cd dev
export DB_PATH=/tmp/xtest/data.db IMAGES_DIR=/tmp/xtest/images CACHE_DIR=/tmp/xtest/cache
export TWITTER_COOKIES_FILE=/tmp/xtest/cookies.txt ACCOUNTS_JSON_PATH=/tmp/xtest/accounts.json
export PERSIST_CATEGORIES="art,gadget" CACHE_RETENTION_DAYS=30

python seed_dummy.py    # 引用RT/画像/動画/自己リプ/ブックマーク入りのダミーDBを作成
python route_check.py   # 全ルートを叩いてステータス＋引用カードの描画を確認
```

`requirements-web.txt`（flask + waitress のみ）だけを入れた venv で実行すると、
web が twscrape 非依存であることも同時に検証できる。

### スイートを足すとき

ファイル名を `*_check.py` か `*_check.js` にして `dev/` か `ig-app/dev/` か `th-app/dev/` に
置くだけ。ランナーが拾う。最後に `=== 全て通過 ===` か
`=== 失敗 N件: [...] ===` を出し、成功なら終了コード0にすること。

## ファイルの分かれ方（v58）

`app/web.py` が全部入りだったのを、役割ごとに分けた。
**ルートは web.py に置いたまま**（Blueprint は間接層が増えるだけで、
ルーティングの一覧性が落ちる）。

| ファイル | 持つもの |
|---|---|
| `web.py` | ルートだけ。1879行 → 1300行 |
| `sources.py` | 出自（X / IG）の違い。共通列の約束 |
| `presenters.py` | DBの行を画面に出す形へ整える |
| `health.py` | 「黙って止まっている」の見張り |
| `media_utils.py` | ローカル画像の取り出し（web と sources の両方が使う） |
| `ig_migrate.py` | IG-Ray から引き継ぐ一度だけの移行 |
| `db.py` | スキーマとマイグレーション |

分けたときに2つ見つかった。

- **ブックマーク画面が `format_tweet` を通さず自前で整形していた。**
  画像の出し分け・base64・JSTの変換・スペースURLの検出が二重にあり、
  しかも**引用RTのカードだけ落ちていた**（`bookmarks.quoted_json` は
  保存しているのに表示されない）。format_tweet に寄せて直った
- `index()` のローカル変数 `health` がモジュール `health` を隠していて
  `UnboundLocalError`。ローカル側を `recent` に改名した

設定を持つモジュールを分けたことで罠が1つ増えた。**環境変数を変えて
`web` だけ reload しても、設定を持つモジュール（`presenters` /
`health`）は再利用されるので古い値が残る。** 設定を持つほうから順に
reload すること（`dev/tumblr_check.py` に注記あり）。

## スキーマとマイグレーション（v58）

テーブルの定義は `db.py` の `SCHEMA`、既存DBに後から入れる変更は
`MIGRATIONS`（連番＋`schema_migrations` に記録）。

以前は `try: ALTER / except: pass` をずらっと並べていた。これは
**全部の例外を飲む**ので、「もう列がある」も「SQLの書き間違い」も
「DBが壊れている」も同じ `pass` になる。いまは `add_column()` が
`PRAGMA table_info` を見てから足すので、**例外を飲まずに冪等**。

記録だけに頼って「適用済みだから飛ばす」とはしていない。いま動いている
DBには記録表そのものが無く、記録を信じると既にある列へ `ALTER` を
打って落ちる。**冪等であることが正しさの根拠**で、記録は
「何がいつ入ったか」を見るためのもの。

インデックスはマイグレーションの**後**に作る。先に作ると、後から足す列を
参照するインデックス（`idx_tweets_created` は `created_at` を見る）が
「no such column」で落ちる。

`dev/schema_check.py` が、列が足りない古いDBを**中身を落とさずに**
昇格できることを検査している（20万行のDBは作り直せないので、
ここが一番大事な性質）。

## 巡回の記録（run_log）— v58

巡回そのものと出口IPの状態は `run_log`（`kind` 列で `run` / `egress`）に入る。
`scrape_log` には**実アカウントだけ**が入る。

以前は `scrape_log.screen_name` に `__run__` / `__egress__` という
擬似アカウント名で相乗りさせていた。そのため:

- 「エラーが続いているアカウント」の一覧から擬似名を除く条件を
  全クエリに配る必要があり、その `ESCAPE` 指定を書き損じて
  トップページを500にした
- 「最後に取れた時刻」を見るのにも実アカウントだけに絞る必要があった
- アカウント名の列に、アカウントでないものが入っていた

いまは除外条件そのものが要らない。`/status` では別の表として出す
（混ぜると「`__run__` というアカウントが失敗している」ように見える）。
