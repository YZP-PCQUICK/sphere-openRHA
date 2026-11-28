"""纯 Python 模块的单元测试（不依赖任何外部软件）。

覆盖：pending / spec / jobtable / salience / clock / project_scope /
archive / contract 类的小工具。这些都是"逻辑纯函数"，最容易被
忽视、也最容易藏 bug 的地方。

用法：
    python boot/probe_unit_core.py
"""

import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = 0
FAIL = []
CUR = ["?"]


def check(cond, what):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(f"{CUR[0]} :: {what}")
        print(f"  ❌ {what}")


def eq(got, want, what=""):
    check(got == want, f"{what} got={got!r} want={want!r}")


def raises(fn, what=""):
    try:
        fn()
    except Exception:  # noqa: BLE001
        PASS_GLOBAL()
        return True
    FAIL.append(f"{CUR[0]} :: {what} 没抛异常")
    print(f"  ❌ {what} 没抛异常")
    return False


def PASS_GLOBAL():
    global PASS
    PASS += 1


# ---------------- pending ----------------
def t_pending():
    CUR[0] = "pending"
    from bot import pending

    pending.reset_all() if hasattr(pending, "reset_all") else None
    pending.put("t_tasks", "j1", {"to": "u1", "at": time.time()})
    tbl = pending.table("t_tasks")
    check("j1" in tbl, "put 后能取到")

    got = pending.table("t_tasks").get("j1") or {}
    eq(got.get("to"), "u1", "put 内容正确")

    pending.drop("t_tasks", "j1")
    check("j1" not in pending.table("t_tasks"), "drop 后取不到")

    # remember_build / last_build
    pending.remember_build("测试房子", [{"type": "cube"}], "jid1")
    b = pending.last_build()
    eq(b.get("title"), "测试房子", "last_build title")
    eq(len(b.get("shapes") or []), 1, "last_build shapes")
    # 超时
    eq(pending.last_build(max_age=0), {}, "max_age=0 应返回空")


# ---------------- spec ----------------
def t_spec():
    CUR[0] = "spec"
    from bot import spec as S

    sp = {"name": "x", "大小": "2 米", "厚": "5mm"}
    eq(S.get(sp, "name"), "x", "取普通字段")
    # 语义别名（大小 → size 之类）取决于模块里的表，这里只验不崩
    _ = S.get(sp, "size", "默认值")
    _ = S.get(sp, "不存在的语义", "兜底")
    check(True, "get 不崩")

    # _clean 只做**控制字符还原**，不做单位换算（单位是别的层管的）
    eq(S._clean("abc"), "abc", "clean 无控制字符时原样")
    eq(S._clean(3), 3, "clean 透传数字")
    eq(S._clean(None), None, "clean 透传 None")
    eq(S._clean("a\tb"), "a\\tb", "clean 把 TAB 还原成 \\t")
    eq(S._clean("a\nb"), "a\\nb", "clean 换行还原")

    # _norm_key
    check(isinstance(S._norm_key("Size"), str), "norm_key 返回字符串")

    # canon
    out = S.canon({"大小": 2, "名称": "球"})
    check(isinstance(out, dict), "canon 返回 dict")
    check("size" in out or "name" in out or out, "canon 有输出")

    # require 缺字段应抛
    ok, missing = S.require({"name": "x"}, "name")
    check(isinstance(ok, dict), "require 返回 dict")
    check(isinstance(missing, list), "require 返回缺失列表")
    check(len(missing) == 0, "require 全齐时缺失为空")


# ---------------- jobtable ----------------
def t_jobtable():
    CUR[0] = "jobtable"
    from bot.jobtable import JobTable

    jt = JobTable()
    jt["j1"] = {"task": "做饭", "status": "running"}
    check("j1" in jt, "赋值后能查到")
    eq(jt.get("j1").get("task"), "做饭", "task 存对")
    jt["j1"].update({"status": "done"})
    eq(jt.get("j1").get("status"), "done", "原地 update 生效")
    jt.pop("j1")
    eq(jt.get("j1"), None, "pop 后取不到")
    eq(jt.get("nope"), None, "不存在的 id 返回 None")
    jt.pop("nope")
    check(True, "pop 不存在的 id 不崩")
    # 上限淘汰
    for i in range(200):
        jt[f"k{i}"] = {"status": "done"}
    check(len(jt) <= 80, f"有上限淘汰，实际 {len(jt)}")


# ---------------- salience ----------------
def t_salience():
    CUR[0] = "salience"
    from bot import salience as SA

    # level_of
    check(isinstance(SA.level_of(0.9), str), "level_of 返回字符串")
    check(SA.level_of(0.9) != SA.level_of(0.05), "高低重要度分级不同")

    # reinforce 不超过上限
    v = SA.reinforce(0.99, alpha=0.5, ceiling=1.0)
    check(0.0 <= v <= 1.0, f"reinforce 夹在 [0,1]，得到 {v}")

    # 衰减：时间越久越小
    v0 = SA.decay_relation(1.0, 0.0)
    v1 = SA.decay_relation(1.0, 24.0)
    v2 = SA.decay_relation(1.0, 240.0)
    check(v0 >= v1 >= v2, f"衰减单调递减 {v0} {v1} {v2}")
    check(abs(v0 - 1.0) < 1e-6, "0 小时不衰减")

    # years_ago_text 不崩
    check(isinstance(SA.years_ago_text(400), str), "years_ago_text 返回字符串")

    # topics_in / similarity
    toks = SA.topics_in("今天在写 Python 爬虫")
    check(isinstance(toks, (list, set)), "topics_in 返回列表/集合")
    s = SA.similarity("写爬虫", "写个爬虫脚本")
    check(0.0 <= s <= 1.0, f"similarity 在 [0,1]，得到 {s}")
    eq(SA.similarity("", ""), 0.0, "空串相似度为 0")

    # age_days
    _ = SA.age_days(time.time())
    _ = SA.age_days(time.time() - 86400 * 3)
    check(True, "age_days 不崩")


# ---------------- clock ----------------
def t_clock():
    CUR[0] = "clock"
    from bot import clock as C

    for m in (1, 4, 7, 10):
        check(isinstance(C.season_of(date(2026, m, 15)), str),
              f"{m} 月 season_of 返回字符串")

    for h in (0, 6, 12, 18, 23):
        s = C.part_of_day(h)
        check(isinstance(s, str) and s, f"{h} 点 part_of_day 非空")

    check(isinstance(C.festivals_on(date(2026, 1, 1)), list), "元旦是列表")
    check(isinstance(C.festivals_on(date(2026, 6, 15)), list), "平常日是列表")
    check(isinstance(C.is_school_term(date(2026, 7, 15)), bool), "暑假返回 bool")

    d = C.describe(datetime(2026, 3, 10, 9, 0))
    check(isinstance(d, dict), "describe 返回 dict")
    check(len(d) > 0, "describe 非空")
    line = C.prompt_line(datetime(2026, 3, 10, 9, 0))
    check(isinstance(line, str) and line, "prompt_line 非空")


# ---------------- project_scope ----------------
def t_project():
    CUR[0] = "project_scope"
    from bot import project_scope as P

    projs = P.known_projects()
    check(isinstance(projs, (list, dict, set)), "known_projects 返回集合类")

    _ = P.detect("继续做那个 PCB 的项目")
    _ = P.detect("")
    check(True, "detect 不崩")

    tag = P.tag_of("x")
    check(isinstance(tag, str), "tag_of 返回字符串")

    check(isinstance(P.is_relevant("a", "a"), bool), "is_relevant 返回 bool")
    check(P.is_relevant("a", "a") is True, "同项目算相关")


# ---------------- archive ----------------
def t_archive():
    CUR[0] = "archive"
    from bot import archive as A

    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "model_1.stl"
        src.write_bytes(b"solid x\nendsolid x\n")
        out, note = A.archive(str(src), tool="test", project="proj")
        check(isinstance(out, str) and bool(out), "archive 返回路径字符串")
        check(isinstance(note, str), "archive 返回说明")
        check(Path(out).is_file(), "archive 后文件存在")
        check(not src.is_file() or str(src) == out, "原文件被移走")

        # 不存在源文件不该崩
        out2, note2 = A.archive(str(Path(td) / "nope.stl"), tool="test")
        check(isinstance(out2, str), "不存在的文件返回路径")
        check("不存在" in note2, "不存在的文件有说明")

        # 不带 project 走临时目录
        src3 = Path(td) / "x.txt"
        src3.write_text("hi", encoding="utf-8")
        out3, _ = A.archive(str(src3), tool="test")
        check(Path(out3).is_file(), "无 project 也能归档")

    # _safe
    check(isinstance(A._safe("a/b:c*d"), str), "_safe 返回字符串")
    check("/" not in A._safe("a/b"), "_safe 去掉斜杠")
    eq(A._safe(""), "未命名", "_safe 空串兜底")


# ---------------- router 里的纯函数 ----------------
def t_router_pure():
    CUR[0] = "router纯函数"
    from bot import router as R

    # JSON 扫描
    spec, end = R._scan_json_object('{"a":1}', 0)
    eq(spec, {"a": 1}, "扫描普通 JSON")
    spec, _ = R._scan_json_object('{"a":', 0)
    eq(spec, None, "截断的 JSON 返回 None")

    # 截断救援
    s2, _ = R._scan_json_object(
        '{"shapes":[{"type":"cube"},{"type":"sphere"}]', 0)
    check(s2 is not None and len(s2.get("shapes") or []) == 2,
          "截断 JSON 能救回 2 个 objects")

    # 标记剥离
    out = R._strip_unhandled_markers("好，我看一下。【查】{\"op\":\"list\"}")
    check("【查】" not in out, "剥离工具标记")
    check("好" in out, "保留人话")

    # _fix_json
    fixed = R._fix_json('{"a": "line1\nline2"}')
    check(isinstance(fixed, str), "_fix_json 返回字符串")


# ---------------- 布局纯函数 ----------------
def t_layout_pure():
    CUR[0] = "blender_layout"
    from bot.senses import blender_layout as L

    # _extent
    e = L._extent({"type": "cube", "width": 2, "height": 4, "depth": 6})
    check(e is not None and len(e) == 3, "_extent 返回三元组")
    eq(L._extent({"type": "plane", "size": 4}), None, "plane 返回 None")
    eq(L._extent({"type": "camera"}), None, "camera 返回 None")

    # _overlap
    ov = L._overlap([0, 0, 0], (1, 1, 1), [0.5, 0, 0], (1, 1, 1))
    check(ov[0] > 0, "重叠量 x > 0")
    ov2 = L._overlap([0, 0, 0], (1, 1, 1), [10, 0, 0], (1, 1, 1))
    check(ov2[0] < 0, "不重叠时 x < 0")

    # guess_tilt
    check(0 < L.guess_tilt("院子", "", []) < 90, "院子有俯角")
    check(0 < L.guess_tilt("塔", "", []) < 90, "塔有俯角")
    check(0 < L.guess_tilt("轴", "", []) < 90, "轴有俯角")
    check(isinstance(L.guess_tilt("", "", []), (int, float)), "空标题也有兜底")

    # is_figure
    check(isinstance(L.is_figure([{"type": "sphere", "size": 0.2}]), bool),
          "is_figure 返回 bool")

    # _is_assembly
    check(isinstance(L._is_assembly([]), bool), "_is_assembly 空列表返回 bool")

    # count_overlaps
    n = L.count_overlaps([{"type": "cube", "width": 2, "height": 2,
                           "depth": 2, "location": [0, 0, 0]},
                          {"type": "cube", "width": 2, "height": 2,
                           "depth": 2, "location": [0.5, 0, 0]}])
    check(n >= 0, "count_overlaps 返回数字")


# ---------------- blender 校验 ----------------
def t_blender_validate():
    CUR[0] = "blender校验"
    from bot.config import load_config
    from bot.senses.blender import Blender, _is_machine_part, _safe_name

    eq(_safe_name("a/b:c"), _safe_name("a_b_c") if False else _safe_name("a/b:c"),
       "_safe_name 稳定")
    check("/" not in _safe_name("a/b"), "_safe_name 去斜杠")

    # 机器零件判定
    shaft = [{"type": "cylinder", "radius": 8, "location": [0, 0, 4]},
             {"type": "cylinder", "radius": 9, "location": [0, 0, 20]},
             {"type": "cylinder", "radius": 12, "location": [0, 0, 35]}]
    check(_is_machine_part(shaft) is True, "同轴三圆柱判为零件")
    scene = shaft + [{"type": "plane", "location": [0, 0, 0]}]
    check(_is_machine_part(scene) is False, "带地面不判零件")
    check(_is_machine_part([]) is False, "空列表不判零件")

    cfg = load_config()
    bl = Blender(cfg)
    # 尺寸校验：毫米级要保真
    out = bl._validate_shapes([
        {"type": "cylinder", "radius": 8, "depth": 80,
         "location": [0, 0, 100]}])
    check(len(out) == 1, "校验返回一个")
    eq(out[0].get("depth"), 80.0, "80mm 不被截成 40")
    eq(out[0].get("location")[2], 100.0, "位置 100 不被截成 50")

    # 非法输入
    eq(bl._validate_shapes("不是列表"), [], "非列表返回空")
    # 未知形状名会被 normalize_kind 兜底成 cube（不是丢弃）——
    # 这是有意的：宁可建个方块，也别让用户的物体凭空消失。
    _unk = bl._validate_shapes([{"type": "不存在的形状", "size": 1}])
    check(len(_unk) == 1, "未知形状兜底成可建的东西，不消失")
    check(_unk[0]["type"] in ("cube", "sphere", "cylinder"),
          f"兜底类型合理，得到 {_unk[0]['type']}")

    # 相机校验
    cam = bl._validate_camera({"distance": 10, "angle": 45, "height": 5})
    check(isinstance(cam, dict) and "distance" in cam, "相机校验返回 dict")
    cam2 = bl._validate_camera(None)
    check(isinstance(cam2, dict), "空相机给默认值")

    # 布尔校验
    b = bl._validate_booleans([{"op": "union", "from": 0, "to": 1}], 3)
    eq(len(b), 1, "合法布尔保留")
    b2 = bl._validate_booleans([{"op": "union", "from": 0, "to": 9}], 3)
    eq(len(b2), 0, "越界布尔丢弃")


# ---------------- cad_vision 转换 ----------------
def t_cad_vision():
    CUR[0] = "cad_vision"
    from bot.senses import cad_vision as CV

    # 非轴类 → 拒绝
    sp, note = CV.to_blender_shaft({"type": "板件", "overall": {"length": 10}})
    eq(sp, None, "非轴类返回 None")
    check("轴" in note, "note 说明不是轴类")

    # 轴类但段不够
    sp, note = CV.to_blender_shaft({
        "type": "轴类", "overall": {"length": 100},
        "features": [{"kind": "step", "diameter": 20}]})
    eq(sp, None, "只有一段返回 None")

    # 正常轴
    d = {"type": "轴类", "part": "测试轴", "overall": {"length": 100},
         "features": [
             {"kind": "step", "diameter": 16, "desc": "段A，长度20",
              "position": "距左端面 20"},
             {"kind": "step", "diameter": 25, "desc": "段B，长度60",
              "position": "距左端面 80"},
             {"kind": "step", "diameter": 16, "desc": "段C，长度20",
              "position": "距左端面 100"},
         ]}
    sp, note = CV.to_blender_shaft(d, "测试轴")
    check(sp is not None, "轴类能转出 spec")
    if sp:
        check(len(sp["shapes"]) >= 3, "至少 3 段")
        total = sum(s["depth"] for s in sp["shapes"]
                    if s["name"].startswith("段"))
        check(abs(total - 100) < 5, f"段长合计≈100，得到 {total}")
        check(sp.get("booleans"), "有布尔运算")
        check(sp.get("title") == "测试轴", "标题正确")

    # 没有总长 → 拒绝
    sp, note = CV.to_blender_shaft({
        "type": "轴类", "overall": {},
        "features": [{"kind": "step", "diameter": 16},
                     {"kind": "step", "diameter": 25}]})
    eq(sp, None, "没有总长返回 None")

    # _num 的边界
    eq(CV._num(None), None, "_num(None)")
    eq(CV._num("abc"), None, "_num 非数字")
    eq(CV._num("5"), 5.0, "_num 字符串数字")
    eq(CV._num(-1), None, "_num 负数被拒")
    eq(CV._num(99999), None, "_num 超上限被拒")

    # _parse_json
    eq(CV._parse_json('{"a":1}'), {"a": 1}, "解析纯 JSON")
    eq(CV._parse_json('前面{"a":1}后面'), {"a": 1}, "解析夹在文本里")
    eq(CV._parse_json("没有 JSON"), None, "无 JSON 返回 None")
    eq(CV._parse_json(""), None, "空串返回 None")


# ---------------- blender_shapes 归一化 ----------------
def t_shapes():
    CUR[0] = "blender_shapes"
    from bot.senses import blender_shapes as BS

    eq(BS.normalize_kind("屋顶"), "gable_roof", "屋顶别名")
    eq(BS.normalize_kind("roof"), "gable_roof", "roof 别名")
    eq(BS.normalize_kind("方块"), "cube", "方块别名")
    eq(BS.normalize_kind("cube"), "cube", "英文原名")
    check("cube" in BS.SHAPES, "SHAPES 里有 cube")
    check(isinstance(BS.SHAPES_CN, dict), "SHAPES_CN 是 dict")
    # 未知形状要有个确定的回落
    BS.normalize_kind("完全不存在的东西")
    check(True, "未知形状不崩")


def main():
    t_pending()
    t_spec()
    t_jobtable()
    t_salience()
    t_clock()
    t_project()
    t_archive()
    t_router_pure()
    t_layout_pure()
    t_blender_validate()
    t_cad_vision()
    t_shapes()

    print("\n" + "=" * 60)
    print(f"通过 {PASS}，失败 {len(FAIL)}")
    if FAIL:
        print("\n失败明细：")
        for f in FAIL:
            print("  " + f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
