"""After Effects 渲染能力测试。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_adobe.py

## 前提

**跑之前 AE 必须是关着的**（脚本会自己检查）。原因见下。

## 实测到的事实（这些是设计整个方案的依据）

1. AE **已运行**时 `AfterFX.exe -r script.jsx` **不执行**——
   脚本被当成项目文件去"打开"，静默失败，日志 0 字节、不报错
2. `AfterFX.exe 工程.aep -r script.jsx` 一起给也**不执行**
3. 只有**冷启动**（进程不存在时）`-r` 才生效
4. GUI 版 AE 里 `rq.render()` 会死锁：JSX 卡在里面不出来，
   而 AE 需要窗口消息泵才能推进渲染，CPU 停在 1.x 秒不动
5. 中文版 AE 2020 的 16 个内置输出模板：
     - 无损 / 使用 Alpha 无损耗 / 仅 Alpha / AVI DV * → AVI（巨大）
     - Photoshop → PSD 序列
     - _HIDDEN X-Factor 16 / 8 / 16 Premul → **PNG 序列**
     - 「带有 Alpha 的 TIFF 序列␠」名字**末尾有空格**
6. `om.format = 'PNG Sequence'` 能赋值、能读回，但渲染时被忽略
7. `om.setSetting('Format', ...)` 报 Property is read-only
   只有 `om.applyTemplate()` 是真能改格式的

所以流程是两段式：冷启动 AE 用 JSX 配好渲染队列并存工程副本 →
关掉 AE → `aerender` 渲副本。
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import load_config  # noqa: E402
from bot.senses import adobe as ad  # noqa: E402

OK, BAD = [], []
SCRATCH = Path(r"F:\AECache\_probe")


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def find_sample():
    """找一个真实 .aep 当样本。"""
    for base in (Path(r"E:\YZP\AE"), Path(r"D:\Users\ysm\Documents")):
        if not base.is_dir():
            continue
        for p in base.rglob("*.aep"):
            try:
                if p.is_file() and p.stat().st_size > 1000:
                    return p
            except OSError:
                continue
    return None


def main():
    a = ad.Adobe(load_config())

    print("\n=== 1. 环境 ===")
    check("找到 aerender", a.aerender is not None, "没装 AE 或路径变了")
    check("找到 AfterFX", a.aefx is not None, "同上")
    check("cache 不在 C 盘", str(a.root)[0].upper() != "C",
          f"工作目录 {a.root}")
    env = a._env()
    check("TMP 不在 C 盘", not str(env.get("TMP", "")).upper().startswith("C:"),
          str(env.get("TMP")))

    print("\n=== 2. 模板表 ===")
    check("png -> 隐藏模板", "_HIDDEN" in ad._AE_TEMPLATE["png"],
          ad._AE_TEMPLATE["png"])
    check("psd -> Photoshop", ad._AE_TEMPLATE["psd"] == "Photoshop")
    check("tif 名字带尾空格",
          ad._AE_TEMPLATE["tif"].endswith(" "),
          repr(ad._AE_TEMPLATE["tif"]))

    print("\n=== 3. JS 字面量转义 ===")
    check("反斜杠换正斜杠", ad._js_str(r"F:\A\b.png") == "'F:/A/b.png'",
          ad._js_str(r"F:\A\b.png"))
    check("单引号转义", ad._js_str("a'b") == "'a\\'b'", ad._js_str("a'b"))

    sample = find_sample()
    if not sample:
        print("\n没找到 .aep 样本，后面的实测跳过")
        return report()

    print(f"\n样本：{sample}")

    if ad._ae_running():
        print("\n⚠ AE 正在运行 —— `-r` 不会执行。请先关掉 AE 再跑。")
        print("   (已通过的环境检查仍有效)")
        return report()

    print("\n=== 4. 冷启动探测合成名 ===")
    a._comps_cache.clear()
    t0 = time.time()
    comps, note = a.list_comps(sample, timeout_s=180)
    dt = round(time.time() - t0, 1)
    check("探测到合成", len(comps) >= 1, note)
    if comps:
        print(f"      {dt}s，合成：{comps}")
        check("合成有尺寸", bool(comps[0].get("size")), str(comps[0]))

        print("\n=== 5. 缓存命中 ===")
        t0 = time.time()
        comps2, note2 = a.list_comps(sample)
        dt2 = round(time.time() - t0, 2)
        check("二次走缓存", "缓存" in note2, note2)
        check("缓存 < 0.5s", dt2 < 0.5, f"{dt2}s")
        check("缓存内容一致", comps2 == comps, "")

        print("\n=== 6. 真渲染 3 帧（PNG 序列）===")
        SCRATCH.mkdir(parents=True, exist_ok=True)
        for q in SCRATCH.glob("t3_*.png"):
            q.unlink()
        t0 = time.time()
        ok, msg = a.render_ae(
            sample, out=str(SCRATCH / "t3_[#####].png"), start=0, end=2)
        dt = round(time.time() - t0, 1)
        check("渲染成功", ok, msg)
        print(f"      {dt}s — {msg}")

        outdir = SCRATCH
        pngs = sorted(outdir.glob("t3_*.png"))
        check("出的是 PNG 不是 AVI", len(pngs) >= 1,
              f"只找到 {len(pngs)} 张")
        if pngs:
            check("PNG 有内容", pngs[0].stat().st_size > 1000,
                  f"{pngs[0].stat().st_size} 字节")
            check("帧数对（0~2 共 3 帧）", len(pngs) == 3, str(len(pngs)))
            check("文件头是 PNG", pngs[0].read_bytes()[:4] == b"\x89PNG",
                  pngs[0].read_bytes()[:8].hex())
            total = sum(q.stat().st_size for q in pngs) / 1048576
            check("3 帧 < 5MB（说明没渲成无损 AVI）", total < 5,
                  f"{total:.1f}MB")
        # 清理
        for q in pngs:
            try:
                q.unlink()
            except OSError:
                pass

    print("\n=== 7. 错误路径 ===")
    ok, msg = a.render_ae("E:/不存在的.aep")
    check("不存在的工程报错", not ok and "不存在" in msg, msg)

    ok, msg = a.render_ae(sample, comp="绝对没有这个合成")
    check("合成名错时不静默成功", not ok, msg)

    return report()


def report():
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
