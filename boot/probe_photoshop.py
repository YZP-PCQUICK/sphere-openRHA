"""Photoshop 能力探底。

每个操作都要验证**真实的输出文件**：尺寸变了没有、模式改了没有、
文件生成了没有。不能只看有没有报错。

跑法：
    .venv\\Scripts\\python.exe boot/probe_photoshop.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from bot.config import load_config  # noqa: E402
from bot.senses.photoshop import Photoshop  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def make_src(path):
    """造一张测试图：800×600，蓝底 + 黄矩形 + 红圆。"""
    from PIL import ImageDraw

    im = Image.new("RGB", (800, 600), (60, 120, 200))
    d = ImageDraw.Draw(im)
    d.rectangle([100, 100, 300, 300], fill=(240, 180, 60))
    d.ellipse([400, 200, 650, 450], fill=(220, 80, 80))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)
    return path


def main():
    cfg = load_config()
    ps = Photoshop(cfg)
    if not ps.available():
        print("Photoshop 不可用：" + ps.status())
        return 1
    print("\n" + ps.status() + "\n")

    src = make_src(ps.root / "probe_src.png")
    print(f"  测试图：{src.name}（800×600）\n")

    print("=== 1. 读信息 ===")
    info = ps.info(src)
    check("读到文件名", info.get("name") == "probe_src.png", info.get("name"))
    check("宽度是像素 800", info.get("width") == "800", info.get("width"))
    check("高度是像素 600", info.get("height") == "600", info.get("height"))
    check("模式是 RGB", "RGB" in str(info.get("mode")), info.get("mode"))
    check("读到图层数", info.get("layers") == "1", info.get("layers"))

    print("\n=== 2. 改尺寸 ===")
    p, n = ps.resize(src, width=400)
    im = Image.open(p)
    check("尺寸变成 400×300", im.size == (400, 300), str(im.size))
    im.close()

    print("\n=== 3. 转格式 ===")
    p, n = ps.convert(src, fmt="jpg", quality=8)
    check("生成了 jpg", p.lower().endswith(".jpg"), p)
    check("jpg 能打开", Image.open(p).size == (800, 600), "")
    Image.open(p).close()

    print("\n=== 4. 灰度 ===")
    p, n = ps.grayscale(src)
    im = Image.open(p)
    check("模式变 L（灰度）", im.mode == "L", im.mode)
    im.close()

    print("\n=== 5. 旋转 ===")
    p, n = ps.rotate(src, 90)
    im = Image.open(p)
    check("旋转后宽高互换", im.size == (600, 800), str(im.size))
    im.close()

    print("\n=== 6. 裁剪 ===")
    p, n = ps.crop(src, 100, 100, 500, 400)
    im = Image.open(p)
    check("裁剪后 400×300", im.size == (400, 300), str(im.size))
    im.close()

    print("\n=== 7. 锐化 ===")
    p, n = ps.sharpen(src, amount=120, radius=1.2)
    im = Image.open(p)
    check("锐化后尺寸不变", im.size == (800, 600), str(im.size))
    im.close()

    print("\n=== 8. 调色阶 ===")
    p, n = ps.adjust_levels(src, black=20, white=230, gamma=1.2)
    check("生成了文件", Path(p).is_file(), p)

    print("\n=== 9. 亮度对比度 ===")
    p, n = ps.adjust_brightness(src, brightness=10, contrast=15)
    check("生成了文件", Path(p).is_file(), p)

    print("\n=== 10. 加水印 ===")
    p, n = ps.watermark_text(src, "测试水印", opacity=70, size=56)
    check("生成了文件", Path(p).is_file(), p)

    print("\n=== 11. 批量 ===")
    src2 = make_src(ps.root / "probe_src2.png")
    done, failed = ps.batch([str(src), str(src2)], action="resize", width=200)
    check("批量处理 2 张", len(done) == 2, f"done={len(done)} failed={len(failed)}")
    if done:
        im = Image.open(done[0]["out"])
        check("批量结果尺寸对", im.size == (200, 150), str(im.size))
        im.close()

    print("\n=== 12. 错误处理 ===")
    try:
        ps.info("E:/不存在的文件.png")
        check("不存在的文件应报错", False, "没报错")
    except Exception:  # noqa: BLE001
        check("不存在的文件应报错", True)

    # 清理
    try:
        for f in ps.root.glob("probe_*"):
            f.unlink(missing_ok=True)
        for f in ps.root.glob("src_*"):
            f.unlink(missing_ok=True)
    except OSError:
        pass

    print("\n" + "=" * 50)
    total = len(OK) + len(BAD)
    print(f"通过 {len(OK)}/{total}")
    if BAD:
        for n, d in BAD:
            print(f"  - {n}  {d}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
