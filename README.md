# X-Ray

監視対象の X アカウントの投稿を15分おきに取得してため込み、
カテゴリ別に切り替えて読むためのセルフホスト型ビューア。
Instagram のアーカイブを同じ画面に混ぜることもできる。

X 側の仕様変更で普通に壊れるので、**壊れたときに気づけること**を設計の中心に置いている。

---

## できること

- 監視対象の投稿と画像をローカルに保存して、消えても残す
- 動画は**再生ボタンを押したときだけ**落として、そのまま画面で再生
- カテゴリのタブで切り替えて読む（タイムライン／Pinterest 風ギャラリー）
- 本文の検索、ブックマーク、ミュート
- **監視をやめても過去の投稿は残す**（巡回を止めるだけ。アーカイブとして読める）
- 取得が黙って止まったら画面に出す
- 指定のワードを投稿したら n8n 経由で Discord などへ飛ばす（任意）
- Instagram のアーカイブを同じタイムラインに混ぜる（任意）
- 見ている投稿をそのまま Tumblr へ投稿する（任意）

## 必要なもの

| | |
|---|---|
| 母艦 | Linux + Docker / Docker Compose |
| X のアカウント | 取得用の捨て垢。**クッキー認証が実質必須**（パスワードログインは bot 判定で弾かれる） |
| ディスク | 画像を貯めるぶん。カテゴリ単位で「永続」と「キャッシュ」を分けられる |

Instagram・Tumblr・n8n・回線分離は**どれも任意**で、設定しなければ動かない。

## 構成

```
worker (Python + twscrape + cron)
  └─ 15分おきに監視対象の最新投稿を取得 → SQLite に保存
web (Flask)
  └─ http://<host>:8501 でビューア

（任意）ig-cron  … Instagram の巡回。既定では常駐しない
```

ディレクトリは「コード」と「データ」で対になっている。

| | |
|---|---|
| `app/` | 画面・共通処理・X の取得 |
| `data/` | **ハブのDB**（ブックマーク・ミュート・カテゴリ・通知ルール）と X の画像。gitignore |
| `ig-app/` | Instagram の取得コード（`app/` `dev/` `tools/`） |
| `ig-data/` | Instagram の取得物。gitignore |
| `dev/` `tools/` `extension/` `docs/` | 検査・補助ツール・ブラウザ拡張・文書 |

ブックマークやミュートは**出自に関わらず `data/` のDBに入る**（IG の投稿に付けたものも）。
`ig-data/` は読み取り側で、X-Ray はここへ書かない。

| レイヤー | 技術 |
|---|---|
| 取得 | [twscrape](https://github.com/vladkens/twscrape)（HTTP は curl-cffi） |
| 認証 | クッキー（auth_token + ct0） |
| 保存 | SQLite（WAL） |
| 画面 | Flask + Jinja2 + Tailwind CSS v4（ビルド済みを配る） |
| 置き場 | Docker Compose |

---

## 導入（ゼロから）

### 1. 置く

```bash
cd ~
unzip x-ray.zip        # または git clone
cd x-ray               # ← 以降のコマンドは必ずここで実行
```

### 2. 設定ファイルを作る

```bash
cp .env.example .env
```

最初は**何も書き換えなくていい**。全部空のままで X の取得だけが動く。
ポートを変えたいときだけ `WEB_PORT` を直す。

### 3. ビルドして起動

```bash
docker compose build
docker compose up -d
docker compose ps        # worker と web が Up なら OK
```

初回起動で DB が作られる。監視対象は**空の状態**から始まる。

### 4. 画面を開く

```
http://<サーバーのIP>:8501
```

まだ何も取れていないので空っぽ。ここから中身を入れていく。

### 5. クッキーを入れる

取得用の捨て垢ごとに、ブラウザから `auth_token` と `ct0` の2つを取り出す。
**他の垢のセッションと混ざらないよう、プライベートウィンドウで1垢ずつ**やる。

#### Chrome の場合（拡張機能を使うのが楽）

**[Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc)**
を入れておくと、開発者ツールを開かずに済む。名前のとおり**外に送らない**
（オープンソース・[GitHub](https://github.com/kairi003/Get-cookies.txt-LOCALLY)）。
似た名前の "Get cookies.txt"（作者違い）は過去にマルウェア扱いされた別物なので、
作者が **kairi003** であることを確かめて入れる。Firefox 版もある。

1. シークレットウィンドウ（Ctrl+Shift+N）で `https://x.com` を開いて捨て垢でログイン
   （拡張を**シークレットモードで許可**しておく）
2. 拡張のアイコン → **Export**（Netscape 形式）
3. 落ちてきたファイルから2つの値を抜く:

```bash
awk -F'\t' '$6=="auth_token"{a=$7} $6=="ct0"{c=$7} \
  END{printf "垢の名前\tauth_token=%s; ct0=%s\n", a, c}' x.com_cookies.txt
```

出てきた1行がそのまま貼り付ける形になっている（`垢の名前` だけ直す）。
**用が済んだらダウンロードしたファイルは消す。** 中身はパスワードと同じ。

拡張を入れたくないときは、下の手順でも同じものが取れる:

1. **F12** → **Application** → **Storage** → **Cookies** → `https://x.com`
2. `auth_token` と `ct0` の **Value** 列をコピー

#### Firefox の場合

1. **プライベートウィンドウ**（Ctrl+Shift+P）で `https://x.com` を開いて捨て垢でログイン
2. **F12** → **ストレージ** → **Cookie** → `https://x.com`
3. `auth_token` と `ct0` の **値** 列をコピー

[Get cookies.txt LOCALLY は Firefox 版](https://addons.mozilla.org/firefox/addon/get-cookies-txt-locally/)
もあるので、上の Chrome と同じやり方でもいい。

#### 貼る

**管理**の画面（`/manage`）の「クッキー更新」に、1行1アカウントで貼る。
**区切りはタブ**（スペース不可）。

```
取得用の垢1	auth_token=コピーした値; ct0=コピーした値
取得用の垢2	auth_token=コピーした値; ct0=コピーした値
```

貼ったら、取得側に登録する。**ここだけはコマンド**：

```bash
docker exec -it x-ray-worker python scraper.py add-cookies
```

`[+] n/n 件のアカウントをクッキー認証で登録しました` と出れば OK。

> 垢ごとにブラウザを開いて半自動でクッキーを取り直す道具もある
> → [docs/operations.md](docs/operations.md)

### 6. 監視対象を足す

**管理**の画面（`/manage`）から追加する。アカウント名（@なし）だけで足りる。
カテゴリは任意で、後から変えられる。

### 7. 初回の取得を手で流す

```bash
docker exec -it x-ray-worker python scraper.py
```

`[*] 全件取得完了` まで待つ（アカウント数しだいで数分）。
以後は15分おきに自動で回る。

### 8. 動いていることを確認

画面の **Status**（状態）を開く。
「正常稼働中」と直近の成功件数が出ていれば導入完了。

---

## 画面

| | |
|---|---|
| **Home**（Timeline） | 投稿の一覧。カテゴリのタブで絞る。下までスクロールで続きを読む |
| **Gallery** | 画像だけを Pinterest 風に並べる。「動画」タブで落とし済みの動画を見る・消す |
| **Bookmarks** | 手で残したもの |
| **Search** | 本文・ブックマークの検索 |
| **Mutes** | 表示を抑えたい語・アカウント |
| **Storage** | 画像の使用量、さかのぼり取得、キャッシュ削除 |
| **Status** | 稼働状態・取得ログ・通知の履歴。**困ったらここ** |
| **Manage** | 監視対象、カテゴリ、クッキー、通知ルール |

狭い画面ではヘッダーの稼働バーを出さず、異常のときだけ Status に赤い丸が付く。

## よく使うコマンド

```bash
docker compose up -d              # 起動
docker compose logs -f worker     # 取得の様子を見る
docker compose restart web        # 画面だけ入れ替え

docker exec -it x-ray-worker python scraper.py              # 手で1周
docker exec -it x-ray-worker python scraper.py add-cookies  # クッキーを登録
docker exec -it x-ray-worker python scraper.py reactivate   # 止まった垢を戻す
docker exec -it x-ray-worker python scraper.py check-egress # 出口IPの確認
```

更新するとき（zip を展開 or `git pull` したあと）:

```bash
docker compose build web worker
docker compose up -d web worker
```

DB の作り替えが要る版では、その都度リリース時に書く。
迷ったら `cp data/data.db data/data.db.bak-$(date +%F)` を先に取る。

## 困ったとき

| 症状 | まず見る |
|---|---|
| 投稿が増えない | Status の「直近1h」。垢が死んでいれば `relogin` / `reactivate` |
| 「Xに凍結された垢が…」 | X にログインして解除 → `reactivate`。放っておくと24時間ごとに試し直す |
| 「取得が止まっています」 | worker のログ。クッキー切れが大半 |
| `database is locked` | [docs/operations.md](docs/operations.md) |
| 画像が出ない | Storage の使用量。キャッシュを消しすぎていないか |
| 通知が来すぎる | Status の「当たったワード」。短い語（「です」等）が全部に当たっている |

## 設定

`.env` に書く。全部に既定値があるので、要るものだけ書けばいい。
一覧と意味は `.env.example` に全部コメントで書いてある。

| よく触るもの | 既定 | |
|---|---|---|
| `WEB_PORT` | 8501 | 公開ポート |
| `TWEETS_PER_USER` | 10 | 1周で1垢あたり取る件数 |
| `PERSIST_CATEGORIES` | （空） | 永続保存するカテゴリ。ここ以外はキャッシュ扱いで自動削除 |
| `CACHE_RETENTION_DAYS` | 30 | キャッシュを消すまでの日数 |
| `VIDEO_CACHE_MAX_GB` | 5 | 動画の置き場の上限。超えたら見ていない古い順に消える |
| `SCRAPE_STALE_HOURS` | 3 | 何時間取れていなければ警告を出すか |

## 任意の機能

| | |
|---|---|
| [Instagram](docs/instagram.md) | IG の取得と、同じ画面での表示 |
| [Threads](docs/threads.md) | **テスト中（v80-b5）**。定期巡回と過去の深堀り。X・IG と同じ一覧に混ざる |
| [n8n への通知](docs/notify.md) | ワードに当たったら Discord などへ |
| [Tumblr への投稿](docs/tumblr.md) | 見ている投稿をそのまま流す |
| [出口の分離](docs/operations.md) | 取得だけ専用回線から出す |

## 開発

```bash
python3 dev/run_all.py      # 検査を全部走らせる（これが通らないものは出さない）
npm i && npm run css        # 見た目を直したとき。生成物はコミットする
```

**サーバ側では CSS をビルドしない**（Node を置かない）。
詳しくは [docs/development.md](docs/development.md)。

## 秘密情報

- `.env` / `data/` / `ig-data/` / `tools/profiles/` は**コミットしない**
- `data/cookies.txt`、`data/tumblr_accounts.json` は**実質パスワード**。バックアップも取らない
- 実IP・ホスト名は `.env` と手元メモにだけ書く。公開ファイルには置かない

詳しくは [docs/security.md](docs/security.md)。

## ドキュメント

| | |
|---|---|
| [docs/operations.md](docs/operations.md) | 運用・トラブル対応・画像メンテ・クッキー収集 |
| [docs/instagram.md](docs/instagram.md) | Instagram |
| [docs/threads.md](docs/threads.md) | Threads（テスト中） |
| [docs/notify.md](docs/notify.md) | n8n 通知 |
| [docs/tumblr.md](docs/tumblr.md) | Tumblr 投稿 |
| [docs/development.md](docs/development.md) | 検査・ファイル構成・スキーマ |
| [docs/design-notes.md](docs/design-notes.md) | 設計メモ（なぜこうなっているか） |
| [docs/security.md](docs/security.md) | 秘密情報の扱い |
| [docs/retire-ig-ray.md](docs/retire-ig-ray.md) | IG-Ray を畳んだときの手順（記録） |

## 注意点

- twscrape は X の内部 API を叩くので、**X 側の仕様変更で突然動かなくなる**。
  壊れたことに気づけるよう Status に出るようにしてある
- 取得用の垢が弾かれたら、クッキーを入れ直す（`add-cookies`）か
  `relogin` / `reactivate` を試す。取得失敗は Status のログに出る
- 取得は控えめに。間隔を詰めても増えるのは失敗だけ
- 公開を前提にしていない。外に出すならリバースプロキシ側で認証をかけること
