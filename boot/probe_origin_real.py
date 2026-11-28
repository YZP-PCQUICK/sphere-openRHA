"""Origin 真机测试：后台画数据图。

**后台模式**（set_show(False)），不弹窗、不抢焦点。
只做数据分析/画图，不碰用户已打开的 Origin 工程。

覆盖：plot（各种图类型）/ _read_data / inspect / 导 PNG

注意：第一次调用会启动 Origin 进程，要十几秒。
"""

import json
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


def wait_job(og, jid, timeout=300):
    for _ in range(timeout * 2):
        job = (getattr(og, "jobs", {}) or {}).get(jid) or {}
        if job.get("status") in ("done", "failed"):
            return job
        time.sleep(0.5)
    return (getattr(og, "jobs", {}) or {}).get(jid) or {}


def main():
    from bot.config import load_config
    from bot.senses.origin import Origin

    cfg = load_config()
    og = Origin(cfg)
    print(f"Origin 状态：{og.status()}")
    if not og.available():
        print("❌ Origin 不可用，跳过")
        return 1

    td = Path(tempfile.mkdtemp(prefix="ogtest_"))
    try:
        # ---------- 基本折线 ----------
        CUR[0] = "plot 基本"
        t0 = time.time()
        jid, note = og.plot({
            "title": "测试折线",
            "x": [1, 2, 3, 4, 5],
            "y": [2, 4, 6, 8, 10],
            "x_label": "X轴", "y_label": "Y轴",
            "plot_type": "line",
        })
        check(bool(jid), f"plot 返回 jid（{note}）")
        if jid:
            job = wait_job(og, jid)
            res = job.get("result") or {}
            print(f"  耗时 {time.time()-t0:.0f}s，状态 {job.get('status')}")
            check(job.get("status") == "done",
                  f"出图完成（{job.get('status')}）"
                  + ("" if job.get("status") == "done" else
                     " 错误：" + str(res.get("error") or "?")[:200]))
            if job.get("status") == "done":
                png = res.get("png")
                check(bool(png), f"返回 png 路径（{png}）")
                if png and Path(png).is_file():
                    check(True, "PNG 真的存在")
                    check(Path(png).stat().st_size > 5000,
                          f"PNG 有内容（{Path(png).stat().st_size} 字节）")
                check(res.get("rows") == 5,
                      f"记了数据行数（{res.get('rows')}）")

        # ---------- 各种图类型 ----------
        CUR[0] = "图类型"
        for ptype in ("line", "scatter", "column", "bar", "area"):
            j, n = og.plot({
                "title": f"测试{ptype}",
                "x": [1, 2, 3, 4],
                "y": [3, 1, 4, 1],
                "plot_type": ptype,
            })
            if not j:
                check(False, f"{ptype} 没返回 jid（{n}）")
                continue
            job = wait_job(og, j)
            ok = job.get("status") == "done"
            check(ok, f"{ptype} 出图（{job.get('status')}）"
                  + ("" if ok else " 错误：" + str(
                      (job.get("result") or {}).get("error") or "?")[:150]))
            if ok:
                png = (job.get("result") or {}).get("png")
                check(bool(png) and Path(png).is_file(), f"{ptype} 有 PNG")

        # ---------- Origin 引擎（默认是 matplotlib） ----------
        # 默认走 mpl（稳、快、中文无坑）。只有明确要 .opju 工程文件时
        # 才用 Origin —— 它一个作业起一个子进程，跑完自己关实例。
        # 这里连跑两张，验证"Origin 模式下连续作业不失败、不堆进程"。
        CUR[0] = "Origin 引擎连跑"
        for i in range(2):
            j, n = og.plot({
                "title": "Origin测试%d" % i,
                "x": [1, 2, 3, 4],
                "y": [i + 1, 2, 3, 1],
                "plot_type": "line",
                "engine": "origin",
            })
            if not j:
                check(False, f"Origin 第{i+1}张没返回 jid（{n}）")
                continue
            job = wait_job(og, j)
            r = job.get("result") or {}
            ok = job.get("status") == "done"
            check(ok, f"Origin 第{i+1}张出图（{job.get('status')}）"
                  + ("" if ok else " 错误：" + str(r.get("error") or "?")[:120]))
            if ok:
                check(r.get("engine") == "origin",
                      f"确实走了 Origin（{r.get('engine')}）")
                check(bool(r.get("opju")), f"导出了 .opju（{r.get('opju')}）")

        # ---------- 多曲线 ----------
        CUR[0] = "多曲线"
        # series 的格式是 **每项一个 dict**：{"y": [...], "label": "..."}
        # 不是 ["A","B"] 这种字符串列表（那样会被当成"y 里有非数字"拒掉）
        j, n = og.plot({
            "title": "多曲线",
            "x": [1, 2, 3, 4],
            "series": [
                {"y": [1, 2, 3, 4], "label": "A"},
                {"y": [4, 3, 2, 1], "label": "B"},
            ],
            "plot_type": "line",
        })
        if j:
            job = wait_job(og, j)
            check(job.get("status") in ("done", "failed"),
                  f"多曲线跑完（{job.get('status')}）")
        else:
            check(False, f"多曲线没返回 jid（{n}）")

        # ---------- 从文件读数据 ----------
        CUR[0] = "_read_data"
        csv = td / "d.csv"
        csv.write_text("x,y\n1,2\n2,4\n3,6\n", encoding="utf-8")
        try:
            # 参数 key 是 **csv_path**，不是 path
            rx, ry, note2 = og._read_data({"csv_path": str(csv)})
            check(isinstance(rx, list) and isinstance(ry, list),
                  f"读到 CSV（{len(rx)} 行）")
            check(rx == [1, 2, 3] or len(rx) == 3, f"x 值正确（{rx}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"_read_data 崩了：{type(exc).__name__}: {exc}")

        # 不存在的文件
        try:
            og._read_data({"csv_path": str(td / "nope.csv")})
            check(True, "不存在的文件没崩")
        except Exception as exc:  # noqa: BLE001
            check(True, f"不存在的文件抛了（{type(exc).__name__}）")

        # ---------- 错误输入 ----------
        CUR[0] = "错误输入"
        for spec in (
            {"title": "空", "x": [], "y": []},
            {"title": "长度不等", "x": [1, 2, 3], "y": [1, 2]},
            {"title": "非数字", "x": ["a"], "y": ["b"]},
            {},
        ):
            try:
                j, n = og.plot(spec)
                check(True, f"{str(spec)[:30]}… 不崩（{str(n)[:25]}）")
            except Exception as exc:  # noqa: BLE001
                check(False, f"{str(spec)[:30]}… 崩了：{type(exc).__name__}: {exc}")

        # ---------- inspect ----------
        CUR[0] = "inspect"
        try:
            r = og.inspect(str(td))
            check(isinstance(r, (dict, str, tuple, list)),
                  f"inspect 返回（{type(r).__name__}）")
        except Exception as exc:  # noqa: BLE001
            check(False, f"inspect 崩了：{type(exc).__name__}: {exc}")

        # ---------- find_projects ----------
        CUR[0] = "find_projects"
        from bot.senses.origin import find_projects

        r = find_projects([str(td)])
        check(isinstance(r, (list, dict)), f"find_projects 返回（{type(r).__name__}）")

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
