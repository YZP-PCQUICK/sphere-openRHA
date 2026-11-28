"""SPSS 数据分析：读 .sav 做统计，产 SPSS 风格的结果。

## 为什么不驱动 stats.exe

实测：`stats.exe <syntax.sps> -nologo` 退出码 0，但**什么都不产出**——
没有 .spv、没有日志、事件日志里也没有记录。GUI 能正常打开（license 没问题），
说明是桌面版的批处理模式有限制，不是配置错误。
`-production` 那个参数是 IBM SPSS Statistics **Server** 的作业模式，
桌面版用不了。

## 所以走这条路

用 pyreadstat 直接读 .sav（含变量标签、值标签、缺失值定义），
用 pandas + scipy + statsmodels 做统计，输出成**SPSS 风格的表格文本**。

好处：
- 不依赖 license、不开 GUI、锁屏也能跑
- 结果可复现、可测试（不像 GUI 自动化那样飘）
- 能做 SPSS 的绝大部分常用分析

代价：
- 不是"真的在 SPSS 里跑的"，个别 SPSS 专有过程（如某些自定义过程）没有
- 输出是自己排版的中文表格，不是 .spv 文件

对"帮我算一下这份问卷的统计"这类需求，这条路又快又稳。
需要 .spv 成品时再让人在 SPSS 里点一次导出。
"""
import io
import math
import threading
from pathlib import Path

import numpy as np
import pandas as pd


class SpssError(Exception):
    pass


# ---------- 读数据 ----------

def load(path, use_labels=True):
    """读 .sav / .zsav / .por，返回 (DataFrame, 元信息)。

    use_labels=True 时把值标签（1=男 2=女）换成文字，读起来更直观。
    """
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise SpssError(f"文件不存在：{p}")
    if p.suffix.lower() not in (".sav", ".zsav", ".por"):
        raise SpssError("只支持 SPSS 数据文件（.sav/.zsav/.por）")

    try:
        import pyreadstat
    except ImportError:
        raise SpssError("缺 pyreadstat（pip install pyreadstat）") from None

    meta = {}
    try:
        df, meta = pyreadstat.read_sav(
            str(p), apply_value_formats=bool(use_labels)
        )
    except Exception as exc:  # noqa: BLE001
        raise SpssError(f"读不了：{type(exc).__name__}: {str(exc)[:120]}") from exc

    return df, {
        "file": p.name,
        "path": str(p),
        "rows": int(getattr(meta, "number_rows", len(df)) if meta else len(df)),
        "cols": int(getattr(meta, "number_columns", len(df.columns)) if meta else len(df.columns)),
        "labels": dict(getattr(meta, "column_names_to_labels", {}) or {}),
        "value_labels": dict(getattr(meta, "variable_value_labels", {}) or {}),
        "missing": dict(getattr(meta, "missing_ranges", {}) or {}),
        "variables": list(df.columns),
    }


def describe_file(path):
    """只看元信息，不读全部数据。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise SpssError("文件不存在")
    try:
        import pyreadstat

        _, meta = pyreadstat.read_sav(
            str(p), metadataonly=True
        )
    except Exception as exc:  # noqa: BLE001
        raise SpssError(f"读不了：{str(exc)[:120]}") from exc

    return {
        "file": p.name,
        "rows": int(meta.number_rows or 0),
        "cols": int(meta.number_columns or 0),
        "variables": list(meta.column_names or []),
        "labels": dict(meta.column_names_to_labels or {}),
        "value_labels": dict(meta.variable_value_labels or {}),
    }


def _numeric(df, cols=None):
    """挑出数值列。"""
    if cols:
        keep = [c for c in cols if c in df.columns]
    else:
        keep = list(df.columns)
    out = df[keep].apply(pd.to_numeric, errors="coerce")
    return out.dropna(how="all", axis=1)


# ---------- 描述统计 ----------

def descriptives(df, cols=None):
    """描述统计：N、均值、标准差、最小、最大、偏度、峰度。

    对应 SPSS 的 DESCRIPTIVES / FREQUENCIES STATISTICS=ALL。
    """
    num = _numeric(df, cols)
    if num.empty:
        raise SpssError("没有可分析的数值变量")

    rows = []
    for name in num.columns:
        s = num[name].dropna()
        n = len(s)
        if n == 0:
            continue
        rows.append({
            "变量": str(name),
            "N": n,
            "均值": float(s.mean()),
            "标准差": float(s.std(ddof=1)) if n > 1 else 0.0,
            "最小": float(s.min()),
            "最大": float(s.max()),
            "偏度": float(s.skew()) if n > 2 else 0.0,
            "峰度": float(s.kurt()) if n > 3 else 0.0,
        })
    return rows


def frequencies(df, col):
    """频数表。对应 SPSS 的 FREQUENCIES。"""
    if col not in df.columns:
        raise SpssError(f"没有这个变量：{col}")
    s = df[col].dropna()
    counts = s.value_counts().head(50)
    total = len(df)
    rows = []
    for value, cnt in counts.items():
        rows.append({
            "值": str(value),
            "频数": int(cnt),
            "百分比": round(100.0 * cnt / total, 1) if total else 0,
        })
    return rows


def crosstab(df, row_col, col_col, normalize=False):
    """交叉表。对应 SPSS 的 CROSSTABS。"""
    for c in (row_col, col_col):
        if c not in df.columns:
            raise SpssError(f"没有这个变量：{c}")
    try:
        tab = pd.crosstab(df[row_col], df[col_col])
    except Exception as exc:  # noqa: BLE001
        raise SpssError(f"做不了交叉表：{str(exc)[:100]}") from exc
    if normalize:
        tab = tab.div(tab.sum().sum()) * 100
    return tab


# ---------- 推断统计 ----------

def t_test(df, col, group_col):
    """独立样本 t 检验。对应 SPSS 的 T-TEST GROUPS。"""
    from scipy import stats as st

    for c in (col, group_col):
        if c not in df.columns:
            raise SpssError(f"没有这个变量：{c}")
    data = df[[col, group_col]].copy()
    data[col] = pd.to_numeric(data[col], errors="coerce")
    data = data.dropna()
    groups = data[group_col].unique()
    if len(groups) != 2:
        raise SpssError(f"分组变量得有正好两组，现在有 {len(groups)} 组")
    a = data.loc[data[group_col] == groups[0], col]
    b = data.loc[data[group_col] == groups[1], col]
    if len(a) < 2 or len(b) < 2:
        raise SpssError("每组至少要两个样本")

    t, p = st.ttest_ind(a, b, equal_var=True)
    # 这里用等方差假设的 t 检验（SPSS 表里第一行）。
    # Levene 方差齐性检验单独给，方便判断该看哪一行。
    lev_w, lev_p = st.levene(a, b)
    return {
        "变量": str(col),
        "分组": [str(groups[0]), str(groups[1])],
        "组1 N": len(a), "组1 均值": float(a.mean()),
        "组2 N": len(b), "组2 均值": float(b.mean()),
        "t": float(t),
        "df": float(len(a) + len(b) - 2),
        "p": float(p),
        "Levene F": float(lev_w),
        "Levene p": float(lev_p),
        "方差齐性": "齐" if lev_p > 0.05 else "不齐（看图第二行）",
    }


def anova(df, col, group_col):
    """单因素方差分析。对应 SPSS 的 ONEWAY。"""
    from scipy import stats as st

    for c in (col, group_col):
        if c not in df.columns:
            raise SpssError(f"没有这个变量：{c}")
    data = df[[col, group_col]].copy()
    data[col] = pd.to_numeric(data[col], errors="coerce")
    data = data.dropna()
    groups = [
        g[col].values for _, g in data.groupby(group_col)
        if len(g) >= 2
    ]
    if len(groups) < 2:
        raise SpssError("至少要有两组、每组两个样本")

    f, p = st.f_oneway(*groups)
    # 组间/组内平方和
    grand = data[col].mean()
    ss_between = sum(len(g) * (g.mean() - grand) ** 2 for g in groups)
    ss_within = sum(((g - g.mean()) ** 2).sum() for g in groups)
    df_between = len(groups) - 1
    df_within = sum(len(g) for g in groups) - len(groups)
    return {
        "变量": str(col),
        "分组变量": str(group_col),
        "组数": len(groups),
        "F": float(f),
        "p": float(p),
        "df1": df_between,
        "df2": df_within,
        "组间平方和": float(ss_between),
        "组内平方和": float(ss_within),
    }


def correlation(df, cols=None):
    """皮尔逊相关矩阵。对应 SPSS 的 CORRELATIONS。"""
    num = _numeric(df, cols)
    if num.shape[1] < 2:
        raise SpssError("至少要有两个数值变量")
    corr = num.corr(method="pearson")
    # p 值矩阵
    n = num.shape[0]
    pvals = pd.DataFrame(index=corr.index, columns=corr.columns, dtype=float)
    for i, a in enumerate(corr.columns):
        for b in corr.columns:
            r = corr.loc[a, b]
            if i == 0 and a == b:
                pvals.loc[a, b] = 0.0
                continue
            if pd.isna(r) or abs(r) >= 1.0:
                pvals.loc[a, b] = 0.0
                continue
            # t 检验：t = r*sqrt(n-2)/sqrt(1-r^2)
            from scipy import stats as st

            t = r * math.sqrt(n - 2) / math.sqrt(max(1e-12, 1 - r * r))
            pvals.loc[a, b] = 2 * (1 - st.t.cdf(abs(t), n - 2))
    return corr, pvals


def regression(df, y_col, x_cols):
    """多元线性回归。对应 SPSS 的 REGRESSION。"""
    import statsmodels.api as sm

    if y_col not in df.columns:
        raise SpssError(f"没有因变量：{y_col}")
    xs = [c for c in x_cols if c in df.columns]
    if not xs:
        raise SpssError("没有有效的自变量")

    data = df[[y_col] + xs].copy()
    for c in data.columns:
        data[c] = pd.to_numeric(data[c], errors="coerce")
    data = data.dropna()
    if len(data) < len(xs) + 2:
        raise SpssError(f"样本太少（{len(data)} 行，至少要 {len(xs) + 2}）")

    X = sm.add_constant(data[xs])
    y = data[y_col]
    model = sm.OLS(y, X).fit()

    coefs = []
    for name in model.params.index:
        coefs.append({
            "变量": "常数项" if name == "const" else str(name),
            "系数 B": float(model.params[name]),
            "标准误": float(model.bse[name]),
            "t": float(model.tvalues[name]),
            "p": float(model.pvalues[name]),
        })
    return {
        "因变量": str(y_col),
        "自变量": xs,
        "N": int(model.nobs),
        "R²": float(model.rsquared),
        "调整 R²": float(model.rsquared_adj),
        "F": float(model.fvalue) if model.fvalue is not None else 0.0,
        "F 的 p": float(model.f_pvalue) if model.f_pvalue is not None else 0.0,
        "系数": coefs,
    }


# ---------- 输出排版 ----------

def format_table(rows, headers=None):
    """把 dict 列表排成对齐的文本表格。

    不用 pandas 的 to_string：中文列宽算不准，会长短不齐。
    """
    if not rows:
        return "（没有数据）"
    keys = headers or list(rows[0].keys())
    widths = []
    for k in keys:
        w = max(
            _disp_width(str(k)),
            max(_disp_width(_fmt(v.get(k))) for v in rows),
        )
        widths.append(min(w, 24))

    def line(values):
        cells = []
        for k, w, v in zip(keys, widths, values):
            s = _fmt(v)
            pad = w - _disp_width(s)
            cells.append(s + " " * max(0, pad))
        return "  ".join(cells)

    out = [line([k for k in keys])]
    out.append("  ".join("-" * w for w in widths))
    for r in rows:
        out.append(line([r.get(k) for k in keys]))
    return "\n".join(out)


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        if abs(v) >= 1e5 or (0 < abs(v) < 1e-3):
            return f"{v:.3e}"
        return f"{v:.3f}".rstrip("0").rstrip(".")
    return str(v)


def _disp_width(s):
    """显示宽度：中文算两格。"""
    w = 0
    for ch in str(s):
        w += 2 if ord(ch) > 0x2E80 else 1
    return w
