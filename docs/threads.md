# Threads の取得（テスト中 / v80-b2）

[README に戻る](../README.md)

**手で動かして、取れるかを確かめるための版。** 定期取得はせず、画面にも出ない。
X と IG の取得・DB・画面には触れない（別イメージ・別DB・別フォルダ）。

## 取れるもの

| | |
|---|---|
| 投稿 | 本文・画像・動画・いいね等の数 |
| スレッドの続き | 親子関係つき |
| 返信 | 返信先の投稿とセット |
| リポスト | 元の投稿者のまま、リポストした時刻で |
| 引用 | 引用元の本文と画像も |

各タブの最初の数件だけ（2026-12-30 の実機では4件ずつ）。過去へのさかのぼりは無い。

## 注意

- Threads のログインは **Instagram のアカウントと一体**。ここで制限を受けると、
  同じアカウントを使う IG の取得も止まりうる。
- ログインも、取得と**同じ出口（プロキシ）**から行う。
  出口が違うと本人確認を求められやすい。
- 「打ち切りました」と出たら、**すぐ試し直さない**。

## 準備

```bash
mkdir -p th-data && chmod 700 th-data
docker compose --profile th-tools build th-scrape
docker compose run --rm th-ipcheck
```

`match` か `proxy_ip_changed` なら進んでよい。`unchecked` は
`.env` の `EXPECTED_EGRESS_IP` が空という意味で、出口を確かめていない。

`th-data` は先に自分で作る。Docker に作らせると持ち主が root になり書けない。

## 1. ログインなしで様子を見る

```bash
docker compose run --rm th-scrape ユーザー名 --anon --diag
```

`--diag` は保存せず、取れ方だけを出す。クッキーなどの秘密の値は出ない。
（投稿の冒頭とユーザー名は出る。）

## 2. ログインして様子を見る

1. プロキシを通したブラウザで **threads.com** を開いてログインする
   （instagram.com のクッキーは使えない）
2. Netscape 形式の cookies.txt で書き出し、`th-data/cookies.txt` に置く
3. 取り込んで、元のファイルを消す

```bash
chmod 600 th-data/cookies.txt
docker compose run --rm th-import-cookies && rm th-data/cookies.txt
docker compose run --rm th-scrape ユーザー名 --diag
```

## 3. 保存する

```bash
docker compose run --rm th-scrape ユーザー名            # 本文だけ
docker compose run --rm th-scrape ユーザー名 --media    # 画像と動画も
```

1回に5人まで。タブを絞るなら `--tabs threads`（`threads,replies,reposts`）。

保存先は `th-data/threads.db` と `th-data/media/`。
`th-data/session.json` は**パスワード同等**なので、控えも共有もしない。

## 実機で確かめたこと（2026-12-30・1アカウント）

- ログインなしでもありでも、**3つのタブで同じ投稿が取れた**
- 投稿は画面の HTML に入っていて、裏の問い合わせは使わずに済んだ
- 動画だけは CDN の中で転送される（b1 で失敗、b2 で対応）

引用と、スレッドの続きは、試したアカウントに無かったので未確認。

## うまくいかないとき

| 表示 | 意味 |
|---|---|
| ログイン画面に戻された／無効にされた | クッキーを取り直す |
| 本人確認を求められている | ブラウザで threads.com を開いて済ませる |
| アクセス過多（429） | 24時間空ける |
| 問い合わせが断られた | Threads の内部IDが変わった可能性。コード側の対応が要る |
| 保存できず（CDN 以外の行き先: …） | 動画の転送先が想定外。表示されたホスト名を見て対応する |
| 投稿・プロフィールが読めませんでした | 画面の形が違う。`--diag` の出力で調べる |

## やめるとき

```bash
rm -r th-data
docker image rm x-ray-th-worker
```

## 仕組み

プロフィールの画面をふつうに開き、HTML に埋まっている投稿を読む。
無ければ、その画面が使う問い合わせを1回だけ送る。先に画面を見るのは、
ブラウザの動きに近く、Threads の内部IDが変わっても壊れにくいため。

問い合わせの予備の値は
[kayetsx/threads-web-api](https://github.com/kayetsx/threads-web-api)（MIT）が
2026-10 に記録したもの。ページに新しい値が書かれていればそちらを使う。
