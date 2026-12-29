# 秘密情報の扱い

**ここだけは守る。** 公開リポジトリに出してよいものと、手元に置くものの分け方。

← [README に戻る](../README.md)

---

## 設定と秘密情報

環境ごとの値は `.env` に置く。`docker compose` が自動で読み込む。

```bash
cp .env.example .env
vi .env
```

リポジトリに含めないもの（`.gitignore` 済み）:

- `data/` — **クッキー（生きたセッショントークン）**・DB・保存画像
- `ig-data/` — IGのアーカイブ（DB・画像・ログインセッション）
- `th-data/` — Threads のDB・画像・ログインセッション（v80-b1）
- `.env` — IPアドレスなど環境固有の値
- `tools/profiles/` — ブラウザのログインセッション
- `dev/secrets.local.txt` — 公開ファイルに混ざってはいけない語の一覧
- `data/accounts_fallback.json` — 監視対象の初期データ（任意）

`docker-compose.yml` には実IPを書かず、`${PROXY_URL}` のように `.env` を参照させること。

環境固有の手順や構成のメモは `NOTES.local.md`（`.gitignore` 済み）に置いている。
公開リポジトリに含めたくない実IP・ホスト名・監視対象などはそちらに書く。

### 公開ファイルの走査（v54 で作り直した）

`dev/egress_check.py` が、ツリーのテキストファイル全部を走査して
実ホスト名・実IP・実アカウント名が混ざっていないかを見る。

```bash
cp dev/secrets.local.example.txt dev/secrets.local.txt
vi dev/secrets.local.txt        # 実際の値を1行1語で書く
cd dev && python egress_check.py
```

`secrets.local.txt` が無くても、RFC予約外の IPv4 らしき文字列は
一般形で検知する（オクテットが0-255かを見るので、SVGのパスデータや
`Chrome/124.0.0.0` のようなバージョン表記は拾わない）。

**v54 でこの仕組みを作り直した理由。** それまでは

1. 禁止語リストを `dev/egress_check.py` に**直接書いていた**。
   公開ファイルを検査するスクリプト自身が、実ISP名・実ホスト名・実IP・
   実アカウント名を全部並べて公開していた（検査する側が漏らしていた）。
2. 走査対象を**ファイル名の手書きリスト**で持っていた。そのリストに
   載っていない `app/seed_accounts.py` に監視対象62件がベタ書きされたまま、
   `app/templates/manage.html` と `ig-app/dev/` に実アカウント名が残ったまま
   通っていた。

名簿を手で保つ方式だと、新しいファイルは必ず検査の外から生まれる。
いまは「ツリー全部を見て、秘密の語は別ファイルから読む」形にしてある。

### 監視対象の置き場所

真のマスタは `data/accounts.json`（`.gitignore` 済み）。追加・編集は
`/manage` 画面から行う。`app/seed_accounts.py` の `ACCOUNTS_FALLBACK` は
**空**にしてある（以前は実アカウント62件がここに残っていた）。

`accounts.json` が無い状態で初期データを入れたいときだけ、
`data/accounts_fallback.json` を同じ形式で置く。

```json
{"accounts": [{"screen_name": "jack", "display_name": "Jack",
               "categories": ["news"]}]}
```
