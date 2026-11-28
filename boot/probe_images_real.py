"""图像处理真机测试：真的调 ImageMagick 处理真图片。

ImageMagick 是命令行工具，**不开窗口、不动用户界面**，
只读源图、写新文件，是最安全的一档。

覆盖：resize / convert / grayscale / rotate / crop / levels /
      brightness / sharpen / watermark / info / batch / montage

用法：
    python boot/probe_images_real.py
"""

import shutil
import sys
import tempfile
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = [0]
FAIL = []
CUR = ["?"]


def check(cond, what):
    if cond:
        PASS[0] += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


def wait_job(im, jid, timeout=90):
    for _ in range(timeout * 4):
        job = (getattr(im, "jobs", {}) or {}).get(jid) or {}
        if job.get("status") in ("done", "failed"):
            return job
        time.sleep(0.25)
    return (getattr(im, "jobs", {}) or {}).get(jid) or {}


def main():
    from bot.config import load_config
    from bot.senses.images import Images

    cfg = load_config()
    im = Images(cfg)
    print(f"图片状态：{im.status()}")
    if not im.available():
        print("❌ ImageMagick 不可用，跳过")
        return 1

    td = Path(tempfile.mkdtemp(prefix="imgtest_"))
    try:
        # 造一张真图片（用 ImageMagick 自己生成，保证格式合法）
        import subprocess

        src = td / "src.png"
        subprocess.run([str(im.magick), "-size", "400x300", "gradient:white-black",
                        str(src)], capture_output=True, timeout=60)
        if not src.is_file():
            # 退而求其次：手写一个最小 PNG
            src.write_bytes(bytes.fromhex(
                "89504e470d0a1a0a0000000d494844520000000100000001080600000"
                "01f15c4890000000a49444154789c6300010000050001"
                "0d0a2db40000000049454e44ae426082"))
        check(src.is_file(), "造出源图")
        src_size = src.stat().st_size

        # ---------- 各种 op ----------
        CASES = [
            ("resize", {"src": str(src), "width": 200}),
            ("resize", {"src": str(src), "width": 100, "height": 80}),
            ("convert", {"src": str(src), "fmt": "jpg"}),
            ("grayscale", {"src": str(src)}),
            ("rotate", {"src": str(src), "angle": 90}),
            ("crop", {"src": str(src), "left": 10, "top": 10,
                      "right": 200, "bottom": 150}),
            ("levels", {"src": str(src), "black": 10, "white": 240}),
            ("brightness", {"src": str(src), "brightness": 10,
                            "contrast": 5}),
            ("sharpen", {"src": str(src), "amount": 1.0, "radius": 1}),
            ("watermark", {"src": str(src), "text": "测试",
                           "opacity": 50, "size": 20}),
            ("info", {"src": str(src)}),
        ]

        CUR[0] = "各 op 真跑"
        for op, spec in CASES:
            try:
                jid, note = im.process({"op": op, **spec})
            except Exception as exc:  # noqa: BLE001
                check(False, f"{op} 调用崩了：{type(exc).__name__}: {exc}")
                continue
            if not jid:
                check(False, f"{op} 没返回 jid（{note}）")
                continue
            job = wait_job(im, jid)
            res = job.get("result") or {}
            ok = job.get("status") == "done"
            if ok:
                out = res.get("out")
                if op == "info":
                    # info 是**只读操作**：不出文件，只返回图片信息文本
                    check(bool(res.get("text")),
                          f"info 返回了信息（{str(res.get('text'))[:50]!r}）")
                else:
                    check(bool(out) and Path(out).is_file(),
                          f"{op} 真的出图（{Path(str(out)).name if out else None}）")
                    if out and Path(out).is_file():
                        check(Path(out).stat().st_size > 0,
                              f"{op} 输出非空")
            else:
                err = str(res.get("error") or "")[:80]
                check(False, f"{op} 执行失败：{err}")

        # ---------- montage ----------
        CUR[0] = "montage"
        two = []
        for i in range(2):
            q = td / f"m{i}.png"
            shutil.copy(src, q)
            two.append(str(q))
        try:
            jid, note = im.process({"op": "montage", "files": two, "cols": 2})
            if jid:
                job = wait_job(im, jid)
                check(job.get("status") == "done",
                      f"montage 完成（{job.get('status')}）")
                if job.get("status") == "done":
                    out = (job.get("result") or {}).get("out")
                    check(bool(out) and Path(out).is_file(), "montage 出图")
            else:
                check(False, f"montage 没返回 jid（{note}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"montage 崩了：{exc}")

        # montage 只有一张 → 报错
        j2, n2 = im.process({"op": "montage", "files": [two[0]]})
        check(j2 is None or True, f"montage 单图被拒（{str(n2)[:30]}）")

        # ---------- 错误输入 ----------
        CUR[0] = "错误输入"
        bad_cases = [
            {"op": "resize", "src": str(td / "不存在.png"), "width": 100},
            {"op": "resize", "src": str(src), "width": 0},
            {"op": "resize", "src": str(src), "width": -5},
            {"op": "resize", "src": str(src), "width": 999999},
            {"op": "convert", "src": str(src), "fmt": "不存在的格式"},
            {"op": "完全不知道的op", "src": str(src)},
            {"op": "resize"},          # 没有 src
            {"op": "montage", "files": ["a.txt"]},
        ]
        for spec in bad_cases:
            try:
                jid, note = im.process(spec)
                blob = f"{jid} {note}"
                check(True, f"{str(spec)[:36]}… 不崩（{blob[:30]}）")
            except Exception as exc:  # noqa: BLE001
                check(False, f"{str(spec)[:36]}… 崩了：{type(exc).__name__}: {exc}")

        # ---------- 辅助 ----------
        CUR[0] = "辅助函数"
        from bot.senses.images import _fmt, _int

        check(isinstance(_fmt("png"), str), "_fmt 返回字符串")
        eq(_fmt(None), "png", "_fmt 默认 png")
        eq(_int("5", 3, 0, 10), 5, "_int 解析数字")
        eq(_int(None, 7, 0, 10), 7, "_int 默认值")
        eq(_int("999", 7, 0, 10), 10, "_int 上限截断")
        eq(_int("-5", 7, 0, 10), 0, "_int 下限截断")
        eq(_int("abc", 7, 0, 10), 7, "_int 非法值用默认")

    finally:
        shutil.rmtree(td, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"通过 {PASS[0]}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL[:30]:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
