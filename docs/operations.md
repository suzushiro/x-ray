# 運用

動かし始めたあとの話。困ったときはまず `/status`（状態）の画面を見る。
ここはその画面で分からなかったときの手当てと、定期的にやる作業。

← [README に戻る](../README.md)

---

## 多重起動の防止

cron のスクレイプは `flock -n` で保護している。前回の実行がまだ終わっていなければ
その回はスキップされる。

これが無いと、1回の実行が詰まったときに15分ごとにプロセスが積み上がり、
SQLite が `database is locked` で全滅する（実際に35重起動まで積んだことがある）。

所要時間の目安は 87アカウントで約5分半。15分間隔には収まっている。
増やす場合は `docker compose exec worker python -c "
import subprocess, time; t=time.time(); subprocess.run(['python','scraper.py']);
print(time.time()-t)"` で測っておくとよい。

### database is locked が出たら

まず所有者を疑う。`docker compose run` を使うと root でファイルが作られることがあり、
以降 worker が書けなくなる。

```bash
ls -la data/*.db*                              # 所有者を確認
sudo chown $(id -u):$(id -g) data/*.db*        # ずれていたら直す
docker compose restart worker
```

スクレイプ開始時に書き込み可否を検査しているので、権限がずれていれば
`database is locked` ではなく明示的なメッセージで停止する。

コンテナ内の実行中プロセスは以下で確認できる（`ps` は入っていない）。

```bash
docker compose exec worker sh -c 'ls /proc/[0-9]*/cmdline | while read f; do tr "\0" " " < $f; echo; done | grep scraper'
```

## 運用Tips

- **ログ確認**: `docker exec -it x-ray-worker tail -f /var/log/scraper.log`
- **状態確認画面**: `http://<host>:<WEB_PORT>/status` でアカウントごとの最終取得時刻・エラー履歴が見れる
- **再ログインが必要になったら**: `docker exec -it x-ray-worker python scraper.py relogin`
- **監視対象を増やしたい・編集したい**:

  **方法A: Web UI（推奨）** — `http://<host>:<WEB_PORT>/manage` の管理ページから
  アカウントの追加・削除ができる。追加は即DBに反映され、`data/accounts.json` にも保存される。

  **方法B: accounts.json を直接編集** — `data/accounts.json` を編集して `docker compose restart worker`。
  ```json
  {
    "categories": ["art", "gadget", "..."],
    "accounts": [
      {"screen_name": "example_user", "display_name": "表示名", "categories": ["art"]}
    ]
  }
  ```

  - `screen_name`: Xのユーザー名（`@`は付けない）
  - `display_name`: 画面に表示される名前（日本語OK）
  - `categories`: タブ分類用カテゴリ。新カテゴリを使う場合は `categories` 配列にも追記する

  監視対象マスタは `data/accounts.json` で一元管理される（`seed_accounts.py` の `ACCOUNTS_FALLBACK`
  は accounts.json が存在しない場合の初期データとしてのみ使用される）。

- **クッキー更新**: `http://<host>:<WEB_PORT>/manage` の管理ページからブラウザで貼り付けて更新できる。
  更新後、サーバーで `docker exec -it x-ray-worker python scraper.py add-cookies` を実行して反映。

- **取得間隔を変えたい**: `Dockerfile.worker` の cron 設定（デフォルト `*/15 * * * *` = 15分おき）を編集してrebuild。
  垢数に余裕があるので10分程度まで縮められるが、5分以下はbot検知リスクが上がる。

## 取得が黙って止まったことに気づく

出口IPの判定で **12日間**、取得が1件も走っていなかったことがある。
そのとき入れたのは「出口の異常を `scrape_log` に残す」で、
**原因を1つ塞いだだけ**だった。想定していない死に方は必ず残る。

そこで**原因に依存しない見張り**を別に置いている。
最後に取得できた時刻だけを見て、`SCRAPE_STALE_HOURS`（既定3時間）を
超えていたらトップに赤いバナーを出す。15分巡回なので12回ぶん空いた計算。
`0` で無効。

**止まっているときは「✓ 正常稼働中」を出さない。** 止まっているのに緑が
出続けるのが、気づけなかった原因そのものだった。

### 成功ログが刈られていても気づく

`scrape_log` は `SCRAPE_LOG_RETENTION_DAYS`（既定7日）で刈られる。
素直に「最後の成功ログ」だけを見ると、**7日以上止まったときに
成功ログごと消えて「何も無い＝正常」に見える**。一番警告が要る場面で黙る。

そのため成功ログが1件も無いときは、保存済みツイートの `fetched_at` で
代用する。この経路で判定したときはバナーに
「実行ログが残っていないほど長く止まっています」と添える。

IG-Ray 側も同じ見張りを持っているが（向こうは24日気づかなかった）、
この刈られたときの代用は X-Ray 側で足したもの。

## 全滅が続いたときの待機（v54）

15分ごとに回しているので、Xの仕様変更やクッキー失効で全滅し始めると、
失敗したまま延々と叩き続ける。叩き続けるほど弾かれやすくもなるので、
**1回の実行で1件も取れなかったら次回以降の間隔を空ける。**

- 連続 n 回の全滅で `15 * 2^(n-1)` 分あける（15 / 30 / 60 / 120 …）
- `SCRAPE_BACKOFF_MAX_MIN`（既定 240）で頭打ち
- **1件でも取れたら即解除**。部分的な失敗では待たない
- 記録は `scrape_log` の擬似アカウント `__run__`（`run_ok` / `run_error`）

擬似アカウント（`__run__` / `__egress__`）は「エラーが続いているアカウント」の
一覧には出さない。一覧に出す条件は `NOT_PSEUDO_SQL` 一箇所にまとめてある。
`LIKE` だと `_` がワイルドカードで `ESCAPE` 指定が必要になるので `GLOB` を使う
（そのエスケープを書き損じてトップページを500にしたことがある）。

## 画像メンテナンス用スクリプト（v59 で検査を入れた）

```bash
docker exec -it x-ray-worker python diagnose_images.py          # 読むだけ
docker exec -it x-ray-worker python repair_images.py --dry-run  # 確認
docker exec -it x-ray-worker python repair_images.py            # 実行
docker exec -it x-ray-worker python dedupe_images.py --dry-run
docker exec -it x-ray-worker python dedupe_images.py
```

**この3本はDBを書き換え、ファイルを消し、ハードリンクに置き換えるのに、
検査が1つも無かった**（カバレッジ 0%）。リポジトリで一番危ないコードが
一番検査されていない状態だった。`dev/image_tools_check.py` を入れて
84〜89% まで上げた。その過程で2つ出てきた。

### dedupe → キャッシュ削除 の順で動かすとローカル保存を失っていた

**mtime は inode の属性**なので、キャッシュ側のファイルを永続側へ
ハードリンクすると、キャッシュ側の見かけの日付が永続側のもの（＝古い）に
なる。実測した連鎖:

1. bob のキャッシュ画像は0日前
2. `dedupe_images.py` が alice の永続画像（400日前）へリンク
   → bob 側の mtime が **400日前**になる
3. 保持30日の `cleanup_cache()` が削除。**解放量は0バイト**
   （他の名前が inode を掴んでいるので実データは減らない）
4. `sync_db_paths()` は**ファイル名が違う**ので実体を見つけられず、
   bob のパスが `None` になる

結果、**ディスクを1バイトも節約せずにローカル保存を捨てる。** 実体は
`/images/alice_1_1.jpg` として残っているのに、bob の投稿はどのローカル
ファイルも指さなくなる。元が消えても残すためのアーカイブなので実害。

直し方は「実体を共有している（`st_nlink > 1`）ファイルは消さない」。
消しても得が無く、DBのパスだけが切れるので。残した件数は
`kept_shared` として CLI と `/storage` に出す（黙って残すと
「消えていない」と見える）。

mtime が古くなること自体は直せない。inode の属性なので、2つの名前で
別々の日付を持つことができない。

### repair が手動削除済みの画像を取り直していた

墓標（`deleted_media`）は「その画像は二度と表示も取得もしない」という
約束で、`scraper.py` の通常経路は見ている。`repair_images.py` だけ
見ていなかった。

手動削除するとその枠のパスは `None` になり、repair は `None` を飛ばすので
**自分の投稿では発火しない**。効くのは「別の投稿が同じ画像URLを参照して
いて、そちらのファイルが失われた」場合。表示は `format_tweet` が墓標で
伏せるので画面には出ないが、消したはずの画像を取り直してディスクに置く。

## 画像削除

投稿の画像にホバーすると出る 🗑 ボタン、またはギャラリーの各画像から削除できる。
**サーバー上の実ファイルも消える。復元不可。**

削除すると:

- 実ファイル（`/data/images` と `/data/cache`）を削除
- `deleted_media` テーブルに墓標を残す
- `tweets` / `bookmarks` の `local_media_json` の該当箇所を `None` にする
- 元の投稿には「画像N枚を削除しました」と表示される
- ギャラリーからも消える
- **次回スクレイプで再ダウンロードされない**（墓標が残る限り永久に）

### 設計上の注意

- 墓標のキーは **画像のリモートURL**。これによりブックマーク側、同じ画像を含む
  別の投稿、再スクレイプのすべてに一括で効く。
  `local_media_json` を `None` にするだけでは表示がリモートURLへフォールバックして
  画像が戻ってしまうため、墓標が必須
- dedupe でハードリンク共有されているファイルは、**他からの参照が残っている間は
  実ファイルを消さない**（`still_referenced` で返る）。最後の参照が消えた時に削除される
- API: `POST /api/media/delete` に `tweet_id` + `index`（1枚）または
  `tweet_id` + `all=1`（投稿の画像全部）

## スクレイピング出口の分離（任意）

IPレピュテーションが落ちた時にメイン回線を巻き込まないよう、スクレイピングの出口を
別回線やVPNに逃がせる。使わない場合は `PROXY_URL` を空にしておけば素通しになる。

`.env` に設定する。

```
PROXY_URL=http://<プロキシのアドレス>:<ポート>
EXPECTED_EGRESS_IP=<想定する出口のグローバルIP>
```

worker にのみproxy環境変数が渡る（web はスクレイピングしないため不要）。
大文字・小文字の両方と、twscrape専用の `TWS_PROXY` を設定している。

### 出口の確認

```bash
docker compose exec worker curl -s https://ifconfig.me     # 想定IPが返ればOK
docker compose exec worker python scraper.py check-egress  # 想定IPと自動照合
```

`EXPECTED_EGRESS_IP` を設定していると、**スクレイプ開始前に自動で出口を照合する**。
設定漏れで気づかずメイン回線から出続けるのを防ぐため。無効化するには空にする。

想定と違ったときは、proxyを外した出口IPと比べて切り分ける。

| 状況 | 判定 | 動作 |
|---|---|---|
| proxy経由と直接の出口が**違う** | proxyは効いている。回線側のIPが変わっただけ | **続行**し、警告を記録 |
| proxy経由と直接の出口が**同じ** | proxyを迂回している（分離が崩れた） | **中止** |
| proxy環境変数が未設定 | 分離されていない | **中止** |
| 直接の出口IPが取れない | 判定できない | 安全側に倒して**中止** |

住宅向け回線はグローバルIPが変わることがあり、そこで毎回中止すると
**取得が死んだことに誰も気づけない**（実際に12日間止まった）。そのため、
分離が効いていることが確認できたときは続行し、警告だけ残す。

警告・中止はどちらも `scrape_log` に記録され、トップ画面のバナーと `/status` に出る。
`.env` を直したあとバナーを消すには:

```bash
docker compose exec worker python scraper.py clear-egress-log
```

### 注意点

- ホストがIPv6グローバルを持つ場合、proxy環境変数を設定していないコンテナはIPv6で
  メイン回線から出る。**設定漏れが分離の抜け穴になる**ので、プロキシ側でIPv6を
  無効化しておくとよい
- curl-cffi（twscrape）も urllib（画像DL）も標準のproxy環境変数を尊重することは実測済み
  （大文字・小文字の両方、`NO_PROXY` の除外も動作確認）
- 出口のグローバルIPが変わったら `.env` の `EXPECTED_EGRESS_IP` を更新する

## クッキー収集ツール（tools/）

`F12 → ストレージ → コピー → タブ区切りで貼る` の手作業を置き換える。
ブラウザが必要なのでコンテナには入らない（Dockerfile は `app/` のみ COPY）。
GUI のあるマシンで動かすことを想定。

### 準備

```bash
cd tools
pip install -r requirements-harvester.txt
playwright install chromium
cp accounts.example.txt accounts.txt && vi accounts.txt          # 1行1ユーザー名（cookies.txt のユーザー名と一致させる）
```

### 使い方

```bash
# 初回。垢ごとにブラウザが開くので手でログインする
python cookie_harvester.py --out ../data/cookies.txt

# 2周目以降。プロファイルが生きているので無操作で取り直せる
python cookie_harvester.py --refresh --out ../data/cookies.txt

# 別マシンから <host> の web に直接反映
python cookie_harvester.py --refresh --push http://<host>:<WEB_PORT>

# 書き込まずに状態だけ見る（期限切れ検知）
python cookie_harvester.py --check

# 切れた垢だけ入れ直す
python cookie_harvester.py --only 取得用の垢3
```

ログイン操作は人間がやる（パスワードはスクリプトに渡さない）。
垢ごとに `tools/profiles/<username>/` へセッションが永続化されるため、
2回目以降はログイン画面が出ない。

### 挙動のポイント

- 一部の垢だけ取得できた場合、残りは**前回の cookies.txt の値を維持**する。
  生きているセッションを巻き込んで消さないため。前回値が無い場合は中止（`--force` で強行）
- `--out` 指定時は上書き前に `.bak` を作り、パーミッションを 600 にする
- `tools/profiles/` はログインセッションの実体。`.gitignore` 済み。バックアップにも含めないこと
- 終了コード: `0` 全垢OK / `1` 要ログインあり・POST失敗 / `2` アカウント0件 / `3` playwright 未導入

## Firefox 拡張（extension/）

Firefox の **コンテナ（Multi-Account Containers）** ごとに X のクッキーを集めて、
ボタン1発で `/api/cookies/update` に送る。7垢を1ウィンドウにログインしたまま維持できるので、
プロファイルを切り替えて回る必要がない。

`auth_token` は **HttpOnly** なので `document.cookie` やブックマークレットからは読めない。
拡張の `browser.cookies` API 経由でのみ取得できる。

### 導入

1. Firefox に Multi-Account Containers を入れ、垢ごとにコンテナを作る
   （コンテナ名を X のユーザー名と同じにしておくと設定が楽）
2. 各コンテナで x.com にログインしておく
3. 拡張を読み込む
   - お試し: `about:debugging#/runtime/this-firefox` →「一時的なアドオンを読み込む」→ `extension/manifest.json`
     （**再起動で消える**）
   - 恒久: AMO で unlisted 署名を取って `.xpi` をインストール。
     または Developer Edition / ESR で `xpinstall.signatures.required=false`
4. 拡張の設定を開き、サーバーURL（例 `http://<サーバー>:<WEB_PORT>`）と
   コンテナ→ユーザー名の対応を設定する。「コンテナ名をそのまま垢名にする」で一括入力できる

### 使い方

ツールバーのアイコンを押すと、コンテナごとの状態（OK / 要ログイン）と
`auth_token` の残り日数が一覧で出る。

- **送信** — `merge=1` で POST。取得できなかった垢の行はサーバー側で維持される
- **コピー** — cookies.txt 形式でクリップボードへ（手で貼りたい時用）
- **再取得** — 読み直し

トークンは拡張のストレージに保存しない。欠落検知のためにユーザー名だけ記録する。

## /api/cookies/update の merge

`merge=1` を付けて POST すると、送った行だけをユーザー名単位で上書きし、
送らなかった垢の行はそのまま残す。一部の垢しか取得できなかった時に、
生きているセッションを巻き込んで消さないため。

レスポンス: `{ok, count(合計), updated(今回更新), kept(維持), merged, previous}`

`merge` 無しは従来どおり全置き換え。`manage` 画面のフォームにはチェックボックスがあり、
既定は merge（貼った垢だけ更新）。外すと全置き換えになり、確認ダイアログが出る。

## 動画（v77）

Xの動画は、**再生ボタンを押したときだけ**落とす。押されない動画に
ディスクを使わないため。落としたものはギャラリーの「動画」タブに並び、
そこから再生と削除ができる。

| | |
|---|---|
| 置き場 | `CACHE_DIR/videos`（既定 `/data/cache/videos`） |
| 1本の上限 | `VIDEO_MAX_MB`（既定200MB）。超えるものは落とさない |
| 合計の上限 | `VIDEO_CACHE_MAX_GB`（既定5GB） |
| あふれたとき | **最後に見てから**いちばん経ったものから消える |
| 消したあと | また再生ボタンを押せば落とし直せる |

画像のキャッシュ掃除（`cleanup_cache`）は `CACHE_DIR` 直下しか見ないので、
`videos/` の中には触らない。動画は上限だけで管理する。

### なぜ web が外に出るのか

画像は worker が巡回のついでに落とすが、動画は「押した瞬間」に要る。
worker に頼むと**次の巡回まで最大15分待つ**ことになり、再生ボタンとして
成立しない。そこで web も外に出るようにした（v77）。

出る先は `video.twimg.com` だけで、**取得用プロキシを通す**
（X側と同じ `PROXY_URL`）。web に別のプロキシ設定を書くと、回線のIPが
変わったときに片方だけ直して分離が崩れるため、変数は1つに寄せてある。
`dev/egress_check.py` と `ig-app/dev/egress_check.py` が、web にプロキシが
渡っていることと、それが `PROXY_URL` であることを見ている。

### v77 より前に取り込んだ投稿

mp4のURL（`variants`）を保存していなかったので、**押しても落とせない**。
その場合は今までどおり「Xで再生 ↗」でXへ飛ぶ。落とせるようにするには、
その投稿を取り込み直す必要がある（さかのぼり取得）。
