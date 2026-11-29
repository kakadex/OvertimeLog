# 把一个应用图标包安装进 Android 资源目录，并重建自适应图标的三层。
#
# 为什么要"重建"而不是直接复制：
#   图标包导出的 android/res 里，ic_launcher_foreground.png 是把**整张设计稿**
#   （浅蓝底板 + 蓝色圆角块 + 投影）等比缩到 108dp 画布里的。而 Android 的
#   自适应图标只显示画布中心 72/108（约 66.7%）作为可见区，于是：
#
#       蓝色块只占可见区的约 2/3，四周一圈浅蓝底板 —— 看上去就是"图标缩了一圈"。
#
#   支付宝那类图标是「背景铺满 + 前景只放图案」。这里按同样思路重建：
#       背景层 = 从母图取样的蓝色渐变，铺满整个 108dp 画布
#       前景层 = 从母图抠出的白色表盘 + 红色「记¥」，居中放大到合适比例
#       单色层 = 同一形状的纯色剪影（Android 13+ 主题图标）
#
# 用法：
#   python scripts/import-icon-pack.py <图标包目录或 zip>
#
# 图标包结构（由图标生成服务导出，形如 app-icon-xxxxxxxx/）：
#   ios/AppIcon.appiconset/AppIcon-1024.png      <- 母图，重建就靠它
#   android/res/mipmap-*/ic_launcher.png         <- 传统图标，直接用
#   android/res/mipmap-*/ic_launcher_round.png
#   android/res/values/ic_launcher_background.xml
#
# 注意：只动 app/src/main/res 下的图标资源，不碰代码，不改版本号。

from pathlib import Path
import math
import shutil
import sys
import tempfile
import zipfile

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "app" / "src" / "main" / "res"

# 自适应图标画布：108dp。各密度对应像素
DENSITIES = {"mdpi": 108, "hdpi": 162, "xhdpi": 216, "xxhdpi": 324, "xxxhdpi": 432}

# 自适应图标可见区 = 画布中心 72dp
VISIBLE_RATIO = 72 / 108

# 图案（表盘+文字）占可见区的比例。
# 0.78 是实测折中：再大表盘环会被圆形遮罩切到边，再小又显得空。
ART_RATIO = 0.78

# 蓝色渐变的兜底值（母图里找不到蓝块时用）
FALLBACK_TOP = (0x3A, 0xAC, 0xFD)
FALLBACK_BOTTOM = (0x0A, 0x7E, 0xEE)


def find_pack_root(path: Path) -> Path:
    """图标包可能被多套一层目录（app-icon-xxxx/），定位到含 android/res 的那一层。"""
    path = path.resolve()
    if (path / "android" / "res").is_dir():
        return path
    if path.is_dir():
        for child in sorted(path.iterdir()):
            if child.is_dir() and (child / "android" / "res").is_dir():
                return child
    raise SystemExit(f"在 {path} 里找不到 android/res，可能不是图标包目录")


def unpack_if_zip(path: Path) -> tuple[Path, tempfile.TemporaryDirectory | None]:
    """zip 就解到临时目录，目录就直接用。"""
    if path.is_file() and zipfile.is_zipfile(path):
        tmp = tempfile.TemporaryDirectory(prefix="icon-pack-")
        with zipfile.ZipFile(path) as zf:
            zf.extractall(tmp.name)
        return Path(tmp.name), tmp
    return path, None


def find_master(pack: Path) -> Image.Image:
    """找图标包的 1024 母图。重建各层都基于它，避免逐密度放大带来的模糊。"""
    for p in [
        pack / "ios" / "AppIcon.appiconset" / "AppIcon-1024.png",
        pack / "android" / "play-store-512.png",
    ]:
        if p.is_file():
            return Image.open(p).convert("RGBA")
    # 退路：用 xxxhdpi 传统图标放大
    p = pack / "android" / "res" / "mipmap-xxxhdpi" / "ic_launcher.png"
    if p.is_file():
        return Image.open(p).convert("RGBA")
    raise SystemExit("图标包里找不到可用的母图")


def find_tile(im: Image.Image) -> tuple[int, int, int, int]:
    """
    找母图里那块"饱和蓝"的圆角方块。

    判据用 b - r >= 120：浅蓝底板 b-r 只有 8~45，蓝色块是 150~220，
    两者差得很开，不会误判。投影偏灰，也落不进来。
    """
    w, h = im.size
    px = im.load()
    xs, ys = [], []
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a > 128 and (b - r) >= 120 and b > 200:
                xs.append(x)
                ys.append(y)
    if not xs:
        raise SystemExit("母图里找不到蓝色方块，无法重建自适应图标")
    return min(xs), min(ys), max(xs), max(ys)


def extract_art(master: Image.Image, tile: tuple[int, int, int, int]) -> Image.Image:
    """
    从母图的蓝块里抠出白色表盘与红色文字，蓝色底一律丢弃。

    关键：蓝块是**圆角矩形**，四角之外是浅蓝底板。若按矩形裁切，四角的浅蓝
    会被"白线"判据收进来，变成四个角上的浅色弧片。所以只在蓝块的内切圆内取样
    （表盘与文字都在圆内，不会漏）。
    """
    x0, y0, x1, y1 = tile
    sub = master.crop((x0, y0, x1 + 1, y1 + 1))
    w, h = sub.size
    px = sub.load()
    cx, cy = w / 2, h / 2
    r_max = min(w, h) / 2 - 2

    art = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ap = art.load()
    for y in range(h):
        for x in range(w):
            if (x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2 > r_max * r_max:
                continue
            r, g, b, a = px[x, y]
            if a == 0:
                continue
            sat = max(r, g, b) - min(r, g, b)
            # 白线：够亮且接近中性。蓝底的 min 低、sat 大，被排除
            if min(r, g, b) >= 150 and sat <= 70:
                k = min(1.0, (min(r, g, b) - 130) / 80.0)
                ap[x, y] = (255, 255, 255, int(round(255 * k)))
            # 红字：红通道远高于绿蓝
            elif r >= 140 and (r - g) >= 80 and (r - b) >= 80:
                ap[x, y] = (240, 8, 8, 255)

    bbox = art.split()[3].getbbox()
    return art.crop(bbox) if bbox else art


def sample_gradient(master: Image.Image, tile: tuple[int, int, int, int]) -> tuple[tuple, tuple]:
    """
    从蓝块的左边缘竖直取样，得到上下两端的颜色，用于铺满背景的渐变。

    取靠左 10% 处：避开中间的白色表盘与红色文字。
    """
    x0, y0, x1, y1 = tile
    px = master.load()
    xs = x0 + max(3, int((x1 - x0) * 0.06))

    def at(frac: float):
        y = int(y0 + (y1 - y0) * frac)
        for dy in range(0, 40):
            for yy in (y + dy, y - dy):
                if y0 <= yy <= y1:
                    r, g, b, a = px[xs, yy]
                    if a > 200 and (b - r) >= 80:
                        return (r, g, b)
        return None

    top = at(0.22)
    bottom = at(0.78)
    return (top or FALLBACK_TOP), (bottom or FALLBACK_BOTTOM)


def background(canvas_px: int, top: tuple, bottom: tuple) -> Image.Image:
    """蓝色竖向渐变，铺满整个 108dp 画布。"""
    img = Image.new("RGB", (canvas_px, canvas_px))
    d = ImageDraw.Draw(img)
    for y in range(canvas_px):
        t = y / max(1, canvas_px - 1)
        c = tuple(round(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        d.line([(0, y), (canvas_px, y)], fill=c)
    return img.convert("RGBA")


def fit(art: Image.Image, canvas_px: int, ratio: float) -> Image.Image:
    """把图案缩放到"占可见区 ratio"，居中放进画布。"""
    visible = canvas_px * VISIBLE_RATIO
    target = visible * ratio
    aw, ah = art.size
    scale = target / max(aw, ah)
    nw, nh = max(1, round(aw * scale)), max(1, round(ah * scale))
    canvas = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))
    canvas.alpha_composite(art.resize((nw, nh), Image.LANCZOS), ((canvas_px - nw) // 2, (canvas_px - nh) // 2))
    return canvas


def to_mono(art: Image.Image) -> Image.Image:
    """纯色剪影：颜色全黑，只保留 alpha（系统按壁纸取色）。"""
    black = Image.new("RGBA", art.size, (0, 0, 0, 255))
    black.putalpha(art.split()[3])
    return black


def write_background_color(value: str):
    """把自适应图标的底色写进 colors.xml（保留原文件里的注释与排版）。"""
    colors = RES / "values" / "colors.xml"
    text = colors.read_text(encoding="utf-8")
    marker = '<color name="ic_launcher_background">'
    start = text.index(marker) + len(marker)
    end = text.index("</color>", start)
    if text[start:end] == value:
        print(f"  背景色已是 {value}，不改")
        return
    colors.write_text(text[:start] + value + text[end:], encoding="utf-8")
    print(f"  背景色 {text[start:end]} -> {value}")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("用法：python scripts/import-icon-pack.py <图标包目录或 zip>")

    src, tmp = unpack_if_zip(Path(sys.argv[1]))
    try:
        pack = find_pack_root(src)
        pack_res = pack / "android" / "res"
        print(f"图标包：{pack}")

        # 1) 传统图标：图标包给的就是成品，直接用
        copied = 0
        for density in DENSITIES:
            for name in ("ic_launcher.png", "ic_launcher_round.png"):
                s = pack_res / f"mipmap-{density}" / name
                if not s.is_file():
                    raise SystemExit(f"图标包缺文件：mipmap-{density}/{name}")
                d = RES / f"mipmap-{density}" / name
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(s, d)
                copied += 1
        print(f"  传统图标已覆盖 {copied} 个文件")

        # 2) 自适应前景 + 单色层：从母图重建
        master = find_master(pack)
        tile = find_tile(master)
        art = extract_art(master, tile)
        top, bottom = sample_gradient(master, tile)
        print(f"  母图 {master.size}，蓝块 bbox={tile}")
        print(f"  抠出图案 {art.size}，图案占可见区 {ART_RATIO:.0%}")
        print(f"  背景渐变 #{top[0]:02X}{top[1]:02X}{top[2]:02X} -> #{bottom[0]:02X}{bottom[1]:02X}{bottom[2]:02X}")

        for density, px in DENSITIES.items():
            fg = fit(art, px, ART_RATIO)
            out = RES / f"mipmap-{density}"
            out.mkdir(parents=True, exist_ok=True)
            fg.save(out / "ic_launcher_foreground.png")
            to_mono(fg).save(out / "ic_launcher_monochrome.png")
        print(f"  前景层 + 单色层已重建 {len(DENSITIES)} 个密度")

        # 3) 背景色：取渐变中段色，启动器兜底时与蓝色块衔接自然
        mid = tuple(round((top[i] + bottom[i]) / 2) for i in range(3))
        write_background_color(f"#{mid[0]:02X}{mid[1]:02X}{mid[2]:02X}")

        store = pack / "android" / "play-store-512.png"
        if store.is_file():
            print(f"  Play 商店图标在图标包里：{store}（需要上架时手动上传）")
        print("完成。")
    finally:
        if tmp is not None:
            tmp.cleanup()


if __name__ == "__main__":
    main()
