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


def wrap(d, text, font, max_w):
    """幅に収まるように日本語を折り返す。"""
    lines, cur = [], ""
    for ch in text:
        if d.textlength(cur + ch, font=font) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return "\n".join(lines)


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
     "バッテリーは内蔵していません。USBにつないでお使いください。"),
    ("どのおしりふきが入りますか",
     "20枚〜80枚入りのパックに対応しています。"),
    ("温度はどのくらいですか",
     "約40℃設計です。"),
    ("お手入れは",
     "汚れたら拭いてください。"),
]


def make_qa(photo=None):
    im, d = canvas()
    title(d, "よくあるご質問")
    left = PAD_X
    colw = 320
    top = 170
    if photo:
        shadow_photo(im, photo, (left, top, left + colw, H - PAD_Y))
        tx = left + colw + 36
    else:
        tx = left
    tw = W - PAD_X - tx
    y = top + 4
    for i, (q, a) in enumerate(QA):
        if i:
            d.line([tx, y - 16, W - PAD_X, y - 16], fill=LINE, width=2)
        d.ellipse([tx, y + 2, tx + 30, y + 32], fill=ACCENT)
        d.text((tx + 8, y + 5), "Q", font=head(20), fill="white")
        fq = fit(d, q, tw - 44, 25, "Bold")
        d.text((tx + 42, y + 2), q, font=head(25), fill=INK)
        fa = body(21)
        d.multiline_text((tx + 42, y + 40), wrap(d, a, fa, tw - 44),
                         font=fa, fill=SUB, spacing=8)
        y += 104
    return save(im, "07_よくある質問.png")


# ── 比較表 ─────────────────────────────────
ROWS = [
    ("持ち運び", "できる", "むずかしい"),
    ("パックごと入れる", "できる", "商品による"),
    ("置き場所", "かばんの中", "台の上"),
    ("給電", "Type-C・電池でも", "コンセント"),
]


def make_compare(photo=None):
    im, d = canvas()
    title(d, "持ち運べるポーチ型という選び方")

    top = 180
    x0, x1, x2 = PAD_X, 400, 700
    colw = 270
    rounded(d, [x0, top, W - PAD_X, H - PAD_Y], r=20)

    if photo:
        shadow_photo(im, photo, (x1 + 15, top - 66, x1 + 255, top + 54), radius=14)
    d.rounded_rectangle([x1, top + 60, x1 + colw, top + 108], radius=12, fill=ACCENT)
    d.text((x1 + 22, top + 69), "ポーチ型（本商品）", font=head(24), fill="white")
    d.rounded_rectangle([x2 + 20, top + 60, x2 + colw - 60, top + 108], radius=12,
                        fill="#CFC6BA")
    d.text((x2 + 52, top + 69), "据え置き型", font=head(24), fill="white")

    y = top + 126
    rh = 70
    for i, (label, a, b) in enumerate(ROWS):
        if i % 2 == 0:
            d.rectangle([x0 + 12, y, W - PAD_X - 12, y + rh], fill="#FBF7F2")
        d.text((x0 + 26, y + 20), label, font=head(23), fill=INK)
        d.ellipse([x1 + 14, y + 22, x1 + 40, y + 48], outline=ACCENT, width=4)
        fa = fit(d, a, x2 - (x1 + 52) - 10, 22, "SemiBold")
        d.text((x1 + 52, y + 22), a, font=fa, fill=INK)
        if i == 0:
            d.line([x2 + 36, y + 24, x2 + 60, y + 48], fill="#A89C8E", width=4)
            d.line([x2 + 60, y + 24, x2 + 36, y + 48], fill="#A89C8E", width=4)
        else:
            d.ellipse([x2 + 34, y + 22, x2 + 60, y + 48], outline="#A89C8E", width=4)
        fb = fit(d, b, W - PAD_X - 20 - (x2 + 72), 22)
        d.text((x2 + 72, y + 22), b, font=fb, fill=SUB)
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


# ── ここから新しい型（写真を主役にする） ──────────────

def shadow_photo(im, src, box, radius=20, crop=True):
    """写真を角丸にして、やわらかい影をつけて貼る。"""
    from PIL import ImageFilter
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    ph = Image.open(src).convert("RGB")
    if crop:
        s = max(w / ph.width, h / ph.height)
        ph = ph.resize((int(ph.width * s), int(ph.height * s)))
        ph = ph.crop(((ph.width - w) // 2, (ph.height - h) // 2,
                      (ph.width - w) // 2 + w, (ph.height - h) // 2 + h))
    else:
        ph = ph.resize((w, h))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    sh = Image.new("RGBA", (w + 40, h + 40), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle([20, 24, w + 19, h + 27], radius=radius,
                                         fill=(90, 70, 50, 60))
    sh = sh.filter(ImageFilter.GaussianBlur(10))
    im.paste(sh, (x0 - 20, y0 - 20), sh)
    im.paste(ph, (x0, y0), mask)


def title(d, text, note="", y=30, line=True):
    d.text((PAD_X, y), text, font=head(SIZE_H1), fill=INK)
    if line:
        w = d.textlength(text, font=head(SIZE_H1))
        d.rounded_rectangle([PAD_X, y + 66, PAD_X + min(w, 320), y + 72],
                            radius=3, fill=ACCENT)
    if note:
        d.text((PAD_X, y + 88), note, font=body(SIZE_BODY), fill=SUB)


def make_header(src, t, note, name):
    """1枚目。写真を大きく敷いて、左上に見出し。"""
    im, d = canvas()
    shadow_photo(im, src, (0, 170, W, H), radius=0)
    d.rectangle([0, 0, W, 170], fill=BG)
    title(d, t, note, y=26)
    d.text((W - PAD_X - d.textlength("Aqualiora", font=head(26)), 112),
           "Aqualiora", font=head(26), fill=ACCENT)
    return save(im, name)


def make_duo(t, left, right, name, note=""):
    """2枚並べ。left/right は (写真, 小見出し, 一行説明)。"""
    im, d = canvas()
    title(d, t, note)
    top = 200 if note else 150
    gap = 24
    cw = (W - PAD_X * 2 - gap) // 2
    ch = H - top - 150
    for i, (src, cap, sub) in enumerate((left, right)):
        x = PAD_X + i * (cw + gap)
        shadow_photo(im, src, (x, top, x + cw, top + ch))
        if i == 1:
            d.rounded_rectangle([x, top + ch + 16, x + cw, top + ch + 58],
                                radius=21, fill=ACCENT)
            d.text((x + 20, top + ch + 22), cap, font=head(26), fill="white")
        else:
            d.text((x + 4, top + ch + 20), cap, font=head(26), fill=SUB)
        fb = body(22)
        d.multiline_text((x + 4, top + ch + 66), wrap(d, sub, fb, cw - 8),
                         font=fb, fill=SUB, spacing=8)
    return save(im, name)


def make_steps(t, steps, name, note=""):
    """3コマ。steps は (写真, 見出し, 説明)。"""
    im, d = canvas()
    title(d, t, note)
    top = 190
    gap = 18
    cw = (W - PAD_X * 2 - gap * 2) // 3
    ch = 230
    for i, (src, cap, sub) in enumerate(steps):
        x = PAD_X + i * (cw + gap)
        shadow_photo(im, src, (x, top, x + cw, top + ch))
        d.ellipse([x, top + ch + 12, x + 40, top + ch + 52], fill=ACCENT)
        d.text((x + 14, top + ch + 17), str(i + 1), font=head(24), fill="white")
        d.text((x + 52, top + ch + 16), cap, font=head(24), fill=INK)
        f = fit(d, sub, cw, 21)
        d.text((x + 2, top + ch + 62), sub, font=f, fill=SUB)
    return save(im, name)


def make_labeled(t, src, labels, name, note=""):
    """写真1枚に引き出し線で説明を付ける。labels は (x, y, 文字, 右寄せか)。"""
    im, d = canvas()
    title(d, t, note)
    top = 170
    shadow_photo(im, src, (PAD_X, top, W - PAD_X, H - PAD_Y))
    for x, y, text, right in labels:
        f = head(23)
        tw = d.textlength(text, font=f)
        bx0 = x - tw - 34 if right else x
        bx0 = max(PAD_X, min(bx0, W - PAD_X - tw - 34))
        y = max(top + 10, min(y, H - PAD_Y - 54))
        d.rounded_rectangle([bx0, y, bx0 + tw + 34, y + 44], radius=22,
                            fill="white", outline=ACCENT, width=2)
        d.text((bx0 + 17, y + 7), text, font=f, fill=INK)
    return save(im, name)
