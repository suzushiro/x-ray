# Threads の取得（テスト中 / v80-b3）

[README に戻る](../README.md)

取得と保存だけの段階で、**画面にはまだ出ない**。
X と IG の取得・DB・画面には触れない（別イメージ・別DB・別フォルダ）。

## 2つの取り方

| | 定期巡回 | 深堀り |
|---|---|---|
| 目的 | 新しい投稿を拾う | 過去の投稿をさかのぼる |
| ログイン | **使わない** | 使う |
| 動かし方 | 常駐（3時間ごと） | 手で、1人ずつ |
| 1回の量 | 各タブの最初の数件 | 既定15ページ（1ページ10件ほど） |

ログインを深堀りだけに使うのは、Threads のログインが **Instagram の
アカウントと一体**のため。制限を受けると同じアカウントの IG 取得も止まりうる。
深堀り用は、IG の取得とは別のアカウントが安全。

## 取れるもの

投稿・スレッドの続き・返信（返信先とセット）・リポスト・引用（引用元も）。
画像と動画も保存する（`.env` の `TH_MEDIA` で `image` / `none` に変えられる）。

## 準備

```bash
mkdir -p th-data && chmod 700 th-data
docker compose --profile th-tools build th-scrape
docker compose run --rm th-ipcheck
```

`match` か `proxy_ip_changed` なら進んでよい。`unchecked` は
`.env` の `EXPECTED_EGRESS_IP` が空という意味で、出口を確かめていない。

`th-data` は先に自分で作る。Docker に作らせると持ち主が root になり書けない。

## 監視対象

```bash
docker compose run --rm th-import-ig               # IG の監視対象を取り込む
docker compose run --rm th-targets list
docker compose run --rm th-targets add ユーザー名
docker compose run --rm th-targets remove ユーザー名  # 保存済みの投稿は残る
docker compose run --rm th-targets pause ユーザー名   # 戻すのは resume
```

Threads をやっていない人は、3回続けて見つからなければ自動で休みになる。
一度でも取れた人と、全員が取れなかった周は数えない。

## 定期巡回

```bash
docker compose --profile th-cron up -d th-cron
docker compose logs -f th-cron
docker compose stop th-cron                        # 止める
```

間隔は `.env` の `TH_INTERVAL`（秒）。前回の時刻を覚えているので、
再起動しても間隔は縮まらない。1回に見えるのは各タブ数件なので、
間に大量に投稿されると取りこぼす。そのときは深堀りで埋める。

## 深堀り

### ログイン情報を入れる（最初と、切れたとき）

1. プロキシを通したブラウザで **threads.com** にログインする
   （instagram.com のクッキーは使えない）
2. Netscape 形式の cookies.txt を `th-data/cookies.txt` に置く

```bash
chmod 600 th-data/cookies.txt
docker compose run --rm th-import-cookies && rm th-data/cookies.txt
```

`th-data/session.json` は**パスワード同等**なので、控えも共有もしない。

### 動かす

```bash
docker compose run --rm th-backfill ユーザー名 --pages 3   # まず少しだけ
docker compose run --rm th-backfill ユーザー名             # 続きから15ページ
docker compose run --rm th-backfill --list                # 進み具合
```

1ページごとに位置を覚えるので、止めても同じコマンドで続きから始まる。
`--tabs threads` で絞る、`--restart` で最初からやり直す。
一度にたくさん読むほど制限を受けやすい。1日1〜2回に分けるのが無難。

## 止まったとき

429・本人確認・ログイン切れなど、**続けると悪化する失敗では、その場で
打ち切って24時間休む**。再起動しても忘れない。

| 休む範囲 | きっかけ |
|---|---|
| 全部 | アクセス過多（429）、ログインなしで弾かれた |
| 深堀りだけ | ログイン切れ・本人確認。クッキーを入れ直すと解ける |

休み中かどうかは `th-targets list` に出る。取り消しは `th-targets clear-rest`
（原因が分かっているときだけ）。

| 表示 | 意味 |
|---|---|
| ログイン画面に戻された／無効にされた | クッキーを取り直す |
| 本人確認を求められている | ブラウザで threads.com を開いて済ませる |
| 問い合わせが断られた | Threads の内部IDが変わり、探し直しても駄目だった。コード側の対応が要る |
| プロフィールが見つかりません | Threads をやっていないか、画面の形が変わった。全員に出るなら後者 |
| 保存できず（CDN 以外の行き先: …） | 動画の転送先が想定外。表示されたホスト名を見て対応する |

1人だけ様子を見るとき:

```bash
docker compose run --rm th-scrape ユーザー名 --diag
```

`--diag` は保存しない。クッキーなどの秘密の値は出ない。`--login` を付けると
ログインして見る。

## 実機で確かめたこと（2026-12-30・1アカウント）

- ログインなしでもありでも、3つのタブで同じ投稿が取れた（各4件）
- 投稿は画面の HTML に入っていて、裏の問い合わせは使わずに済んだ
- 画像と動画の保存。動画は CDN の中で転送される

**未確認**: 定期巡回、深堀り、引用、スレッドの続き。

## やめるとき

```bash
docker compose --profile th-cron rm -sf th-cron
rm -r th-data
docker image rm x-ray-th-worker
```

## 仕組み

プロフィールの画面をふつうに開き、HTML に埋まっている投稿を読む。
無ければ、その画面が使う問い合わせを1回だけ送る（ログイン時のみ）。
先に画面を見るのは、ブラウザの動きに近く、内部IDが変わっても壊れにくいため。

深堀りの続きは問い合わせでしか取れない。使う ID の初期値は
[kayetsx/threads-web-api](https://github.com/kayetsx/threads-web-api)（MIT）が
2026-10 に記録したもので、断られたら、開いているページの JS から
新しい ID を1度だけ探す。
