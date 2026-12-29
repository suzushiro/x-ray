"""
見た目（Tailwind CSS）の検査。v63 で手書きCSSから移行したときに作った。

この移行で一番こわいのは **静かな劣化** の2つ:

  1. 原稿 `app/assets/app.css` を直してビルドし忘れる。
     配るのは生成物 `app/static/app.css` なので、画面は古いまま。
     エラーも警告も出ない。

  2. テンプレートが使っているクラスの定義が、移行のときに落ちる。
     そのクラスが効かないだけで、ページは200で返る。
     （実際、旧スタイルは528行あり、155クラスが使われていた）

どちらも「落ちない壊れ方」なので、機械で見る。
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / ".." / "app"
SRC = APP / "assets" / "app.css"
OUT = APP / "static" / "app.css"
TPL = APP / "templates"

fails = []


def check(label, cond, detail=""):
    print(f"{'OK ' if cond else 'NG '} {label}{('  ' + detail) if detail else ''}")
    if not cond:
        fails.append(label)


print("== ファイルの在りか ==")
check("原稿がある", SRC.exists(), str(SRC))
check("生成物がある", OUT.exists(), str(OUT))
if fails:
    print(f"\n=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)

src = SRC.read_text()
out = OUT.read_text()

check("読み込みは生成物を指す",
      "static" in (TPL / "_style.html").read_text()
      and "app.css" in (TPL / "_style.html").read_text())
check("原稿はそのまま配られていない（ビルド前のCSSが混ざっていない）",
      "@tailwind" not in out and "@apply" not in out)

# ---------------------------------------------------------------------
print("\n== ビルドし忘れていないか ==")
# 原稿で定義しているクラスが、生成物にも出ているか。
# 原稿に足してビルドしないと、ここで落ちる。
defined = set()
for m in re.finditer(r"^\s{4}(\.[\w.\-, :\[\]()>~+#\"=]+)\s*\{", src, re.M):
    for sel in m.group(1).split(","):
        sel = sel.strip()
        mm = re.match(r"\.([a-zA-Z][\w-]*)", sel)
        if mm:
            defined.add(mm.group(1))
missing = sorted(c for c in defined if f".{c}" not in out)
check(f"原稿のクラス {len(defined)}個がすべて生成物にある",
      not missing, f"欠け: {missing[:8]}")

# ---------------------------------------------------------------------
print("\n== テンプレートのクラスに定義があるか ==")
# ページ内の <style> も定義元として数える（管理画面などが持っている）
page_styles = ""
used = {}
for f in sorted(TPL.glob("*.html")):
    s = f.read_text()
    page_styles += "\n".join(re.findall(r"<style>(.*?)</style>", s, re.S))
    for m in re.findall(r'class="([^"]*)"', s):
        # Jinjaの分岐（{% if %}）を落としてからクラス名だけ拾う
        for c in re.sub(r"\{[%{].*?[%}]\}", " ", m).split():
            used.setdefault(c, set()).add(f.name)

# JSが付け外しする状態クラス。マークアップには出ないことがある
STATE = {"active", "on", "open", "marked", "done", "selected", "checked",
         "disabled", "ok", "err", "fill", "single", "multi", "inline",
         "is-rt", "self-reply", "warn", "danger", "muted", "no-transition"}
# JSが掴むためだけのクラス（見た目を持たない）は、定義が無くて正しい。
# **名前の付け方で見分けない。** JS側で querySelector などに実際に
# 書かれているものだけを「意図した掴み手」として数える。
# こうすれば、綴りを間違えた掴み手は今までどおり見つかる。
js = "\n".join(f.read_text() for f in TPL.glob("*.html"))
hooks = set()
sel = re.compile(r"(?:querySelector(?:All)?|closest|matches)\(\s*[`'\"]([^`'\"]+)")
for m in sel.finditer(js):
    hooks.update(re.findall(r"\.([a-zA-Z][\w-]*)", m.group(1)))
cls = re.compile(r"classList\.(?:add|remove|toggle|contains)\(\s*['\"]([\w-]+)")
for m in cls.finditer(js):
    hooks.add(m.group(1))

known = set(re.findall(r"\.([a-zA-Z][\w-]*)", src + page_styles + out)) | hooks
orphan = sorted(c for c in used if c not in known and c not in STATE)
check(f"使っている {len(used)}クラスに定義か掴み手がある",
      not orphan, f"定義なし: {orphan[:10]}")
print(f"    （うち {len(hooks & set(used))}個はJSが掴むためのクラス）")

# ---------------------------------------------------------------------
print("\n== ページ内 <style> が共通CSSを壊していないか ==")
# 共通CSSは @layer components にある。ページの <style> は層の外で、
# **層の外は層の中に必ず勝つ**（詳細度は関係ない）。そこに素の要素名で
# 並びの指定を書くと、その要素に付いた共通クラスの並びごと潰れる。
#
# v66で実際にあった: manage.html の `label { display: block }` が
# `.cat-check`（ラベルで作った丸い札）の inline-flex を潰し、
# 文字が18px上にずれていた。
LAYOUT = ("display", "align-items", "justify-content", "position",
          "flex", "grid-template", "float")
bare = []
for f in sorted(TPL.glob("*.html")):
    body = "\n".join(re.findall(r"<style>(.*?)</style>", f.read_text(), re.S))
    for m in re.finditer(r"(^|\})\s*([^{}@/]+?)\s*\{([^}]*)\}", body, re.M):
        sels, decls = m.group(2), m.group(3)
        if not any(p_ in decls for p_ in LAYOUT):
            continue
        for sel in sels.split(","):
            sel = sel.strip()
            # 素の要素名だけ（クラス・id・:not() で絞っていない）か
            if re.fullmatch(r"[a-z][a-z0-9]*", sel):
                bare.append(f"{f.name}: {sel}")
check("素の要素名で並びを指定していない", not bare, "; ".join(bare[:4]))

# ---------------------------------------------------------------------
print("\n== 上に貼り付くものの重なり ==")
#
# ヘッダーとカテゴリの帯は sticky。右カラムもsticky。
# **右カラムの top を決め打ちにすると、帯が高くなった日に潜る**
# （警告が1行増えただけでそうなる。v66で実際に潜っていた）。
# JSが測った合計を --sticky-top に入れ、CSSはそれを使う。
scripts = (TPL / "_scripts.html").read_text()
check("JSが --sticky-top を配る", "--sticky-top" in scripts)
check("右カラムは --sticky-top を使う",
      "var(--sticky-top" in src, "決め打ちの top になっている")
check("右カラムの top が数字の決め打ちでない",
      not re.search(r"\.status-rail\s*\{[^}]*top:\s*\d+px", src, re.S))

# ---------------------------------------------------------------------
print("\n== カテゴリの帯が見切れたままになっていないか ==")
#
# スクロールバーを隠しているので、何もしないと「右に続きがある」ことが
# 画面から読み取れない。送りボタンと端のぼかしで示す。
for name in ("index.html", "gallery.html"):
    body = (TPL / name).read_text()
    if 'class="tabs"' not in body:
        continue
    check(f"{name} の帯に送りボタンがある",
          'class="tabs-wrap"' in body and "tabs-prev" in body and "tabs-next" in body)
    check(f"{name} の送りボタンに名前がある", body.count("aria-label=\"") >= 2)
    # ボタンは**スクロールする箱の外**に置く。中に入れると一緒に流れる
    inner = body[body.index('<nav class="tabs">'):body.index("</nav>",
                 body.index('<nav class="tabs">'))]
    check(f"{name} の送りボタンは帯の外にある", "tabs-arrow" not in inner)
check("帯が収まるときはボタンを出さない",
      ".tabs-wrap:not(.scrollable) .tabs-arrow" in src)
check("端のぼかしがある", "--tabs-mask" in src)
check("端に着いたら無効にする", "disabled" in scripts and "can-right" in scripts)

# ---------------------------------------------------------------------
print("\n== ダークモード ==")
check("ライトの色がある", ":root" in src and "--c-bg:" in src)
check("ダークの色がある", '[data-theme="dark"]' in src)

light = re.search(r":root\s*\{(.*?)\}", src, re.S).group(1)
dark = re.search(r'\[data-theme="dark"\]\s*\{(.*?)\}', src, re.S).group(1)
lt = set(re.findall(r"(--c-[\w-]+):", light))
dk = set(re.findall(r"(--c-[\w-]+):", dark))
check(f"色の変数 {len(lt)}個がダークにも揃っている",
      lt == dk, f"ダークに無い: {sorted(lt - dk)} / 余り: {sorted(dk - lt)}")

# 全ページがテーマの先読みを持っているか。
# 無いページは常にライトで出る（v63で mutes.html が実際そうなった）。
for f in sorted(TPL.glob("*.html")):
    if f.name.startswith("_"):
        continue
    s = f.read_text()
    if "theme-btn" not in s and "_theme.html" not in s:
        continue          # テーマを扱わない画面（あれば）
    # v66から先読みは _theme.html 1か所。<head> で読むこと（描画後だと
    # ダークの人に白い画面が一瞬出る）。
    head = s[:s.index("</head>")] if "</head>" in s else ""
    check(f"{f.name} が <head> でテーマを当てる", "_theme.html" in head)

# ---------------------------------------------------------------------
print("\n== 文字と背景のコントラスト ==")


def lum(hexstr):
    h = hexstr.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    rgb = [c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
    return .2126 * rgb[0] + .7152 * rgb[1] + .0722 * rgb[2]


def ratio(a, b):
    la, lb = lum(a), lum(b)
    return (max(la, lb) + .05) / (min(la, lb) + .05)


def tokens(block):
    return dict(re.findall(r"(--c-[\w-]+):\s*(#[0-9a-fA-F]{3,8})", block))


for name, block in (("ライト", light), ("ダーク", dark)):
    t = tokens(block)
    for fg, bg, limit, what in (
            ("--c-ink", "--c-bg", 4.5, "本文"),
            ("--c-ink", "--c-surface", 4.5, "カードの本文"),
            ("--c-dim", "--c-surface", 4.5, "控えめな文字"),
            ("--c-accent-ink", "--c-accent-soft", 4.5, "強調タブの文字"),
            ("--c-on-accent", "--c-accent", 4.5, "ボタンの文字"),
            ("--c-ok", "--c-surface", 3.0, "成功の色"),
            ("--c-warn", "--c-surface", 3.0, "注意の色"),
            ("--c-danger", "--c-surface", 3.0, "失敗の色"),
            # スレッドのかぎ線は文字ではないので4.5は要らないが、
            # **枠(--c-line)と同じ濃さだと背景に溶けて読めない**。
            # 1.27:1 で実際に「線がどこを指しているか分からない」と言われた
            ("--c-thread", "--c-surface", 1.6, "スレッドのかぎ線")):
        if fg in t and bg in t:
            r = ratio(t[fg], t[bg])
            check(f"{name}: {what} {limit}:1 以上", r >= limit, f"{r:.1f}:1")

# ---------------------------------------------------------------------
print("\n== スレッドのかぎ線 ==")
#
# 自己リプライをぶら下げる線。もとは左脇に浮いた短い縦線で、
# **どちらの投稿にも触れていない**ため何を指しているのか分からなかった。
# 親の下端から降りて返信へ曲がって入る「かぎ線」であること。

css_src = (HERE / ".." / "app" / "assets" / "app.css").read_text()
m = re.search(r"\.reply-connector\s*\{(.+?)\}", css_src, re.S)
conn = m.group(1) if m else ""
check("かぎ線の定義がある", bool(conn))
check("縦に降りる辺がある", "border-left" in conn)
check("返信へ曲がる辺がある", "border-bottom" in conn, "横棒が無いと浮いた縦線に戻る")
check("曲がり角が丸い", "border-bottom-left-radius" in conn)
# 親カードに食い込ませる（負の top）。離すと「ぶら下がり」に見えない
mt = re.search(r"top:\s*(-?\d+)px", conn)
check("親カードに届いている（topが負）", bool(mt) and int(mt.group(1)) < 0,
      mt.group(1) + "px" if mt else "指定なし")
# 右端が返信カードの左端まで届くこと: left の絶対値 <= width
ml = re.search(r"left:\s*(-?\d+)px", conn)
mw = re.search(r"width:\s*(\d+)px", conn)
check("返信カードに届いている（幅が左へのずらし以上）",
      bool(ml and mw) and int(mw.group(1)) >= abs(int(ml.group(1))),
      f"left={ml.group(1) if ml else '?'} width={mw.group(1) if mw else '?'}")
for theme, block in (("ライト", light), ("ダーク", dark)):
    check(f"{theme}: かぎ線の色が定義されている",
          "--c-thread" in tokens(block))

# ---------------------------------------------------------------------
print("\n== 作り直し方が書いてあるか ==")
readme = (HERE / ".." / "README.md").read_text()
check("READMEにビルド手順がある", "npm run css" in readme)
check("package.json に css がある",
      '"css"' in (HERE / ".." / "package.json").read_text())
check("node_modules を無視している",
      "node_modules" in (HERE / ".." / ".gitignore").read_text())

print()
if fails:
    print(f"=== 失敗 {len(fails)}件: {fails} ===")
    sys.exit(1)
print("=== 全て通過 ===")
