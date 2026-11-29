# 把一个应用图标包安装进 Android 资源目录。
#
# 图标不再是手画的了：设计稿由图标包提供（zip 里是 ios/ + android/res + web/），
# 这个脚本负责把 android/res 里的位图落到 app/src/main/res，并补齐图标包
# 没有提供、但本项目仍在用的「主题图标单色层」（Android 13+ 的 monochrome）。
#
# 用法：
#   python scripts/import-icon-pack.py <图标包目录或 zip>
#
# 图标包结构（由图标生成服务导出，形如 app-icon-xxxxxxxx/）：
#   android/res/mipmap-*/ic_launcher.png
#   android/res/mipmap-*/ic_launcher_round.png
#   android/res/mipmap-*/ic_launcher_foreground.png
#   android/res/values/ic_launcher_background.xml
#   android/play-store-512.png
#
# 单色层为什么是"推导"而不是"复制"：
#   这份图标包因为风格原因抠不出干净的单色形状，所以没有带 monochrome 层。
#   本项目从 v1.1.x 起一直带主题图标，直接删掉会让 Android 13+ 的主题图标
#   退回彩色图标。这里用前景层里的白环 + 红色笔画反推单色形状：
#   白环（低饱和、够亮）和红字（红通道显著高于绿蓝）都能稳定分离出来，
#   蓝色瓦片本身则被排除，得到的就是"表盘 + 记 + ¥"的纯色剪影。
#
# 注意：脚本只动 app/src/main/res 下的图标资源，不碰代码，也不改版本号。

from pathlib import Path
import math
import shutil
import sys
import tempfile
import zipfile

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "app" / "src" / "main" / "res"

# 图标包里每个密度提供的前景画布像素（108dp 画布），单色层按同一尺寸生成
DENSITIES = {"mdpi": 108, "hdpi": 162, "xhdpi": 216, "xxhdpi": 324, "xxxhdpi": 432}
MASTER_DENSITY = "xxxhdpi"

# 图标包的背景色，写进 res/values/colors.xml 的 ic_launcher_background
DEFAULT_BACKGROUND = "#CFE3FC"


def find_pack_root(path: Path) -> Path:
    """图标包可能被多套一层目录（app-icon-xxxx/），这里定位到含 android/res 的那一层。"""
    path = path.resolve()
    if (path / "android" / "res").is_dir():
        return path
    if path.is_dir():
        for child in sorted(path.iterdir()):
            if child.is_dir() and (child / "android" / "res").is_dir():
                return child
    raise SystemExit(f"在 {path} 里找不到 android/res，可能不是图标包目录")


def unpack_if_zip(path: Path) -> tuple[Path, tempfile.TemporaryDirectory | None]:
    """zip 就解到临时目录，目录就直接用。返回 (根目录, 需要清理的临时目录)。"""
    if path.is_file() and zipfile.is_zipfile(path):
        tmp = tempfile.TemporaryDirectory(prefix="icon-pack-")
        with zipfile.ZipFile(path) as zf:
            zf.extractall(tmp.name)
        return Path(tmp.name), tmp
    return path, None


def tile_geometry(fg: Image.Image) -> tuple[float, float, float]:
    """
    找前景图里那块蓝色瓦片的圆心与半径。

    判据用"蓝通道显著高于红通道"（b - r >= 35），能把蓝色瓦片从浅蓝底、
    白环、红字里分出来；阴影是偏灰的，也落不进来。
    """
    w, h = fg.size
    px = fg.load()
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a > 200 and b - r >= 35 and b > 140 and r < 160:
                min_x = min(min_x, x)
                max_x = max(max_x, x)
                min_y = min(min_y, y)
                max_y = max(max_y, y)
    if max_x < 0:
        raise SystemExit("前景图里找不到蓝色瓦片，单色层没法推导")
    cx = (min_x + max_x + 1) / 2
    cy = (min_y + max_y + 1) / 2
    # 瓦片是圆角方块，取两边中较小者的一半当半径，保证整块都在圈内
    radius = min(max_x - min_x + 1, max_y - min_y + 1) / 2
    return cx, cy, radius


def derive_monochrome(fg: Image.Image) -> Image.Image:
    """
    从彩色前景图反推单色层：白环 + 白刻度 + 红字 -> 统一的不透明黑色剪影。

    两条判据分开算再取最大值：
      红字：r - max(g, b) 越大越算"笔画"
      白线：min(r, g, b) 越大、且三通道越接近（低饱和）越算"白线"
    蓝色瓦片（b 远大于 r）两条都不满足，自然被排除。
    边缘 2px 做淡出，避免裁出一圈毛边。
    """
    w, h = fg.size
    px = fg.load()
    cx, cy, radius = tile_geometry(fg)

    mono = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    mp = mono.load()

    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a == 0:
                continue
            d = math.hypot(x - cx + 0.5, y - cy + 0.5)
            if d > radius:
                continue
            # 边缘淡出：距边缘 2px 内线性衰减
            edge = 1.0 if d <= radius - 2 else max(0.0, (radius - d) / 2.0)

            redness = (r - max(g, b)) / 100.0
            whiteness = (min(r, g, b) - 195) / 45.0 if (max(r, g, b) - min(r, g, b)) < 45 else 0.0
            k = max(0.0, min(1.0, max(redness, whiteness))) * edge * (a / 255.0)
            if k > 0.004:
                mp[x, y] = (0, 0, 0, int(round(255 * k)))
    return mono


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

        # 1) 彩色位图：传统图标 + 自适应前景，逐密度覆盖
        copied = 0
        for density in DENSITIES:
            for name in ("ic_launcher.png", "ic_launcher_round.png", "ic_launcher_foreground.png"):
                s = pack_res / f"mipmap-{density}" / name
                if not s.is_file():
                    raise SystemExit(f"图标包缺文件：mipmap-{density}/{name}")
                d = RES / f"mipmap-{density}" / name
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(s, d)
                copied += 1
        print(f"  彩色位图已覆盖 {copied} 个文件")

        # 2) 主题图标单色层：图标包没带就从前景层推导
        mono_src = pack_res / f"mipmap-{MASTER_DENSITY}" / "ic_launcher_monochrome.png"
        if mono_src.is_file():
            print("  图标包自带单色层，直接复制")
            for density in DENSITIES:
                s = pack_res / f"mipmap-{density}" / "ic_launcher_monochrome.png"
                if s.is_file():
                    shutil.copyfile(s, RES / f"mipmap-{density}" / "ic_launcher_monochrome.png")
        else:
            print("  图标包没有单色层，从前景层推导")
            master = Image.open(
                pack_res / f"mipmap-{MASTER_DENSITY}" / "ic_launcher_foreground.png"
            ).convert("RGBA")
            mono = derive_monochrome(master)
            for density, px in DENSITIES.items():
                img = mono if master.size[0] == px else mono.resize((px, px), Image.LANCZOS)
                out = RES / f"mipmap-{density}" / "ic_launcher_monochrome.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                img.save(out)
            print(f"  单色层已生成 {len(DENSITIES)} 个密度")

        # 3) 自适应图标底色
        bg_xml = pack_res / "values" / "ic_launcher_background.xml"
        if bg_xml.is_file():
            text = bg_xml.read_text(encoding="utf-8")
            start = text.index(">", text.index("ic_launcher_background")) + 1
            value = text[start:text.index("</color>", start)].strip()
        else:
            value = DEFAULT_BACKGROUND
        write_background_color(value)

        store = pack / "android" / "play-store-512.png"
        if store.is_file():
            print(f"  Play 商店图标在图标包里：{store}（需要上架时手动上传）")
        print("完成。")
    finally:
        if tmp is not None:
            tmp.cleanup()


if __name__ == "__main__":
    main()
