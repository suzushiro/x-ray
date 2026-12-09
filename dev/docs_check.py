"""
README と docs/ の検査（v72）。

README が開発日誌になっていたので、v72 で「概要＋導入手順」だけに戻し、
経緯は docs/ へ移した。放っておくと**また元に戻る**し、分けたことで
新しい壊れ方が1つ増える: **リンク切れ**と**手順の古び**。

見るのは4つ:

 1. README が短いままか。長くなったら docs/ へ移す合図。
 2. 相対リンクが全部ある先を指しているか（分けた直後が一番壊れやすい）。
 3. docs/ の全部が README から辿れるか（置いただけで誰も辿れない文書を作らない）。
 4. **導入手順に書いたコマンドが実在するか。** ここが古びるのが一番たちが悪い。
    README のとおりに打って動かなければ、ゼロから入れ直せない。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")

fails = []


def check(name, ok, detail=""):
    print(("OK  " if ok else "NG  ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fails.append(name)


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


readme = read("README.md")

# ---------------------------------------------------------------------------
print("\n[1] README は概要のままか")
# ---------------------------------------------------------------------------
lines = readme.splitlines()
check("README が長くなりすぎていない（300行以内）", len(lines) <= 300,
      f"{len(lines)}行")
check("導入手順がある", "## 導入" in readme)
check("ドキュメントの地図がある", "docs/design-notes.md" in readme)

# 日誌に戻っていないか。版番号の見出しが並び始めたら合図
ver_heads = [l for l in lines if l.startswith("#") and re.search(r"v\d\d", l)]
check("見出しに版番号が並んでいない（日誌化の兆候）", len(ver_heads) == 0,
      str(ver_heads[:3]))

# ---------------------------------------------------------------------------
print("\n[2] リンクが生きているか")
# ---------------------------------------------------------------------------
LINK = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")


def links_of(path):
    base = os.path.dirname(os.path.join(ROOT, path))
    out = []
    for target in LINK.findall(read(path)):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        out.append((target, os.path.normpath(os.path.join(base, target))))
    return out


docs = sorted(f for f in os.listdir(os.path.join(ROOT, "docs"))
              if f.endswith(".md"))
check("docs/ に文書がある", len(docs) >= 1, str(docs))

broken = []
for path in ["README.md"] + [f"docs/{d}" for d in docs]:
    for target, full in links_of(path):
        if not os.path.exists(full):
            broken.append(f"{path} → {target}")
check("相対リンクの行き先が全部ある", not broken, str(broken[:4]))

# ---------------------------------------------------------------------------
print("\n[3] 置いただけの文書が無いか")
# ---------------------------------------------------------------------------
linked = {os.path.basename(t) for t, _ in links_of("README.md")}
orphan = [d for d in docs if d not in linked]
check("docs/ は全部 README から辿れる", not orphan, str(orphan))

for d in docs:
    body = read(f"docs/{d}")
    check(f"docs/{d} に戻り道がある", "README.md" in body)

# ---------------------------------------------------------------------------
print("\n[4] 手順に書いたコマンドが実在するか")
# ---------------------------------------------------------------------------
#
# README に書いた `scraper.py <sub>` が本当に受け付ける部分コマンドか。
# 改名したのに手順が古いままだと、ゼロから入れ直せない。
scraper = read("app/scraper.py")
known = set(re.findall(r'sys\.argv\[1\] == "([a-z-]+)"', scraper))
used = set(re.findall(r"scraper\.py ([a-z-]+)", readme))
unknown = sorted(used - known)
check("README の scraper.py の部分コマンドは実在する", not unknown,
      f"知らない: {unknown} / 実在: {sorted(known)}")

# コンテナ名
compose = read("docker-compose.yml")
names = set(re.findall(r"container_name:\s*(\S+)", compose))
used_c = set(re.findall(r"docker exec -it (\S+)", readme))
check("README のコンテナ名は compose にある", used_c <= names,
      f"{sorted(used_c - names)} / {sorted(names)}")

# 設定ファイルの雛形と、README が名前を出している .env の項目
check(".env.example がある", os.path.exists(os.path.join(ROOT, ".env.example")))
env_example = read(".env.example")
env_keys = set(re.findall(r"^#?([A-Z][A-Z0-9_]+)=", env_example, re.M))
named = set(re.findall(r"`([A-Z][A-Z0-9_]{3,})`", readme))
# README が触れている設定名は .env.example に説明があること
missing_env = sorted(named - env_keys)
check("README が挙げる設定は .env.example にある", not missing_env,
      str(missing_env))

# 画面の名前（ナビの aria-label）と README の表が食い違っていないこと
nav = read("app/templates/_nav.html")
nav_names = set(re.findall(r'aria-label="([A-Za-z]+)', nav))
nav_names.discard("")
doc_names = {n for n in nav_names if f"**{n}**" in readme}
check("README の画面一覧はナビと揃っている", nav_names <= doc_names,
      f"README に無い: {sorted(nav_names - doc_names)}")

# ---------------------------------------------------------------------------
print("\n[5] compose と Dockerfile が指すパスが実在するか")
# ---------------------------------------------------------------------------
#
# ディレクトリを改名したときに**書き換え漏れを見つける**ための検査。
# `ig/` → `ig-app/` の改名では .dockerignore の1行が実際に漏れた。
#
# compose のバインドマウントは**漏れると静かに壊れる**: Docker は
# 存在しないホストパスに空のディレクトリを作るので、エラーにならず
# 「中身が空」で起動する。DBのマウントでこれをやると、アーカイブが
# 消えたように見える。

compose = read("docker-compose.yml")

# 見るのは **:ro で挿しているリポジトリの中身**だけ。
# data/ や ig-data/ は実行時にできるものなので、無くて当たり前
ro_paths = set(re.findall(r"-\s+\./([A-Za-z0-9_.\-/]+):/\S+:ro", compose))
check("（下準備）:ro のマウントを拾えている", len(ro_paths) >= 1, str(ro_paths))
missing = sorted(p for p in ro_paths
                 if not os.path.exists(os.path.join(ROOT, p)))
check("compose が :ro で挿すパスが全部ある", not missing, str(missing))

# Dockerfile の COPY 元
for df in sorted(f for f in os.listdir(ROOT) if f.startswith("Dockerfile")):
    srcs = re.findall(r"^COPY\s+(?!--)(\S+)\s", read(df), re.M)
    gone = [s for s in srcs
            if not os.path.exists(os.path.join(ROOT, s.rstrip("/")))]
    check(f"{df} の COPY 元が全部ある", not gone, str(gone))

# 実行時に :ro で挿すものは、イメージに焼く必要が無い。
# .dockerignore から漏れると**改名したディレクトリが丸ごとビルドに送られる**
# （`ig/` → `ig-app/` の改名で実際に漏れた行）。
# **コメント行は数えない。** 説明文に古い名前が残っているだけで
# 「書いてある」と判定してしまい、検査が素通りする（実際にやった）。
di_lines = {l.strip().rstrip("/") for l in read(".dockerignore").splitlines()
            if l.strip() and not l.lstrip().startswith("#")}


def ignored(path):
    parts = path.split("/")
    return any("/".join(parts[:i + 1]) in di_lines for i in range(len(parts)))


leaked = sorted(p for p in ro_paths if not ignored(p))
check(":ro で挿すものは .dockerignore にある", not leaked, str(leaked))

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
