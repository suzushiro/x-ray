#!/usr/bin/env python3
"""
insta-ray / app/make_session.py

対話ログインしてセッションファイルを /data/sessions/ に作る。

これまで docker run の長い一行野郎でやっていた作業をスクリプト化したもの。

    docker compose run --rm login

パスワードは受け取ってそのまま instaloader に渡すだけで、
ファイルにも環境変数にも残さない。
"""

import getpass
import os
import sys

import config

SESSION_DIR = config.env("SESSIONS", "/data/sessions")


def main():
    import instaloader
    from instaloader.exceptions import (
        BadCredentialsException,
        TwoFactorAuthRequiredException,
        ConnectionException,
        InvalidArgumentException,
    )

    user = config.env("LOGIN_USER", "").strip()
    if not user:
        user = input("Instagram ユーザー名: ").strip()
    if not user:
        print("ユーザー名が空です。")
        return 2

    os.makedirs(SESSION_DIR, exist_ok=True)
    session_file = os.path.join(SESSION_DIR, f"session-{user}")

    if os.path.exists(session_file):
        ans = input(f"{session_file} は既にあります。上書きしますか [y/N]: ")
        if ans.strip().lower() not in ("y", "yes"):
            print("中止しました。")
            return 0

    L = instaloader.Instaloader(quiet=True, sleep=True,
                               download_pictures=False, download_videos=False,
                               download_video_thumbnails=False,
                               save_metadata=False)

    proxy = config.env("PROXY", "")
    if proxy:
        L.context._session.proxies = {"http": proxy, "https": proxy}
        print(f"プロキシ経由: {proxy.split('@')[-1]}")

    passwd = getpass.getpass(f"{user} のパスワード（表示されません）: ")

    try:
        L.login(user, passwd)
    except TwoFactorAuthRequiredException:
        code = input("2FA コード: ").strip()
        try:
            L.two_factor_login(code)
        except Exception as e:
            print(f"2FA 失敗: {e}")
            return 1
    except BadCredentialsException:
        print("ユーザー名かパスワードが違います。")
        return 1
    except (ConnectionException, InvalidArgumentException) as e:
        print(f"ログイン失敗: {e}")
        print("チャレンジ要求が出ている場合は、先にブラウザでログインして消化してください。")
        return 1
    finally:
        del passwd

    # 作った直後に有効性を確かめる。ここで通らないセッションは保存しても無駄。
    # **test_login() は使わない。** 叩く先（旧式 query_hash）が 2026-10 に
    # 廃止されていて、有効なセッションでも必ず失敗する。巡回と同じ経路
    # （自分の投稿の1ページ目）で確かめる。
    import ig_scraper as igs
    ok, err = igs.verify_session(L, user)
    if not ok:
        print(f"ログインはできましたが、投稿を引けませんでした: {err}")
        print("セッション自体は保存しますが、diag で確認してから使ってください。")
    else:
        print(f"ログイン確認: {user} の投稿を引けました")

    L.save_session_to_file(session_file)
    os.chmod(session_file, 0o600)
    print(f"保存しました: {session_file}")
    print("（このファイルはパスワード同等の価値があります。取り扱い注意）")

    # 通ったのなら、巡回の待機も解除する。
    # ここを呼ばないと「セッションは直したのに次の巡回まで止まったまま」になる。
    if ok:
        try:
            import db
            conn = db.connect()
            try:
                n = db.clear_login_backoff(
                    conn, "ログインし直して検証に通りました")
                if n:
                    print(f"ログイン失敗の連続（{n}回）を解除しました。"
                          "次の巡回から通常どおり取得します。")
            finally:
                conn.close()
        except Exception as e:
            print(f"※ 待機の解除に失敗しました（巡回は次の成功で自動的に戻ります）"
                  f": {type(e).__name__}: {e}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
