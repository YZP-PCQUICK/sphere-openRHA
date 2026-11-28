"""SPSS 统计分析能力测试。

不驱动 stats.exe（桌面版批处理静默失败），而是用 pyreadstat 读数据、
pandas/scipy/statsmodels 做统计。这里验证每个统计方法与已知答案一致。

跑法：
    .venv\\Scripts\\python.exe boot\\probe_spss.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

from bot.senses import spss as S  # noqa: E402

OK, BAD = [], []


def check(name, cond, detail=""):
    if cond:
        OK.append(name)
        print(f"  PASS  {name}")
    else:
        BAD.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def main():
    print("\n=== 准备测试数据 ===")
    # 构造一组已知答案的数据
    np.random.seed(42)
    df = pd.DataFrame({
        "组别": ["A"] * 20 + ["B"] * 20,
        "成绩": list(np.random.normal(70, 5, 20))
              + list(np.random.normal(80, 5, 20)),
        "年龄": list(np.random.randint(18, 25, 40)),
        "性别": (["男", "女"] * 20),
    })
    print(f"  数据：{len(df)} 行 × {len(df.columns)} 列")

    print("\n=== 1. 描述统计 ===")
    rows = S.descriptives(df, ["成绩", "年龄"])
    check("能算描述统计", len(rows) == 2, str(len(rows)))
    if rows:
        r = rows[0]
        check("N 正确", r["N"] == 40, str(r["N"]))
        check("均值是数值", isinstance(r["均值"], float), str(r["均值"]))
        # 和 pandas 对照
        expect = float(df["成绩"].mean())
        check("均值与 pandas 一致", abs(r["均值"] - expect) < 1e-6,
              f"{r['均值']} vs {expect}")

    print("\n=== 2. 频数表 ===")
    freq = S.frequencies(df, "性别")
    check("频数表有 2 行", len(freq) == 2, str(len(freq)))
    if len(freq) == 2:
        total = sum(x["频数"] for x in freq)
        check("频数合计正确", total == 40, str(total))
        check("百分比合计约 100", abs(sum(x["百分比"] for x in freq) - 100) < 0.5,
              str(sum(x["百分比"] for x in freq)))

    print("\n=== 3. 交叉表 ===")
    tab = S.crosstab(df, "组别", "性别")
    check("交叉表维度正确", tab.shape == (2, 2), str(tab.shape))
    check("交叉表合计正确", int(tab.values.sum()) == 40, str(tab.values.sum()))

    print("\n=== 4. 独立样本 t 检验 ===")
    res = S.t_test(df, "成绩", "组别")
    check("t 值算出来", isinstance(res["t"], float), str(res.get("t")))
    check("p 值在 0~1", 0 <= res["p"] <= 1, str(res["p"]))
    # A 组均值 70、B 组 80，差 10，标准差 5，应该有显著差异
    check("两组均值差明显", abs(res["组2 均值"] - res["组1 均值"]) > 5,
          f"{res['组1 均值']:.1f} vs {res['组2 均值']:.1f}")
    check("p 值显著（<0.05）", res["p"] < 0.05, str(res["p"]))
    # 和 scipy 直接对照
    from scipy import stats as st
    a = df.loc[df["组别"] == "A", "成绩"]
    b = df.loc[df["组别"] == "B", "成绩"]
    t_expect, p_expect = st.ttest_ind(a, b)
    check("t 值与 scipy 一致", abs(res["t"] - t_expect) < 1e-6, str(res["t"]))
    check("p 值与 scipy 一致", abs(res["p"] - p_expect) < 1e-9, str(res["p"]))

    print("\n=== 5. 方差分析 ===")
    df3 = pd.DataFrame({
        "组": ["A"] * 15 + ["B"] * 15 + ["C"] * 15,
        "值": list(np.random.normal(10, 2, 15))
             + list(np.random.normal(12, 2, 15))
             + list(np.random.normal(14, 2, 15)),
    })
    ares = S.anova(df3, "值", "组")
    check("ANOVA 有三组", ares["组数"] == 3, str(ares["组数"]))
    check("ANOVA F 值有效", ares["F"] > 0, str(ares["F"]))
    from scipy import stats as st2
    f_expect, p_expect2 = st2.f_oneway(
        df3.loc[df3["组"] == "A", "值"],
        df3.loc[df3["组"] == "B", "值"],
        df3.loc[df3["组"] == "C", "值"],
    )
    check("F 与 scipy 一致", abs(ares["F"] - f_expect) < 1e-6, str(ares["F"]))

    print("\n=== 6. 相关分析 ===")
    corr, pvals = S.correlation(df, ["成绩", "年龄"])
    check("相关矩阵 2x2", corr.shape == (2, 2), str(corr.shape))
    check("对角线为 1", abs(corr.iloc[0, 0] - 1.0) < 1e-9, str(corr.iloc[0, 0]))
    check("矩阵对称", abs(corr.iloc[0, 1] - corr.iloc[1, 0]) < 1e-9, "")

    print("\n=== 7. 线性回归 ===")
    dfr = pd.DataFrame({
        "y": [1, 3, 5, 7, 9, 11, 13, 15],
        "x1": [1, 2, 3, 4, 5, 6, 7, 8],
    })
    rres = S.regression(dfr, "y", ["x1"])
    check("回归有结果", rres["N"] == 8, str(rres["N"]))
    # y = 2*x - 1，应该完全拟合
    check("R² 接近 1", rres["R²"] > 0.999, str(rres["R²"]))
    if rres["系数"]:
        slope = [c for c in rres["系数"] if c["变量"] == "x1"]
        check("斜率约 2", slope and abs(slope[0]["系数 B"] - 2) < 1e-6,
              str(slope[0]["系数 B"] if slope else "无"))

    print("\n=== 8. 表格排版 ===")
    text = S.format_table(rows)
    check("表格非空", len(text) > 20, str(len(text)))
    check("有中文列名", "变量" in text, text[:40])
    lines = text.split("\n")
    check("有多行", len(lines) >= 3, str(len(lines)))

    print("\n=== 9. 错误处理 ===")
    try:
        S.descriptives(pd.DataFrame({"文字": ["a", "b"]}))
        check("无数值变量应报错", False, "没报错")
    except S.SpssError:
        check("无数值变量应报错", True)

    try:
        S.frequencies(df, "不存在的列")
        check("列不存在应报错", False, "没报错")
    except S.SpssError:
        check("列不存在应报错", True)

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
