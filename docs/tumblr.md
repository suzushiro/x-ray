# Tumblr への投稿

X-Ray で見ている投稿を、そのまま Tumblr へ流す。API を直接叩く方式。

← [README に戻る](../README.md)

---

## Tumblr投稿（API直接 / 推奨）

`.env` に Tumblr のアプリキーを設定すると、確認画面から**そのまま投稿できる**。
画像はローカルファイルを直接アップロードするので、**外部公開（トンネル）は不要**。
複数アカウント（メイン/サブ）の切り替えと、下書き保存の切り替えができる。

### セットアップ

1. https://www.tumblr.com/oauth/apps でアプリを登録する
   - コールバックURL と OAuth2リダイレクトURL は `http://localhost:8765/callback`
   - 発行された Consumer Key / Secret を `.env` に入れる

```
TUMBLR_CONSUMER_KEY=xxxx
TUMBLR_CONSUMER_SECRET=yyyy
```

2. アカウントごとに認可する（1回だけ。OAuth1のトークンは失効しない）

```bash
cd tools
pip install -r requirements-tumblr.txt
export TUMBLR_CONSUMER_KEY=xxxx TUMBLR_CONSUMER_SECRET=yyyy

python tumblr_auth.py --label main --out ../data/tumblr_accounts.json
python tumblr_auth.py --label sub  --out ../data/tumblr_accounts.json   # 別アカウントでログインして許可

python tumblr_auth.py --list --out ../data/tumblr_accounts.json         # 確認
```

ブラウザが開くので、そのラベルで使いたいアカウントでログインして許可する。
別々のTumblrアカウントでも、ラベルを分ければ両方登録できる。

3. `docker compose up -d web`

`data/tumblr_accounts.json` には**アクセストークンが入る**。gitignore 済み。
バックアップにも含めないこと。

### 使い方

投稿カードの `t` ボタン → 確認画面で画像・投稿先・キャプション・タグを決めて「投稿する」。
トップ・検索・アカウント別ページに加えて、**ブックマーク一覧からも投稿できる**
（元ツイートが `tweets` から消えていても、ブックマークに残っていれば投稿できる）。

- **画像は複数選べる。** 既定で全選択。サムネのクリックで個別に外せる。
  バッジの数字はTumblrに添付される順序（選んだ順）
- 「全解除 / 全選択」でまとめて切り替えられる
- **一定枚数以上を選ぶと自動的に下書きになる**（既定3枚、`TUMBLR_DRAFT_THRESHOLD` で変更）。
  枚数の多い投稿を一旦人の目に通すための安全弁。チェックを手で操作すれば
  以降その投稿では自動判定しない
- 「下書きとして投稿する」がONだとボタンは「下書きに保存」に変わる
出典はXの元投稿になる。

センシティブな画像をサブに投げてメインからリブログする運用なら、
投稿先で `sub` を選んで投稿し、リブログはTumblr側で行う。

### タグの変換

カテゴリ名がそのままタグになるが、内部名をそのまま使いたくないものは
`.env` の `TUMBLR_TAG_MAP` で置き換えられる（既定は `{"ギャル":"girl"}`）。

```
TUMBLR_TAG_MAP={"ギャル":"girl","R18":"nsfw","news":""}
```

空文字を指定するとそのカテゴリはタグにしない。確認画面で手直しもできる。

### キャプションとタグを投稿主ごとに覚える

同じ人の投稿を上げるたびに同じ編集をやり直さずに済むよう、**投稿が成功したときの
キャプションとタグを、Xの投稿主ごとに覚えておく**（`tumblr_presets` テーブル）。
次に同じ投稿主の投稿でtボタンを押すと、既定値（ハンドル名＋カテゴリ）ではなく
前回の内容が入った状態で開く。

- キーは**Xの投稿主**。Tumblrのメイン／サブは問わず共通
- 覚えるのは**キャプション本文だけ**。投稿時に付く元ポストへのリンクは
  投稿ごとに違うので保存せず、毎回その投稿のURLから付け直す
- 投稿が**失敗したときは覚えない**（次回それが出てくると紛らわしいため）
- キャプション欄の「既定に戻す」で、覚えている内容を捨てて
  ハンドル名＋カテゴリに戻せる
- 覚えた内容はページを開いた時点でまとめて読み込む。tボタンを押してから
  取りに行くと、モーダルが開いたあとに値が書き換わって入力と競合する

ブックマークにしか残っていない投稿でも、`bookmarks.screen_name` から
同じように投稿主を引く。

### 注意

- レート制限は1日250投稿・250画像アップロード。手動投稿では当たらない
- `TUMBLR_CONSUMER_KEY` が未設定なら投稿ボタンは出ない。
  旧方式（共有リンク／トンネル）へのフォールバックは v54 で無くなった

## Tumblrプリセットの引き継ぎ（v54）

ig-ray 側に覚えてあったキャプション／タグは、**web 起動時に一度だけ**
X-Ray の `tumblr_presets` に取り込む。済み印は `app_meta` に残す。

以前は `/api/tumblr/presets` が毎回 ig-ray のDBを読んで穴埋めしていた。
その作りには2つ問題がある。

- X-Ray 側で消したプリセットが、ig-ray 側に残っていると次回復活する
- ig-ray のDBを外した日に、覚えていた内容がまとめて消える

ig-ray はもうメンテしないので、取り込みは一度で終わらせ、
以後は X-Ray 側だけを見る。

## Tumblr共有（トンネル方式）— v54 で撤去

かつて `/share` `/share-img` `/api/share/prepare` を外部公開し、Tumblr の
シェアツールに画像URLを拾わせる方式があった。API方式に一本化した時点で
投稿ボタンからは呼ばれなくなっていたが、**ルートとテーブルだけが残り、
X-Ray で唯一の外部公開面を開いたままにしていた。** v54 で以下を撤去した。

- ルート `/share/<token>` `/share-img/<token>/<n>` `/api/share/prepare`
- テーブル `share_tokens`（既存DBからも `DROP` する。中身は一時トークンのみ）
- 環境変数 `PUBLIC_SHARE_BASE_URL` `PUBLIC_SHARE_HOST` `SHARE_TOKEN_TTL_MIN`
- `app/templates/share.html` / `dev/share_check.py` / `deploy/`

撤去後は X-Ray に外部公開が必要なルートが**ひとつも無い**。
cloudflared やリバースプロキシは Tumblr 投稿のためには要らない。
`dev/route_check.py` が「`/share*` が404であること」「`share_tokens` が
無いこと」を検査しているので、うっかり復活すると落ちる。

## フォームが閉じる条件（v78）

閉じるのは **× / キャンセル / 投稿成功** の3つだけ。

以前は Escape でも閉じていた。ところが**画像を開いた状態から投稿フォームを
出すことが多く**、ライトボックスを閉じるつもりで押した Escape で、
書きかけのキャプションごと消えていた。

いまは Escape を**飲み込む**。閉じないが、裏のライトボックスにも流さない
（流すと、フォームは開いたまま裏だけ閉じて画面がちらつく）。
背景クリックでも閉じない。投稿に失敗したときも開いたままで、
書いた内容はそのまま残る。

`dev/tumblr_check.py` が、tmbClose を呼んでいる箇所が意図した3つだけか、
Escape が閉じずかつ飲み込んでいるかを見ている。
