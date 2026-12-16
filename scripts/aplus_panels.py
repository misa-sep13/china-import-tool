"""A+の画像を、決めた型で組み立てる。

文字は生成AIに描かせない。ここで本物のフォントを使って載せる。
そうしないと書体が毎回変わり、日本語が崩れて「AIっぽい」仕上がりになる。

  見出し  Zen Maru Gothic Bold（丸ゴシック）
  説明文  Noto Sans JP（角ゴシック）

使い方：
  python scripts/aplus_panels.py qa      # よくある質問の1枚を作る
  python scripts/aplus_panels.py compare # 比較表の1枚を作る
  python scripts/aplus_panels.py photo <写真> <見出し> <説明>   # 写真の上に帯を載せる
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_DIR = os.path.join(ROOT, "assets", "fonts")
OUT_DIR = os.path.join(ROOT, "product_images", "a028_Aplus_20261216")

# ── 型（全部の画像で同じにする） ──────────────────────
W, H = 970, 600                 # A+の標準の画像サイズ
BG = "#F7F1EA"                  # 淡いベージュ
INK = "#2B2B2B"                 # 文字（真っ黒にしない）
SUB = "#6B6B6B"                 # 説明文
ACCENT = "#E08A5B"              # くすみオレンジ
CARD = "#FFFFFF"
LINE = "#E8DFD4"
PAD_X, PAD_Y = 40, 32
SIZE_H1, SIZE_BODY, SIZE_NOTE = 52, 28, 22


def head(size=SIZE_H1):
    return ImageFont.truetype(os.path.join(FONT_DIR, "ZenMaruGothic-Bold.ttf"), size)


def body(size=SIZE_BODY, weight="Medium"):
    f = ImageFont.truetype(os.path.join(FONT_DIR, "NotoSansJP.ttf"), size)
    try:
        f.set_variation_by_name(weight)
    except Exception:
        pass
    return f


def fit(d, text, max_w, size=24, weight="Medium"):
    """列からはみ出さないように、入る大きさまで文字を小さくする。"""
    f = body(size, weight)
    while size > 14 and d.textlength(text, font=f) > max_w:
        size -= 1
        f = body(size, weight)
    return f


def canvas():
    im = Image.new("RGB", (W, H), BG)
    return im, ImageDraw.Draw(im)


def rounded(d, box, r=18, fill=CARD, outline=LINE, width=2):
    d.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def save(im, name):
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    im.save(path)
    print("保存:", path)
    return path


# ── よくある質問 ───────────────────────────────
QA = [
    ("充電して使えますか",
     "バッテリーは内蔵していません。\nUSBにつないでお使いください。"),
    ("どのおしりふきが入りますか",
     "20枚〜80枚入りのパックに\n対応しています。"),
    ("温度はどのくらいですか",
     "約40℃設計です。"),
    ("お手入れは",
     "汚れたら拭いてください。"),
]


def make_qa():
    im, d = canvas()
    d.text((PAD_X, PAD_Y), "よくあるご質問", font=head(44), fill=INK)
    top, gap = 120, 20
    cw = (W - PAD_X * 2 - gap) // 2
    ch = (H - top - PAD_Y - gap) // 2
    for i, (q, a) in enumerate(QA):
        x = PAD_X + (i % 2) * (cw + gap)
        y = top + (i // 2) * (ch + gap)
        rounded(d, [x, y, x + cw, y + ch])
        d.ellipse([x + 24, y + 24, x + 56, y + 56], fill=ACCENT)
        d.text((x + 33, y + 29), "Q", font=head(22), fill="white")
        d.text((x + 68, y + 26), q, font=head(26), fill=INK)
        d.multiline_text((x + 26, y + 80), a, font=body(22), fill=SUB, spacing=10)
    return save(im, "07_よくある質問.png")


# ── 比較表 ─────────────────────────────────
ROWS = [
    ("持ち運び", "できる", "むずかしい"),
    ("パックごと入れる", "できる", "商品による"),
    ("置き場所", "かばんの中", "台の上"),
    ("給電", "Type-C・モバイルバッテリー", "コンセント"),
]


def make_compare(photo=None):
    im, d = canvas()
    d.text((PAD_X, PAD_Y), "持ち運べるポーチ型という選び方", font=head(44), fill=INK)

    top = 130
    x0, x1, x2 = PAD_X, 360, 670
    colw = 290
    rounded(d, [x0, top, W - PAD_X, H - PAD_Y], r=20)

    # 列の見出し
    d.rounded_rectangle([x1, top + 18, x1 + colw, top + 70], radius=12, fill=ACCENT)
    d.text((x1 + 24, top + 28), "ポーチ型（本商品）", font=head(26), fill="white")
    d.rounded_rectangle([x2, top + 18, x2 + colw - 40, top + 70], radius=12,
                        fill="#CFC6BA")
    d.text((x2 + 40, top + 28), "据え置き型", font=head(26), fill="white")

    y = top + 96
    rh = 88
    for i, (label, a, b) in enumerate(ROWS):
        if i % 2 == 0:
            d.rectangle([x0 + 12, y, W - PAD_X - 12, y + rh], fill="#FBF7F2")
        d.text((x0 + 28, y + 28), label, font=head(24), fill=INK)
        d.ellipse([x1 + 24, y + 28, x1 + 56, y + 60], outline=ACCENT, width=4)
        fa = fit(d, a, x2 - (x1 + 72) - 24, 24, "SemiBold")
        d.text((x1 + 72, y + 32), a, font=fa, fill=INK)
        if i == 0:
            d.line([x2 + 26, y + 30, x2 + 54, y + 58], fill="#A89C8E", width=4)
            d.line([x2 + 54, y + 30, x2 + 26, y + 58], fill="#A89C8E", width=4)
        else:
            d.ellipse([x2 + 24, y + 28, x2 + 56, y + 60], outline="#A89C8E", width=4)
        fb = fit(d, b, W - PAD_X - 24 - (x2 + 72), 24)
        d.text((x2 + 72, y + 32), b, font=fb, fill=SUB)
        y += rh
    return save(im, "06_比較表.png")


# ── 写真の上に帯を載せる ────────────────────────
def make_photo(src, title, note="", name=None, badge=None):
    photo = Image.open(src).convert("RGB")
    band = 150
    ph = H - band
    # 横幅に合わせて切り出す
    scale = max(W / photo.width, ph / photo.height)
    photo = photo.resize((int(photo.width * scale), int(photo.height * scale)))
    left = (photo.width - W) // 2
    top = (photo.height - ph) // 2
    photo = photo.crop((left, top, left + W, top + ph))

    im, d = canvas()
    im.paste(photo, (0, band))
    d.text((PAD_X, 30), title, font=head(SIZE_H1), fill=INK)
    if note:
        d.text((PAD_X, 96), note, font=body(SIZE_BODY), fill=SUB)
    if badge:
        tw = d.textlength(badge, font=head(24))
        d.rounded_rectangle([W - PAD_X - tw - 36, 34, W - PAD_X, 78],
                            radius=22, fill=ACCENT)
        d.text((W - PAD_X - tw - 18, 42), badge, font=head(24), fill="white")
    return save(im, name or "panel.png")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "qa"
    if cmd == "qa":
        make_qa()
    elif cmd == "compare":
        make_compare()
    elif cmd == "photo":
        make_photo(sys.argv[2], sys.argv[3],
                   sys.argv[4] if len(sys.argv) > 4 else "",
                   sys.argv[5] if len(sys.argv) > 5 else None)
    else:
        sys.exit(__doc__)
