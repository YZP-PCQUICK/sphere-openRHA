"""Blender 适配器：把自然语言变成建好的 3D 模型和一张渲染图。

安全设计（这是本模块的全部约束，别绕过）：
1. **不执行模型写的 Python**。模型只能选动作 + 填参数，脚本由这里拼装。
   参数全部经过类型/范围校验，字符串过白名单。
2. **无头运行**：--background，不弹窗、不占桌面。
3. **超时硬杀**：默认 180 秒，超时直接 kill 进程树。
4. **产出隔离**：所有输出写在 data/blender/<任务id>/ 下，不碰用户文件。
5. **只读一个模板**：不加载外部 .blend，避免恶意文件里的驱动脚本。

当前支持的动作见 ACTIONS。
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..jobtable import JobTable
from ..config import DATA_DIR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 形状白名单：模型只能从这些里挑
# 形状清单来自形状库（blender_shapes.py），这里只保留"可用的名字"。
# 校验时用它判断 type 合不合法，不再手写第二份。
from .blender_shapes import normalize_kind
from .blender_shapes import SHAPES as _LIB_SHAPES
from .blender_shapes import SHAPES_CN as _LIB_CN

SHAPES = dict(_LIB_CN)
# text 不在形状库里（它要 materials/字体，单独处理）
SHAPES.setdefault("text", "文字")
_LIB_SHAPES.setdefault("text", None)

# 修改器白名单：名字 -> 需要哪些参数
MODIFIERS = {
    "subdivision": "细分曲面（变光滑）",
    "bevel": "倒角（棱角变圆）",
    "solidify": "加厚（平面变实体）",
    "mirror": "镜像",
    "array": "阵列",
    "displace": "置换（加凹凸）",
    "screw": "螺旋",
    "wireframe": "线框",
    "triangulate": "三角化",
}

# 布尔运算类型
BOOL_OPS = {"union": "合并", "difference": "相减", "intersect": "交集"}

# 用 radius 而不是 size 决定大小的形状。size 对它们是**外径**。
#
# 注意：这两个集合会被 __SHAPES_SRC__ 之后内联进 Blender 脚本，
# 因为 add_shape 是模板里的函数，看不到本模块的模块级全局变量。
# 实测漏了这一步 → NameError: name '_RADIAL' is not defined，
# 所有建模任务全崩，日志里只有 "Blender quit"（stderr 被截断）。
_RADIAL = {"sphere", "ico_sphere", "torus", "ring", "arc_tube", "helix",
           "spring", "circle", "disc", "cylinder", "cone", "washer",
           "pulley", "bearing", "gear", "plate"}

# 默认该立起来的径向形状。
# torus / ring 建在 XY 平面（平躺），做轮子、手环、门环时该竖着。
# 实测机器人两个"轮子"平躺在地上、直径 4.67 米，比人还大——
# 看着不像轮子，像地上铺了一圈跑道。
_UPRIGHT = {"torus", "ring"}

# 这些形状**不要**平滑着色：立方体、平面、棱柱、文字平滑后棱角会糊掉，
# 看着像融化了。曲面类（球、圆柱、圆环、锥…）才需要。
_FLAT_SHADED = {"cube", "plane", "circle", "ngon", "polygon_ring", "cross",
                "star", "arrow", "frame", "panel", "brick_wall", "text",
                "staircase", "ladder", "railing", "fence", "door", "window"}

# 自动倒圆角的形状。只挑"实心方块感"最强的几个，倒了角立刻变软陶。
# 楼梯/砖墙/栅栏这类由很多小方块拼的**不要**——每块都倒角会炸面数。
_BEVELED = {"cube", "panel", "door", "window", "frame"}

# **薄片**形状：d就是厚度这一维，没有"高度"可言。
# 主控只给 radius 不给 depth 时，深度不能退成直径（会变成一根
# 半径=r、高=2r 的实心柱）。实测集装箱营地的 disc 半径 5.2
# 渲成一个 10 米高的罐子，把整个场景包住了。
_FLAT_SHAPES = {"disc", "circle", "plane", "ngon", "polygon_ring",
                "ring", "washer"}

# 渲染引擎白名单
ENGINES = {"EEVEE": "BLENDER_EEVEE_NEXT", "CYCLES": "CYCLES", "WORKBENCH": "BLENDER_WORKBENCH"}


class BlenderError(Exception):
    pass


def find_blender():
    """找 blender.exe。优先配置，其次常见路径，最后 PATH。"""
    cands = []
    cfg = os.environ.get("BLENDER_EXE")
    if cfg:
        cands.append(cfg)
    cands += [
        r"F:\software\New Folder\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 5.1\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 5.0\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 4.5\blender.exe",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    found = shutil.which("blender")
    return Path(found) if found else None


def _clamp(value, lo, hi, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _is_machine_part(shapes):
    """这堆东西是不是**一个机械零件**（而不是一片摆在地上的场景）。

    机械零件的特征很稳定：一堆回转体（圆柱/锥/环）**同轴串联**，
    外加几个穿过去的孔。它们的重叠是设计意图，位置是算好的，
    任何"摆位纠偏"都会把零件搞坏。

    实测介轮轴（7 件）：中心孔 φ6×60 被 attach_flags 当成旗杆、
    径向孔被当成旗子挪走，零件直接不成形。

    判据（要同时成立）：
      1. 至少 3 个回转体（cylinder/cone/frustum/torus/gear 等）
      2. 它们沿同一个轴：x、y 两方向的圆心离散度小于最大半径
      3. 没有"地面/平面"——有地面的就是场景，不是零件
    """
    if not isinstance(shapes, (list, tuple)) or len(shapes) < 3:
        return False
    _REV = {"cylinder", "cone", "frustum", "torus", "gear", "shaft",
            "disc", "ring", "sphere"}
    revs = []
    for s in shapes:
        if not isinstance(s, dict):
            continue
        k = str(s.get("type") or "").lower()
        if k in ("plane", "floor", "circle", "plane_cut"):
            return False            # 有地面 → 是场景
        if k in _REV:
            loc = s.get("location") or [0, 0, 0]
            try:
                revs.append((float(loc[0]), float(loc[1]),
                             float(s.get("radius") or
                                   s.get("size") or 0.0) / 2.0))
            except (TypeError, ValueError):
                continue
    if len(revs) < 3:
        return False
    _maxr = max((r for _x, _y, r in revs), default=0.0)
    if _maxr <= 0:
        return False
    _xs = [x for x, _y, _r in revs]
    _ys = [y for _x, y, _r in revs]
    # 同轴：所有圆心都落在一条竖直轴附近
    return (max(_xs) - min(_xs) <= _maxr * 2.0
            and max(_ys) - min(_ys) <= _maxr * 2.0)


def _safe_name(text, fallback="model"):
    s = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]", "_", str(text or ""))
    return (s[:40] or fallback)


class Blender:
    """排任务、跑 Blender、收产物。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("blender") or {}
        self.root = Path(self.cfg.get("work_dir") or (DATA_DIR / "blender"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.exe = find_blender()
        self.timeout = int(self.cfg.get("timeout_s", 180))
        self.enabled = bool(self.cfg.get("enabled", True))
        self.jobs = JobTable(keep=self.cfg.get('keep_jobs', 60))
        self.lock = threading.RLock()
        # 当前项目名，由 router 派活时设置，决定归档目录
        self.current_project = ""

    # ---------- 可用性 ----------

    def available(self):
        return bool(self.enabled and self.exe and self.exe.is_file())

    def status(self):
        if not self.enabled:
            return "Blender 已关闭"
        if not self.exe:
            return "找不到 blender.exe"
        return f"Blender 可用（{self.exe}）"

    # ---------- 任务 ----------

    def create(self, spec):
        """提交一个建模型任务。spec 由模型给出，全部经过校验。

        spec 结构：
        {
          "shapes": [{"type":"cube","size":2,"location":[0,0,1],"rotation":[0,0,0],"color":[0.8,0.2,0.2]}],
          "camera": {"distance": 8, "angle": 45, "height": 4},
          "render": {"width": 800, "height": 600, "engine": "EEVEE", "samples": 32},
          "title": "红色立方体"
        }
        """
        if not self.available():
            return None, self.status()

        shapes = self._validate_shapes(spec.get("shapes"))
        if not shapes:
            return None, "没给出有效的形状"

        # **最后一道防线：把重叠的物体推开。**
        # 主控不擅长在脑子里做几何计算，实测"客厅场景"34 个家具
        # 有 73 对重叠，渲出来是一坨。提示词约束收效有限，
        # 所以在这里做几何纠偏——它只要给个大概位置就行。
        from .blender_layout import (separate, fix_face, add_joint_spheres,
                                     fuse_keep_indices, should_fuse,
                                     ground_cover, snap_to_ground, guess_tilt,
                                     align_mirrored, fit_roofs, attach_flags,
                                     attach_wall_pieces)

        try:
            # **机械零件不参与任何"场景摆位"。**
            # separate / attach_flags / attach_wall_pieces 都是为
            # "一堆东西摆在一片地上"设计的。轴类零件恰好相反：所有
            # 圆柱**同轴串联**，孔是**故意穿过去**的。实测介轮轴：
            # 中心孔（φ6×60 的细长圆柱）被 attach_flags 当成旗杆、
            # 径向孔被当成旗子挪走，零件直接不成形。
            # 判据：>=3 个圆柱/锥体类的回转件，且都沿同一个轴
            # （x、y 两轴的圆心相差在最大半径以内）。
            if _is_machine_part(shapes):
                print("MACHINE_PART 跳过场景摆位")
                spec["_is_part"] = True
            else:
                # 先修五官比例，再处理重叠。顺序不能反：fix_face 会把
                # 五官推到脸面外侧，可能制造新的重叠，交给 separate 收尾。
                n_face = fix_face(shapes)
                if n_face:
                    print(f"FACE_FIXED {n_face} 个五官")
                # 四肢拐点补关节球。主控把弯腿做成"两截平移错开"，
                # 竖直方向接着但横向差十几厘米，渲出来是断的。
                n_joint = add_joint_spheres(shapes)
                if n_joint:
                    print(f"JOINTS_ADDED {n_joint} 个")
                # **先解决重叠，再做所有"吸附到位"。**
                # 原来 separate 排在 attach_wall_pieces 之后，刚吸到墙面上
                # 的窗框/阳台板立刻又被当成"重叠"推开 0.3 米（实测两层楼
                # 推开 12 个，窗户全从墙上飞出去）。推挤是"大致摆开"，
                # 吸附是"精确定位"，后者必须后跑。
                moved = separate(shapes)
                if moved:
                    print(f"LAYOUT_SEPARATED {moved} 个物体")

                # **屋顶要盖住屋身**：主控填屋顶尺寸时常常不参考屋身
                # （实测两层小楼的 gable_roof 只有 2×2 米、高 7 米，
                # 戳在 8×6 的房子上像根烟囱）。
                n_roof = fit_roofs(shapes)
                if n_roof:
                    print(f"ROOF_FITTED {n_roof} 个屋顶")
                # **旗帜要挂在杆顶**：主控常把旗子卡在杆子中段
                # （实测两座塔楼的旗子都在 13.6 米，杆顶在 14.75 米）。
                n_flag = attach_flags(shapes)
                if n_flag:
                    print(f"FLAGS_ATTACHED {n_flag} 面旗")
                # **贴墙的小件不能悬空**：主控算错了"哪面墙"，窗框/画框
                # 会飘在房子外面的空中（实测两层楼的窗框在 z=8 顶上方）。
                n_piece = attach_wall_pieces(shapes)
                if n_piece:
                    print(f"WALL_PIECES_ATTACHED {n_piece} 个")
                # **对称件齐平**：双坡屋顶两片应该等高，主控常把第二片
                # 摞到第一片上面（实测 z 差 2.2 米，渲出来是歪屋顶）。
                # 放在 separate 之后：先保证不重叠，再修对称。
                n_align = align_mirrored(shapes)
                if n_align:
                    print(f"MIRROR_ALIGNED {n_align} 个对称件")
                # 贴地/贴支撑：主控常把腿的高和鞋的落点分开算，中间空一截。
                # 只在缝隙 8cm 以内才动，大缝说明结构本身就错，硬拉会毁比例。
                n_snap = snap_to_ground(shapes)
                if n_snap:
                    print(f"SNAPPED_GROUND {n_snap} 个物体")
                # 地面盖不住场景：实测花园给了 size:0.84 的地面、场景却有 6 米宽，
                # 整个场景浮在空中。地面只放大，不挪位置。
                if ground_cover(shapes):
                    print("GROUND_COVERED 地面已放大到盖住场景")
        except Exception as exc:  # noqa: BLE001
            # 这个 except 会把**整条布局管线的后续步骤全部静默跳过**。
            # 实测 `sorted(ext)` 解包写错（3 个值接 2 个）抛 ValueError，
            # 后面 fit_roofs / attach_flags / snap_to_ground 一个都没跑，
            # 而日志里只有一行，很容易被当成"没触发"。
            # 带上 traceback 最后一行，能直接看出是哪个函数崩的。
            import traceback as _tb

            _last = (_tb.format_exc().strip().splitlines() or [""])[-1]
            print("LAYOUT_SEPARATE_FAILED", type(exc).__name__, exc, "|", _last)

        job_id = uuid.uuid4().hex[:8]
        outdir = self.root / job_id
        outdir.mkdir(parents=True, exist_ok=True)

        render = self._validate_render(spec.get("render"))
        camera = self._validate_camera(spec.get("camera"))
        title = _safe_name(spec.get("title"), "model")

        # **俯角：主控不写就自己按内容定。**
        # 提示词里给主控加过 camera.tilt 的说明（哪种东西该俯多少度），
        # 实测四次请求**全部返回 `camera={}`** —— 主控从来不用可选字段，
        # 和当年 fuse 字段一样（198 个历史作业 0 次）。所以不能指望它填，
        # 改从"它自己写的 title + 形状构成"里判类型，给出合理俯角。
        # 用户要的是"视角能看着舒服、从斜上方往下看得全"。
        if camera.get("tilt") is None:
            camera["tilt"] = guess_tilt(
                spec.get("title") or "", spec.get("user_text") or "", shapes)

        booleans = self._validate_booleans(spec.get("booleans"), len(shapes))
        # 熔接模式：把散件并成一个连续网格（手办/粘土质感必需）
        #
        # 默认值由**形状自己决定**，不靠主控写 fuse 字段——提示词里
        # 加过这个字段，实测主控压根不会用（198 个历史作业里 0 次）。
        # 判据见 blender_layout.should_fuse：单体 + 有机，机械件不熔。
        fuse = str(spec.get("fuse") or "").strip().lower()
        if fuse not in ("voxel", "metaball", "sdf", "off", "none", ""):
            fuse = ""
        if not fuse:
            fuse = "voxel" if should_fuse(shapes) else ""
        elif fuse in ("off", "none"):
            fuse = ""
        fuse_keep = fuse_keep_indices(shapes) if fuse else []
        fuse_mods = self._validate_fuse_mods(spec.get("fuse_mods")) if fuse else []
        if fuse and not fuse_mods:
            # 默认"手工起伏"。实测三档（boot/exp_fused_clay.py）：
            #   3~4mm → 几乎看不出来，白做
            #   **2cm  → 有揉捏痕迹，像手捏黏土** ← 取这档
            #   再大就会起伏过头、变得坑坑洼洼
            # 置换的特征尺寸也重要：0.05m 是"手掌按压"的尺度，
            # 0.01m 会变成细密噪点，像磨砂表面而不是手工捏的。
            fuse_mods = [{"type": "subdivision", "levels": 2},
                         {"type": "displace", "factor": 0.02, "size": 0.05}]
        script = self._build_script(shapes, render, camera, outdir, booleans,
                                    fuse, fuse_keep, fuse_mods,
                                    int(_clamp(spec.get("sdf_fillet"), 0, 30, 0)),
                                    is_part=bool(spec.get("_is_part")))
        script_path = outdir / "build.py"
        script_path.write_text(script, encoding="utf-8")

        with self.lock:
            self.jobs[job_id] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "outdir": str(outdir),
                "title": title,
                "shapes": [s["type"] for s in shapes],
            }

        threading.Thread(
            target=self._run,
            args=(job_id, script_path, outdir),
            daemon=True,
        ).start()
        return job_id, f"开始建了（{len(shapes)} 个物体）"

    def _run(self, job_id, script_path, outdir):
        t0 = time.time()
        code, out, err = self._call(script_path, outdir)
        elapsed = round(time.time() - t0, 1)

        png = outdir / "render.png"
        blend = outdir / "model.blend"
        stl = outdir / "model.stl"
        mf3 = outdir / "model.3mf"

        # 从 Blender 导出的网格 JSON 拼 3MF。
        # 失败不影响主流程——图和 STL 已经在手上了。
        mjson = outdir / "meshes.json"
        if mjson.exists():
            try:
                from .threemf import export_3mf

                with open(mjson, encoding="utf-8") as fp:
                    meshes = json.load(fp)
                ok_3mf, note_3mf = export_3mf(meshes, mf3)
                if not ok_3mf:
                    print("THREEMF_FAILED", note_3mf)
            except Exception as exc:  # noqa: BLE001
                print("THREEMF_FAILED", exc)

        result = {
            "elapsed": elapsed,
            "render": png if png.exists() else None,
            "blend": blend if blend.exists() else None,
            "stl": stl if stl.exists() else None,
            "3mf": mf3 if mf3.exists() else None,
            "log": (out or err or "")[-1500:],
        }
        # 成败要在归档**之前**判：归档会把文件挪走，
        # 之后再 png.exists() 就是 False，明明成功也会被记成失败。
        ok = code == 0 and png.exists()

        # 模型文件挪到归档目录，data/blender 是临时区会被清理
        try:
            from .. import archive

            archive.archive_fields(
                result, ("render", "blend", "stl", "3mf"), tool="blender",
                project=getattr(self, "current_project", "") or "",
            )
            result = {k: (str(v) if v else None) for k, v in result.items()}
        except Exception:  # noqa: BLE001
            pass
        with self.lock:
            self.jobs[job_id].update(
                {
                    "status": "done" if ok else "failed",
                    "ok": ok,
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )
        return ok

    def _call(self, script_path, outdir):
        cmd = [
            str(self.exe),
            "--background",
            "--factory-startup",       # 不加载用户配置和插件，环境干净可控
            "--python", str(script_path),
            "--", str(outdir),
        ]
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                creationflags=_NO_WINDOW,
                encoding="utf-8",
                errors="replace",
                cwd=str(outdir),
            )
            return p.returncode, p.stdout or "", p.stderr or ""
        except subprocess.TimeoutExpired:
            return -1, "", f"超时（>{self.timeout}s），已终止"
        except (OSError, subprocess.SubprocessError) as exc:
            return -1, "", str(exc)[:300]

    # ---------- 参数校验 ----------

    def _validate_shapes(self, raw):
        if not isinstance(raw, list):
            return []
        out = []
        # **先摸一遍原始尺寸，决定这批形状是"米级场景"还是"毫米级零件"。**
        # 一道 40 的上限是给米级场景定的（一栋楼 40 米够高），但工程图
        # 用毫米：一根 133mm 的轴，主段 80 被截成 40，渲出来只有实际
        # 长度的一半（实测 span_z=70 而不是 133）。
        # 判据：任何一维超过 40 → 按毫米件处理，上限抬到 2000。
        _raw_big = 0.0
        for _it in raw[:120]:
            if not isinstance(_it, dict):
                continue
            for _k in ("radius", "width", "height", "depth", "size"):
                _v = _it.get(_k)
                if isinstance(_v, (int, float)):
                    _raw_big = max(_raw_big, float(_v))
                elif isinstance(_v, (list, tuple)):
                    for _vv in _v[:3]:
                        if isinstance(_vv, (int, float)):
                            _raw_big = max(_raw_big, float(_vv))
        _mm = _raw_big > 40.0
        _LIM_HI = 2000.0 if _mm else 40.0
        _LIM_R = 1000.0 if _mm else 20.0
        # 位置范围同理：零件的中心可能落在 100 多毫米处，
        # ±50 会把整根轴压扁到原点附近。
        _LOC_LIM = 5000.0 if _mm else 50.0

        # 上限 120 个物体。原来是 20，而"客厅场景"实测主控给 49 个
        # （沙发、茶几、柜子、灯、画框…），超过 20 的全被静默丢掉，
        # 用户看到的是一个空荡荡的客厅，还以为是模型理解错了。
        for _idx, item in enumerate(raw[:120]):
            if not isinstance(item, dict):
                continue
            # 先过别名表：主控会写 flower / rail / 桌子 这类名字，
            # 直接丢弃等于悄悄少一个物体，用户根本不知道。
            kind = normalize_kind(item.get("type", ""))
            if kind not in SHAPES:
                print("UNKNOWN_SHAPE_SKIP", item.get("type"))
                continue
            loc = item.get("location") or [0, 0, 0]
            rot = item.get("rotation") or [0, 0, 0]
            color = item.get("color")
            if not isinstance(loc, (list, tuple)) or len(loc) < 3:
                loc = [0, 0, 0]
            if not isinstance(rot, (list, tuple)) or len(rot) < 3:
                rot = [0, 0, 0]
            # 三个分量相等 = 主控填的灰，等于没给颜色。
            # 实测它给树也填 [0.7,0.7,0.7]，渲出来就是白模。
            flat = (isinstance(color, (list, tuple)) and len(color) >= 3
                    and abs(float(color[0]) - float(color[1])) < 0.01
                    and abs(float(color[1]) - float(color[2])) < 0.01
                    and abs(float(color[0]) - 0.7) < 0.02)
            if (not isinstance(color, (list, tuple)) or len(color) < 3
                    or flat):
                color = describe_color(
                    item.get("name") or item.get("title"), kind, _idx)

            # 主控有两种写法：size: 1.2（标量，三个方向同值），
            # 或者 size: [1.0, 0.6, 1.2]（宽高深）。后者不识别的话
            # float() 会抛异常 → 全部退化成默认 2 米，一整个
            # "机甲"的躯干/头/四肢全变成 2 米大方块摞在一起。
            # 实测 27 件机甲零件渲染出来只有一根柱子。
            #
            # 还有第三种：size: 1 + scale: [7, 6, 12]。
            # 实测"城市街区"里每栋楼都是这么写的，scale 被忽略 →
            # 楼全按 1 米小方块建，再配上 6~9 米的落点，**整片楼飘在空中**。
            raw_size = item.get("size")
            raw_scale = item.get("scale")
            had_size = raw_size is not None or raw_scale is not None
            if isinstance(raw_size, (list, tuple)) and len(raw_size) >= 3:
                size_val = _clamp(max(raw_size[:3]), 0.1, _LIM_HI, 2.0)
                s_width = _clamp(raw_size[0], 0.005, _LIM_HI, size_val)
                s_height = _clamp(raw_size[1], 0.005, _LIM_HI, size_val)
                s_depth = _clamp(raw_size[2], 0.005, _LIM_HI, size_val)
            elif isinstance(raw_scale, (list, tuple)) and len(raw_scale) >= 3:
                size_val = _clamp(raw_size, 0.1, _LIM_HI, 2.0)
                s_width = _clamp(size_val * float(raw_scale[0]), 0.005, _LIM_HI, size_val)
                s_height = _clamp(size_val * float(raw_scale[1]), 0.005, _LIM_HI, size_val)
                s_depth = _clamp(size_val * float(raw_scale[2]), 0.005, _LIM_HI, size_val)
            else:
                size_val = _clamp(raw_size, 0.1, _LIM_HI, 2.0)
                s_width = s_height = s_depth = None

            s = {
                "type": kind,
                "size": size_val,
                "location": [_clamp(loc[i], -_LOC_LIM, _LOC_LIM, 0)
                             for i in range(3)],
                "rotation": [_clamp(rot[i], -360, 360, 0) for i in range(3)],
                "color": [_clamp(color[i], 0.0, 1.0, 0.7) for i in range(3)],
            }
            # 只给了标量 size、没给 width/height/radius 的物体，尺寸是
            # **用户明确要的**，后面的"中位数兜底"不能覆盖它。
            # 标记用下划线前缀，兜底完就删掉，不进 Blender。
            if had_size and s_width is None and not any(
                    item.get(k) is not None
                    for k in ("radius", "width", "height", "depth")):
                s["_explicit_size"] = True
            # 名字要留着：build 时 obj.name 用它，几何纠偏（blender_layout）
            # 也靠"眼/鼻/嘴/眉"这些词判断哪些是五官。原来直接丢掉，
            # 结果所有物体都叫 "00_sphere"，五官缩尺无从下手。
            if item.get("name"):
                s["name"] = str(item["name"])[:40]
            # 数组形式解出来的尺寸当成显式 width/height/depth，
            # 下面的循环里若主控另外给了同名字段会覆盖它。
            if s_width is not None:
                s["width"], s["height"], s["depth"] = s_width, s_height, s_depth

            # 独立尺寸（不给就用 size 统管）
            # **上限要按这个模型的尺度放开。**
            # 40 是给"米级场景"定的（一栋楼 40 米够高了）。但工程图
            # 是**毫米单位**：一根 133mm 的轴，主段 80，直接被截成 40，
            # 渲出来只有实际长度的一半（实测 span_z=70 而不是 133）。
            # 判据用这批形状里最大的一个尺寸：超过 40 就说明这不是
            # 米级场景，把上限抬到 2000（够一根 2 米长的轴）。
            _big = 0.0
            for _sx in out:
                for _kx in ("radius", "width", "height", "depth", "size"):
                    _vx = _sx.get(_kx)
                    if isinstance(_vx, (int, float)):
                        _big = max(_big, float(_vx))
            _hi = 2000.0 if _big > 40.0 else 40.0
            _hi_r = 1000.0 if _big > 40.0 else 20.0
            for key, lim, dflt in (
                # 下限原来是 5cm，本意是挡 0 和负数，实际把**所有精细
                # 零件抬成同一档**：卡通小孩的眼白 4.2cm、瞳孔 2.4cm、
                # 嘴和镜框 1.2cm 全被拉成 5cm，三者一样大 →
                # fix_face 分不出谁大谁小，眼白被当成高光缩半，
                # 渲出来两个黑点。降到 5mm 仍然挡得住 0/负数。
                ("radius", (0.005, _LIM_R), None),
                ("depth", (0.005, _LIM_HI), None),
                ("width", (0.005, _LIM_HI), None),
                ("height", (0.005, _LIM_HI), None),
                ("inner_radius", (0.001, _LIM_R), None),
            ):
                v = item.get(key)
                if v is not None:
                    d = dflt if dflt is not None else s["size"]
                    s[key] = _clamp(v, lim[0], lim[1], d)

            # **竖直构件的 height/depth 对调。**
            #
            # 项目约定是 X=width、Y=height(进深)、Z=depth(竖直)，跟直觉
            # 相反。墙/栅栏/门/窗/板这些**立起来的东西**，主控几乎一定
            # 按直觉写"height = 墙高"。实测"建一个有围墙和门的小院子"：
            # 主控给 height=2.2、depth=0.25，而 _brick_wall 读 depth 当
            # 墙高 → 墙只有 25 厘米高、2.2 米厚，渲出来是**地上平铺的
            # 一片板**，完全不像围墙（图 render_138）。
            #
            # 判据：竖直构件里 height 明显大于 depth（2 倍以上）说明
            # 主控按直觉写了，换过来。反过来（depth 更大）就是按约定
            # 写的，不动——那才是我们想要的。
            _VERTICAL = {"brick_wall", "wall", "fence", "railing", "panel",
                         "door", "window", "frame", "ladder", "gate"}
            if kind in _VERTICAL and s.get("height") and s.get("depth"):
                if s["height"] >= s["depth"] * 2.0:
                    s["height"], s["depth"] = s["depth"], s["height"]

            # 文字内容
            if kind == "text":
                s["text"] = str(item.get("text") or item.get("content") or "Text")[:40]
                s["extrude"] = _clamp(item.get("extrude"), 0, 5, 0.1)

            # 修改器列表
            mods = []
            for m in (item.get("modifiers") or [])[:6]:
                if not isinstance(m, dict):
                    continue
                name = str(m.get("type") or m.get("name") or "").lower()
                if name not in MODIFIERS:
                    continue
                entry = {"type": name}
                for k in ("levels", "width", "thickness", "count",
                          "factor", "offset", "segments", "angle", "size"):
                    if m.get(k) is not None:
                        entry[k] = _clamp(m.get(k), -1000, 1000, 0)
                mods.append(entry)
            if mods:
                s["modifiers"] = mods

            out.append(s)

        # **没给任何尺寸的物体**不能按 2 米兜底。
        # 实测卡通小人：torus 当嘴巴，主控没写 radius 也没写 size，
        # 于是 size 兜成 2.0 → _RADIAL 按 size/2 当半径 → 一个
        # **直径 2 米**的甜甜圈套在 0.7 米的脑袋下面，整个画面被吃掉。
        # 同一次请求里其它零件都是 0.1~0.7 米，说明这个请求的尺度
        # 就是小的，按"同批次的中位尺寸"兜底才对。
        #
        # **但"给了 size"必须算数。** 原来只查 radius/width/height/depth，
        # 而 `{"type":"plane","size":4}` 走的是标量 size 分支，校验层
        # **不写 width/height**，于是被当成"完全没给尺寸"，size 被
        # 整批中位数覆盖成 1.0 —— 4 米的院子缩成 1 米，实测只有一块板
        # 的作业渲出来整张图是地板特写。主控这么写（只给 size）是常态。
        sized = []
        unsized = []
        for s in out:
            if s.get("radius") is not None:
                # radius 是半宽，size 是全长，换算成同一把尺子
                sized.append(float(s["radius"]) * 2.0)
            else:
                dims = [s[k] for k in ("width", "height", "depth")
                        if s.get(k) is not None]
                if dims:
                    sized.append(max(dims))
                elif s.get("_explicit_size"):
                    sized.append(float(s["size"]))
                else:
                    unsized.append(s)
        if unsized:
            ref = sorted(sized)[len(sized) // 2] if sized else 1.0
            ref = max(0.05, min(ref, 4.0))
            for s in unsized:
                s["size"] = round(ref, 4)
        for s in out:
            s.pop("_explicit_size", None)
        return out

    def _validate_render(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        engine = str(raw.get("engine", "EEVEE")).upper()
        if engine not in ENGINES:
            engine = "EEVEE"
        return {
            "width": int(_clamp(raw.get("width"), 160, 1920, 800)),
            "height": int(_clamp(raw.get("height"), 160, 1920, 600)),
            "engine": engine,
            "samples": int(_clamp(raw.get("samples"), 4, 128, 32)),
        }

    def _validate_camera(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        out = {
            "distance": _clamp(raw.get("distance"), 2.0, 60.0, 8.0),
            "angle": _clamp(raw.get("angle"), 0.0, 360.0, 45.0),
            "height": _clamp(raw.get("height"), 0.0, 40.0, 4.0),
        }
        # **俯角可以由主控自己定。**
        # 用户要的是"大模型能按生成内容决定视角"：拍院子想俯瞰布局，
        # 拍塔想平视看高度，拍摆件想略高一点。原来 camera 里只认
        # distance/angle/height，而这三个在取景阶段会被自适应逻辑
        # 全部覆盖掉——主控写什么都是白写。
        # tilt 单独留出来：它只改**俯角**，距离仍由视场角兜底，
        # 这样主控即使填了离谱的 tilt，也不会把主体切出画面。
        if raw.get("tilt") is not None:
            out["tilt"] = _clamp(raw.get("tilt"), 5.0, 80.0, 45.0)
        return out

    # ---------- 脚本拼装 ----------

    def _validate_fuse_mods(self, raw):
        """熔接后叠加的修改器。只允许细分和置换，参数夹在安全范围。

        这两个是"手工打磨"的等价物：细分提供面密度，置换提供起伏。
        限定类型是为了防止主控写出会把网格炸掉的修改器（比如
        大倍数的 DECIMATE 或带负数的 SOLIDIFY）。
        """
        if not isinstance(raw, list):
            return []
        out = []
        for m in raw[:4]:
            if not isinstance(m, dict):
                continue
            kind = str(m.get("type") or "").lower()
            if kind in ("subdivision", "subsurf"):
                out.append({"type": "subdivision",
                            "levels": int(_clamp(m.get("levels"), 1, 3, 1))})
            elif kind == "displace":
                out.append({"type": "displace",
                            "factor": _clamp(m.get("factor"), 0.0, 0.02, 0.003),
                            "size": _clamp(m.get("size"), 0.005, 0.2, 0.02)})
        return out

    def _validate_booleans(self, raw, shape_count):
        """校验布尔运算列表。索引必须在范围内。"""
        if not isinstance(raw, list):
            return []
        out = []
        for b in raw[:8]:
            if not isinstance(b, dict):
                continue
            op = str(b.get("op") or b.get("operation") or "difference").lower()
            if op not in ("union", "difference", "intersect", "合并", "相减", "交集"):
                op = "difference"
            op = {"合并": "union", "相减": "difference", "交集": "intersect"}.get(op, op)
            try:
                a = int(b.get("from", b.get("a", 0)))
                c = int(b.get("to", b.get("b", 1)))
            except (TypeError, ValueError):
                continue
            if 0 <= a < shape_count and 0 <= c < shape_count and a != c:
                out.append({"op": op, "from": a, "to": c})
        return out

    def _build_script(self, shapes, render, camera, outdir, booleans=None,
                      fuse="", fuse_keep=None, fuse_mods=None,
                      sdf_fillet=0, is_part=False):
        """拼装一段固定的 Python。形状/颜色只是数据，不是可执行代码。"""
        data = json.dumps(
            {"shapes": shapes, "render": render, "camera": camera,
             "booleans": booleans or [], "fuse": fuse,
             "fuse_keep": fuse_keep or [], "fuse_mods": fuse_mods or [],
             "sdf_fillet": sdf_fillet, "is_part": bool(is_part)},
            ensure_ascii=False,
        )
        # 形状库整段塞进脚本。它跑在 Blender 的解释器里，不能 import
        # 项目里的模块（那边没有项目的 sys.path），所以只能源码内联。
        # 形状库本身零依赖、只用 bpy/math，安全。
        return (
            _SCRIPT_TEMPLATE.replace("__SPEC__", data)
            .replace("__OUTDIR__", str(outdir).replace("\\", "\\\\"))
            .replace("__SHAPES_SRC__", _shapes_source())
            .replace("__SHAPE_TABLE__", _shape_table_expr())
            .replace("__RADIAL__", repr(sorted(_RADIAL)))
            .replace("__UPRIGHT__", repr(sorted(_UPRIGHT)))
            .replace("__FLAT_SHADED__", repr(sorted(_FLAT_SHADED)))
            .replace("__BEVELED__", repr(sorted(_BEVELED)))
            .replace("__FLAT_SHAPES__", repr(sorted(_FLAT_SHAPES)))
        )


_TEMPLATE_MARK = "__SPEC__"

def _shapes_source():
    """读形状库的源码，准备内联进 Blender 脚本。

    去掉模块开头那段给人看的文档字符串（对 Blender 没用），
    其余原样保留——里面只有函数和常量定义，没有副作用。
    """
    import inspect

    from . import blender_shapes as _bs

    text = inspect.getsource(_bs).lstrip()

    # 砍掉最前面的编码声明行
    if text.startswith("# -*-"):
        idx = text.find("\n")
        if idx >= 0:
            text = text[idx + 1:]

    # 再砍掉模块 docstring
    head = text.lstrip()
    if head.startswith('"""'):
        close = head.find('"""', 3)
        if close >= 0:
            head = head[close + 3:]
    return head.lstrip("\n")


def _shape_table_expr():
    """生成 {名字: 函数} 的字典表达式，给模板脚本用。"""
    from .blender_shapes import SHAPES

    rows = ", ".join('"%s": %s' % (k, fn.__name__)
                     for k, fn in SHAPES.items() if fn)
    return "{" + rows + "}"


# 按名字/类型猜颜色。RGB 都是 0~1，偏向低多边形卡通风格。
_PALETTE = {
    "trunk": (0.42, 0.26, 0.12),
    "wood": (0.42, 0.26, 0.12),
    "树干": (0.42, 0.26, 0.12),
    "leaf": (0.20, 0.55, 0.24),
    "leaves": (0.20, 0.55, 0.24),
    "foliage": (0.20, 0.55, 0.24),
    "树冠": (0.20, 0.55, 0.24),
    "tree": (0.20, 0.55, 0.24),
    "树": (0.20, 0.55, 0.24),
    "grass": (0.30, 0.60, 0.25),
    "草": (0.30, 0.60, 0.25),
    "water": (0.20, 0.45, 0.75),
    "水": (0.20, 0.45, 0.75),
    "sky": (0.45, 0.65, 0.90),
    "天": (0.45, 0.65, 0.90),
    "sun": (0.95, 0.80, 0.20),
    "太阳": (0.95, 0.80, 0.20),
    "roof": (0.70, 0.25, 0.20),
    "屋顶": (0.70, 0.25, 0.20),
    "wall": (0.85, 0.82, 0.75),
    "墙": (0.85, 0.82, 0.75),
    "door": (0.35, 0.22, 0.12),
    "门": (0.35, 0.22, 0.12),
    "window": (0.55, 0.75, 0.90),
    "窗": (0.55, 0.75, 0.90),
    "metal": (0.62, 0.65, 0.70),
    "金属": (0.62, 0.65, 0.70),
    "red": (0.85, 0.25, 0.22),
    "红": (0.85, 0.25, 0.22),
    "blue": (0.25, 0.45, 0.85),
    "蓝": (0.25, 0.45, 0.85),
    "green": (0.25, 0.65, 0.30),
    "绿": (0.25, 0.65, 0.30),
    "yellow": (0.95, 0.82, 0.25),
    "黄": (0.95, 0.82, 0.25),
}

# 同一批物体没配色时，按顺序轮这几个，视觉上能区分开
_CYCLE = [
    (0.78, 0.42, 0.30), (0.32, 0.55, 0.78), (0.55, 0.70, 0.35),
    (0.85, 0.65, 0.30), (0.60, 0.40, 0.70), (0.35, 0.68, 0.62),
]


def describe_color(name, kind, idx):
    """猜一个颜色。先看名字里的关键词，再看几何类型，最后轮色板。"""
    n = str(name or "").lower()
    for key, rgb in _PALETTE.items():
        if key in n:
            return list(rgb)
    if kind == "cone":
        # 圆锥多半是树冠/屋顶，给个偏绿的
        return [0.22, 0.55, 0.26]
    return list(_CYCLE[idx % len(_CYCLE)])


_SCRIPT_TEMPLATE = r'''# -*- coding: utf-8 -*-
# 由 Blender 适配器自动生成。只做建模和渲染，不加载外部文件。
import bpy
import json
import math
import os
import sys

SPEC = json.loads(r"""__SPEC__""")
OUTDIR = r"""__OUTDIR__"""

# ---- 形状库（构建时内联，见 _shapes_source）----
__SHAPES_SRC__

# 形状名 -> 函数
SHAPE_TABLE = __SHAPE_TABLE__

# 径向形状（size 是外径）和默认竖立的形状。
# 这两个集合必须**内联进脚本**：add_shape 跑在 Blender 里，看不到
# 本模块的全局变量。漏了会 NameError，而且日志里只显示 "Blender quit"。
_RADIAL = __RADIAL__
_UPRIGHT = __UPRIGHT__
_FLAT_SHADED = __FLAT_SHADED__
_BEVELED = __BEVELED__
_FLAT_SHAPES = __FLAT_SHAPES__


def clean_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def enable_3mf():
    """启用 3MF 导入导出插件。

    为什么必须在这里手动启用：
    - 适配器用 --factory-startup 启动，所有第三方插件都不加载；
    - 脚本自己还会 read_factory_settings(use_empty=True) 再清一次。
    用户机器上已经装好 Blender3mfFormat（addons/io_mesh_3mf），
    只是从来没被启用过，所以以前只能出 STL。
    """
    try:
        import addon_utils
        addon_utils.enable("io_mesh_3mf", default_set=False, persistent=False)
        return hasattr(bpy.ops.export_mesh, "threemf")
    except Exception as exc:
        print("ENABLE_3MF_FAILED", exc)
        return False


def make_material(name, rgb):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = None
    for node in mat.node_tree.nodes:
        if node.type == "BSDF_PRINCIPLED":
            bsdf = node
            break
    if bsdf is None:
        bsdf = mat.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
        out = mat.node_tree.nodes.get("Material Output")
        if out:
            mat.node_tree.links.new(bsdf.outputs[0], out.inputs[0])
    col = bsdf.inputs.get("Base Color")
    if col:
        col.default_value = (rgb[0], rgb[1], rgb[2], 1.0)
    rough = bsdf.inputs.get("Roughness")
    if rough:
        # 0.35 → 0.45：更柔的高光，接近用户参考图那种哑光塑料质感。
        # 太光滑会显脏（每个棱面都反光），太粗糙又像橡皮泥。
        rough.default_value = 0.45
    # 少量次表面感：让皮肤/塑料看起来不那么"死"。
    # 没有它，纯色球体在棚拍光下像个硬塑料球。
    sss = bsdf.inputs.get("Subsurface Weight")
    if sss is not None:
        sss.default_value = 0.05
    # 视口颜色也设上，workbench 引擎才不灰
    mat.diffuse_color = (rgb[0], rgb[1], rgb[2], 1.0)
    return mat


def apply_modifier(obj, m):
    """给物体加一个修改器并立刻应用。

    Blender 的修改器是"非破坏性"的，不应用就只是挂在物体上，
    导出 STL/OBJ 时不一定生效。这里统一应用掉，保证产物是对的。
    """
    kind = m["type"]
    names = {
        "subdivision": "SUBSURF",
        "bevel": "BEVEL",
        "solidify": "SOLIDIFY",
        "mirror": "MIRROR",
        "array": "ARRAY",
        "displace": "DISPLACE",
        "screw": "SCREW",
        "wireframe": "WIREFRAME",
        "triangulate": "TRIANGULATE",
    }
    btype = names.get(kind)
    if not btype:
        return

    bpy.context.view_layer.objects.active = obj
    mod = obj.modifiers.new(kind, btype)

    if kind == "subdivision":
        mod.levels = int(m.get("levels", 2))
        mod.render_levels = mod.levels
    elif kind == "bevel":
        mod.width = m.get("width", 0.1)
        mod.segments = int(m.get("segments", 2))
    elif kind == "solidify":
        mod.thickness = m.get("thickness", 0.1)
    elif kind == "array":
        mod.count = int(m.get("count", 2))
        off = m.get("offset", 1.0)
        mod.use_relative_offset = True
        mod.relative_offset_displace = (off, 0, 0)
    elif kind == "displace":
        mod.strength = m.get("factor", 0.2)
        _ty = m.get("texture") or "CLOUDS"
        tex = bpy.data.textures.new("disp", type=_ty)
        # 纹理尺寸不设的话按物体大小自动，小球上几乎看不出起伏。
        # size 是噪声的特征尺寸（米），0.02 相当于 2cm 的小凸起，
        # 才是"手工揉出来"的质感；给 0.3 就是大块的山包。
        try:
            tex.noise_scale = float(m.get("size") or 0.05)
        except (TypeError, ValueError):
            pass
        mod.texture = tex
    elif kind == "screw":
        mod.angle = math.radians(m.get("angle", 360))
        mod.steps = int(m.get("segments", 32))

    bpy.ops.object.modifier_apply(modifier=mod.name)


def apply_boolean(objs, b):
    """布尔运算：把 to 从 from 里减掉/并上/取交集。

    b = {"op":"difference", "from":0, "to":1}
    索引对应 shapes 里的位置。没用 index 而是 remove 掉目标物体，
    这样最终的模型是"合成后"的一个实体。
    """
    op = str(b.get("op") or "difference").lower()
    a_idx = int(b.get("from", 0))
    b_idx = int(b.get("to", 1))
    if a_idx >= len(objs) or b_idx >= len(objs):
        return
    a = objs[a_idx]
    c = objs[b_idx]
    if a is c:
        return
    bpy.context.view_layer.objects.active = a
    mod = a.modifiers.new("bool", "BOOLEAN")
    mod.operation = {"union": "UNION", "difference": "DIFFERENCE",
                     "intersect": "INTERSECT"}.get(op, "DIFFERENCE")
    mod.object = c
    mod.solver = "EXACT"
    bpy.ops.object.modifier_apply(modifier=mod.name)
    bpy.data.objects.remove(c, do_unlink=True)


def _helpers():
    """给形状库用的公用小工具。

    形状插件不能自己 import bpy（它们跑在 Blender 的解释器里，
    但要保持"纯函数"好测试），所以这里把需要的操作做成一张表传进去。
    """
    def _material(name, idx, rgb):
        return make_material("mat_%02d" % idx, rgb)

    def _join(objs, name):
        """把多个物体合并成一个，方便整体赋材质和算包围盒。"""
        objs = [o for o in objs if o is not None]
        if not objs:
            return None
        if len(objs) == 1:
            objs[0].name = name
            return objs[0]
        bpy.ops.object.select_all(action="DESELECT")
        for o in objs:
            o.select_set(True)
        bpy.context.view_layer.objects.active = objs[0]
        bpy.ops.object.join()
        merged = bpy.context.active_object
        merged.name = name
        return merged

    def _boolean_op(target, cutter, operation="DIFFERENCE"):
        if target is None or cutter is None:
            return target
        bpy.context.view_layer.objects.active = target
        mod = target.modifiers.new("bool", "BOOLEAN")
        mod.operation = operation
        mod.object = cutter
        mod.solver = "EXACT"
        try:
            bpy.ops.object.modifier_apply(modifier=mod.name)
        except Exception as exc:
            print("BOOLEAN_FAILED", exc)
        bpy.data.objects.remove(cutter, do_unlink=True)
        return target

    def _boolean_hollow(item, inner_radius, depth=None):
        """空心圆柱：外圆柱 - 内圆柱。"""
        d = depth if depth is not None else item["depth"]
        bpy.ops.mesh.primitive_cylinder_add(
            radius=item["radius"], depth=d,
            vertices=item.get("vertices", 32), location=item["location"])
        outer = bpy.context.active_object
        bpy.ops.mesh.primitive_cylinder_add(
            radius=min(inner_radius, item["radius"] * 0.98),
            depth=d * 1.5, vertices=item.get("vertices", 32),
            location=item["location"])
        cut = bpy.context.active_object
        return _boolean_op(outer, cut)

    def _curve_to_mesh(obj):
        """曲线转成网格，3MF / STL 只认网格。"""
        if obj is None:
            return None
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        try:
            bpy.ops.object.convert(target="MESH")
        except Exception as exc:
            print("CURVE_CONVERT_FAILED", exc)
            return obj
        return bpy.context.active_object

    return {
        "material": _material,
        "join": _join,
        "boolean_op": _boolean_op,
        "boolean_hollow": _boolean_hollow,
        "curve_to_mesh": _curve_to_mesh,
    }


def add_shape(item, idx):
    """按 item["type"] 建一个物体。

    形状实现全部在表里（形状库模块提供），这里只做三件事：
    1. 把 item 里的尺寸/位置/旋转准备好
    2. 调对应的形状函数
    3. 命名、旋转、挂材质
    """
    kind = item["type"]
    fn = SHAPE_TABLE.get(kind)
    if not fn:
        print("UNKNOWN_SHAPE", kind)
        return None

    loc = tuple(item["location"])
    rot = tuple(math.radians(a) for a in item["rotation"])
    # 主控有没有显式给朝向（单位是**度**）。下面几条默认朝向的兜底
    # 都只在它没给的时候才生效。
    explicit_rot = any(abs(a) > 0.01 for a in item["rotation"])

    # 统一补全尺寸字段。校验层只在用户**显式给了**才写 width/height，
    # 而复合形状（楼梯、栅栏、齿轮…）内部要拼小方块，读 it["width"] 就崩。
    # 在这里一次性兜住，形状函数只管用。
    item = dict(item)
    item["location"] = loc
    size = item.get("size", 1.0)
    # 径向形状（球/圆柱/圆环…）：size 是**外径**，半径 = size/2。
    # 必须在下面 setdefault 之前定下来：原来先跑 setdefault("radius",
    # max(width,height)/2) 把 radius 占住了，`size:1` 的球半径成了 1 米、
    # 直径 2 米；机器人两个"轮子"直径 4.67 米，比 1.6 米高的人还大。
    if kind in _RADIAL:
        item.setdefault("radius", size / 2)
        # 显式给了 radius 时按它折算，否则 size 就是外径
        item.setdefault("width", item["radius"] * 2)
        item.setdefault("height", item["radius"] * 2)
    else:
        # size 对立方体类是**边长**，不是半边长。
        # 原来写 `setdefault("width", radius or size * 2)`，没给 radius 时
        # width 变成 size*2——`size:2` 的方块实际建出 4 米宽，
        # 是整个系统里所有方块都大了一倍。校验层不会写 width，
        # 所以这条分支是常态，不是边角。
        item.setdefault("width", size)
        item.setdefault("height", size)
    # 主控经常只给 width 不给 height/depth，兜底要一级一级退。
    # 直接写 item["height"] 会在它缺失时把 depth 设成 None，
    # 形状函数拿 None 去做算术就崩。
    #
    # **薄片形状不能退成直径**。实测"集装箱营地"：`disc radius:5.2`
    # 没给 depth，按 height/width 退下来，width 已经被设成 10.4
    # （radius×2），于是深度也成了 10.4 —— 建出一个半径 5.2、
    # 高 10.4 的实心圆柱，整个场景包在里面，渲染只看到一个罐子。
    # 圆盘/圆环/平面这类，厚度本身就是"薄"，退成半径的 1/20。
    # **radius 不一定有**：disc 常只给 width（主控按"宽"来理解地面）。
    # 实测让 disc 走这条分支直接 KeyError: 'radius'，整个作业崩掉，
    # 花园/山坡/客厅三个场景全失败。按 width/height 的最大值折半径。
    if kind in _FLAT_SHAPES and item.get("depth") is None:
        _flat_r = item.get("radius")
        if _flat_r is None:
            _flat_r = max(item.get("width") or size,
                          item.get("height") or size) / 2.0
        item["depth"] = max(0.01, float(_flat_r) * 0.05)
    else:
        item.setdefault("depth", item.get("height") or item.get("width") or size)
    item.setdefault("radius", max(item["width"], item["height"]) / 2)

    item.setdefault("color", [0.7, 0.7, 0.7])

    try:
        obj = fn(bpy, math, item, _helpers())
    except Exception as exc:
        print("SHAPE_FAILED", kind, type(exc).__name__, str(exc)[:150])
        return None
    if obj is None:
        return None

    obj.name = "%02d_%s" % (idx, item.get("name") or kind)
    # 平面图形默认躺在 XY 平面上，从侧上方看就是一条板。
    # 除非用户明确指定了旋转，否则把 X 轴转 90° 让它竖立——
    # 星形/多边形这样才看得出形状（实测躺着的时候像块砖）。
    _FACING = {"star", "ngon", "cross", "polygon_ring", "frame", "panel"}
    if kind in _FACING and not explicit_rot:
        rot = (math.radians(90), 0, 0)
    # 圆环/垫圈默认立起来。torus 建在 XY 平面（平躺），当轮子、手环、
    # 门环用时平躺就完全不像了。
    if kind in _UPRIGHT and not explicit_rot:
        rot = (math.radians(90), 0, 0)
    obj.rotation_euler = rot

    # 灯光和相机不吃材质，别硬挂
    if obj.type == "MESH":
        mat = make_material("mat_%02d" % idx, item["color"])
        obj.data.materials.clear()
        obj.data.materials.append(mat)
        # 平滑着色。
        # 不加这一句，球体渲出来是一条条棱面的多面体——用户要"一个
        # 可爱的卡通小人"，拿到的是一堆低模方块，看着像做不出来。
        # 形状本身没错，缺的只是这行法线平滑。
        # 立方体不要平滑（棱角会糊掉），所以按类型筛。
        if kind not in _FLAT_SHADED:
            try:
                for poly in obj.data.polygons:
                    poly.use_smooth = True
            except AttributeError:
                pass
        # 自动圆角：方块类的棱角倒一点，瞬间从"积木"变成"软陶"。
        # 用户给的参考图之所以好看，一半功劳在圆润的边缘上。
        # 只做小件（宽度 < 1 米）——大场景里的楼和墙倒角既看不出、
        # 又白白增加面数。
        elif kind in _BEVELED and item.get("width", 0) < 1.0:
            try:
                bpy.context.view_layer.objects.active = obj
                mod = obj.modifiers.new("auto_bevel", "BEVEL")
                mod.width = max(0.006, min(item.get("width", 0.2) * 0.08, 0.03))
                mod.segments = 3
                bpy.ops.object.modifier_apply(modifier=mod.name)
            except Exception:
                pass
    return obj


def setup_lighting(bright=False, reach=1.0, center=None):
    """布光。

    ## 为什么灯要跟着模型尺度走
    灯原来钉死在 (6,-6,9) / (-7,4,5)、功率 1200/400——那是给
    "几米大的场景"调的位置。实测一根 133mm 长、直径 16mm 的轴，
    相机距离 143，灯却在离原点 9 个单位的地方、功率还是 1200：
    光衰减后照到零件上几乎为零，整张图黑成一团（render.png 全黑）。
    所以位置按 reach 缩放、功率按 reach² 缩放（平方反比）。

    ## 灯还要跟着模型中心走
    光按 reach 缩放后，中心仍在原点。一根立在 z=0~133 的轴，
    灯照在底部、上半截发暗（实测上半段比下半段暗一档）。
    center 传包围盒中心，灯整体平移过去。
    """
    world = bpy.data.worlds.new("W")
    bpy.context.scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg:
        if bright:
            bg.inputs[0].default_value = (0.86, 0.87, 0.90, 1.0)
            bg.inputs[1].default_value = 1.3
        else:
            bg.inputs[0].default_value = (0.05, 0.06, 0.09, 1.0)
            bg.inputs[1].default_value = 1.0

    # 尺度因子：几米的场景 = 1.0；一根 133mm 的轴 ≈ 0.15。
    # 夹在 [0.05, 3.0]，避免退化成零或大到离谱。
    _k = max(0.05, min(float(reach or 1.0), 3.0))
    _p2 = max(_k * _k, 0.02)      # 功率按距离平方缩放
    _cx, _cy, _cz = (center or (0.0, 0.0, 0.0))

    # 主光：位在模型中心偏右上、再往上抬一点
    bpy.ops.object.light_add(
        type="AREA",
        location=(_cx + 6 * _k, _cy - 6 * _k, _cz + 9 * _k))
    key = bpy.context.active_object
    key.data.energy = (1200 if not bright else 900) * _p2
    key.data.size = (6 if not bright else 9) * _k

    # 补光
    bpy.ops.object.light_add(
        type="AREA",
        location=(_cx - 7 * _k, _cy + 4 * _k, _cz + 5 * _k))
    fill = bpy.context.active_object
    fill.data.energy = (400 if not bright else 550) * _p2
    fill.data.size = (8 if not bright else 10) * _k

    # **亮底时把灯压下去。** 亮底世界环境（0.86 灰、强度 1.3）本身
    # 就在照模型，再加 900 的主光会把浅灰零件打到全白——实测
    # 一根轴整个糊成一片，看不清阶梯和法兰（render 全白）。
    if bright:
        key.data.energy *= 0.35
        fill.data.energy *= 0.35


def setup_camera(cam_cfg, focus, face_side=1.0, head_on=False):
    """相机放在「正面偏左上方」，默认正对 -y 那一侧。

    angle 只在这个基准上微调左右（±60 度），避免模型选个角度把正面转到背面。
    face_side: 1.0 = 从 -Y 看（默认），-1.0 = 从 +Y 看。
    head_on: 正对拍摄（人物/头像）。默认的 18° 侧偏会把正脸推到画面一侧，
             实测头像的五官全挤在头的左边，看着像"五官歪了"，其实是机位。
    """
    dist = cam_cfg["distance"]
    height = cam_cfg["height"]
    # 相机放在 -y 一侧、x 略微偏正：正对 -y 面，同时带一点侧角看立体感。
    # 人物用 head_on 关掉侧偏——侧偏 >10° 时，正脸会被推到画面一侧。
    base = 1.5 if head_on else 18.0
    ang = math.radians(base + (cam_cfg["angle"] - 45) * (0.06 if head_on else 0.25))
    x = dist * math.sin(ang)
    y = -dist * math.cos(ang) * face_side

    bpy.ops.object.camera_add(location=(x, y, height))
    cam = bpy.context.active_object
    cam.data.lens = 50

    # 看向焦点：用 track-to 约束最稳，避免手算欧拉角出错
    tx, ty, tz = focus
    if abs(tz) < 0.01:
        tz = 0.0
    empty = bpy.data.objects.new("focus", None)
    bpy.context.collection.objects.link(empty)
    empty.location = (tx, ty, tz)

    con = cam.constraints.new(type="TRACK_TO")
    con.target = empty
    con.track_axis = "TRACK_NEGATIVE_Z"
    con.up_axis = "UP_Y"

    bpy.context.scene.camera = cam

    # 地面放到物体下方，不挡住物体
    ground_z = min(0.0, tz - 1.5)
    bpy.ops.mesh.primitive_plane_add(size=60, location=(0, 0, ground_z))
    ground = bpy.context.active_object
    gmat = make_material("ground", (0.10, 0.11, 0.14))
    gmat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.9
    ground.data.materials.append(gmat)
    return cam


def main():
    clean_scene()
    has_3mf = enable_3mf()
    objs = []
    for i, item in enumerate(SPEC["shapes"]):
        o = add_shape(item, i)
        if o:
            objs.append(o)
            # 修改器：在物体上加，然后应用掉
            for m in item.get("modifiers") or []:
                try:
                    apply_modifier(o, m)
                except Exception as e:
                    print("MOD_SKIP", m.get("type"), str(e)[:60])

    if not objs:
        print("NO_OBJECTS")
        return 1

    # 布尔运算：把 shape 里的 boolean 列表应用掉
    for b in SPEC.get("booleans") or []:
        try:
            apply_boolean(objs, b)
        except Exception as e:
            print("BOOL_SKIP", str(e)[:60])

    # 布尔可能删掉一些物体。注意不能访问已删除对象的 .name——
    # Blender 删对象后那个 Python 引用就失效了，读属性会抛
    # ReferenceError: StructRNA of type Object has been removed，
    # 整个脚本崩溃（之前布尔一直失败就是这原因）。
    # 正确做法是 try 一下，读得到才算还在。
    alive = []
    for o in objs:
        try:
            name = o.name
        except ReferenceError:
            continue
        if name in bpy.data.objects:
            alive.append(o)
    objs = alive

    from mathutils import Vector

    # ---------- 熔接：把散件并成一个连续网格 ----------
    #
    # 用户给了一张 ZBrush 手办参考图，差距不在"细节多少"，而在
    # **零件是散的还是一个整体**。我们的模型是几十个独立物体互相
    # 插着，交界处是硬的穿插线；雕刻作品是一个连续表面，交界是
    # 平滑过渡的。这是"积木"和"粘土"的根本差别。
    #
    # 两种做法都试过：
    #   voxel  —— 全部 join 之后体素重构，能把穿插处焊成一整块，
    #             再用 SMOOTH 磨掉体素台阶。**方块和圆柱也会变圆**。
    #   metaball —— 只用球做融合，方块退化成椭球，形状失真更厉害。
    #
    # **第一版直接把全部零件熔了，眼睛（4cm）也被磨平，整张脸糊掉。**
    # 真实手办流程里眼球本来就是**最后单独插进去**的独立件，不进雕刻。
    # 所以现在身体熔、五官留，靠 SPEC["fuse_keep"] 里的下标排除。
    if SPEC.get("fuse"):
        # 保留件的下标。物体名是 "%02d_名字"，前缀就是原始下标，
        # 所以不用自定义属性、也不怕布尔删掉几个（名字不会变）。
        _keep = set(SPEC.get("fuse_keep") or [])

        def _kept(o):
            try:
                return int(o.name.split("_", 1)[0]) in _keep
            except (ValueError, IndexError):
                return False

        _detached = [o for o in objs if o.type == "MESH" and _kept(o)]
        _meshes = [o for o in objs if o.type == "MESH" and not _kept(o)]
        if len(_meshes) >= 3:
            _mode = SPEC["fuse"]
            try:
                if _mode == "sdf":
                    # ---------- SDF 节点链 ----------
                    #
                    # 比 join+voxel_remesh 更对路的做法。区别：
                    #   voxel_remesh 是"把所有零件塞进同一张体素场再
                    #     重采样"，交界处只是两个实体相交，**没有过渡
                    #     半径**，所以看起来仍是硬接缝，只是台阶没了。
                    #   SDF 链走 网格→有符号距离场→**Fillet 只削凹角**
                    #     →转回网格。凹角正是零件交界处，削它等于
                    #     "焊缝抹了一道"，凸轮廓不受影响。
                    #
                    # **两个已经踩过的坑**：
                    # 1. 不能逐件用 ObjectInfo 喂——它在求值时拿不到
                    #    别的物体，整条链输出空网格、而且**不报错**，
                    #    渲染出来是"身体整个消失"。必须 join 成一个
                    #    网格，从 Group Input 进。
                    # 2. 不能用 object.convert(target="MESH") 求值——
                    #    实测拿到 0 顶点。必须 evaluated_get(depsgraph)
                    #    .to_mesh() 再拷回。
                    _allz = [v for _o in _meshes
                             for v in (_o.matrix_world @ Vector(c)
                                       for c in _o.bound_box)]
                    _sdf_h = (max(v.z for v in _allz)
                              - min(v.z for v in _allz)) or 1.0
                    # 体素 ≈ 最薄特征的 1/2~1/3。眼睛 4cm → 2cm 就够；
                    # 表面起伏要 6mm 以上尺度才采得到，所以压到 3~8mm。
                    _vx = min(max(_sdf_h / 200.0, 0.003), 0.008)
                    _it = int(SPEC.get("sdf_fillet") or 0)

                    bpy.ops.object.select_all(action="DESELECT")
                    # 重采样会丢掉面的材质归属，所以**先**记下每个
                    # 零件的世界包围盒和颜色，转回网格后按面的中心点
                    # 落在哪个盒子里重新赋材质。这是 SDF 路径保住
                    # "衣服是蓝的、脸是肉色"的唯一办法。
                    _zones = []
                    for _o in _meshes:
                        _bb = [_o.matrix_world @ Vector(c)
                               for c in _o.bound_box]
                        _lo = (min(v.x for v in _bb), min(v.y for v in _bb),
                               min(v.z for v in _bb))
                        _hi = (max(v.x for v in _bb), max(v.y for v in _bb),
                               max(v.z for v in _bb))
                        _mat = None
                        for _slot in _o.material_slots:
                            if _slot.material:
                                _mat = _slot.material
                                break
                        if _mat is not None:
                            _zones.append((_lo, _hi, _mat))
                    _src = _meshes[0]
                    for _o in _meshes:
                        _o.select_set(True)
                    bpy.context.view_layer.objects.active = _src
                    bpy.ops.object.join()
                    # join 之后 _meshes[1:] 那些物体已经被合并掉、
                    # Python 引用失效（StructRNA ... removed）。只能
                    # 直接用 _src 本身当来源。
                    _src = bpy.context.active_object

                    ng = bpy.data.node_groups.new(
                        "sdf_fuse", "GeometryNodeTree")
                    ng.interface.new_socket(
                        "Geometry", in_out="INPUT",
                        socket_type="NodeSocketGeometry")
                    ng.interface.new_socket(
                        "Geometry", in_out="OUTPUT",
                        socket_type="NodeSocketGeometry")
                    _gi = ng.nodes.new("NodeGroupInput")
                    _go = ng.nodes.new("NodeGroupOutput")

                    _to_sdf = ng.nodes.new("GeometryNodeMeshToSDFGrid")
                    _to_sdf.inputs[1].default_value = _vx
                    _to_sdf.inputs[2].default_value = 4
                    ng.links.new(_gi.outputs[0], _to_sdf.inputs[0])
                    _prev = _to_sdf.outputs[0]
                    if _it > 0:
                        _fil = ng.nodes.new("GeometryNodeSDFGridFillet")
                        _fil.inputs[1].default_value = _it
                        ng.links.new(_prev, _fil.inputs[0])
                        _prev = _fil.outputs[0]
                    _to_mesh = ng.nodes.new("GeometryNodeGridToMesh")
                    _to_mesh.inputs[1].default_value = 0.0
                    _to_mesh.inputs[2].default_value = 0.0
                    ng.links.new(_prev, _to_mesh.inputs[0])
                    ng.links.new(_to_mesh.outputs[0], _go.inputs[0])

                    _mod = _src.modifiers.new("sdf", "NODES")
                    _mod.node_group = ng
                    _dg = bpy.context.evaluated_depsgraph_get()
                    _ev = _src.evaluated_get(_dg)
                    _me = _ev.to_mesh()
                    # **不能只搬顶点**：to_mesh() 给的网格是物体**局部
                    # 坐标**，材质槽也在物体上。之前用 from_pydata 重建，
                    # 结果几何跑到原点、材质全丢（整块白）。
                    # 正确做法：to_mesh 出来的网格直接复制一份，
                    # 并把变换和材质槽一起继承。
                    _new = _me.copy()
                    _new.name = "fused"
                    _ev.to_mesh_clear()
                    _body = bpy.data.objects.new("fused", _new)
                    bpy.context.collection.objects.link(_body)
                    _body.matrix_world = _src.matrix_world.copy()
                    # 按空间位置把材质派回每个面。取"离面中心最近的
                    # 那个零件包围盒"，而不是"第一个命中的"——身体外层
                    # 的面常常同时落在躯干和衣服的盒子里，取最近的才对。
                    _mats = []
                    for _lo, _hi, _mat in _zones:
                        if _mat not in _mats:
                            _mats.append(_mat)
                    if _mats:
                        for _mat in _mats:
                            _body.data.materials.append(_mat)
                        for _p in _body.data.polygons:
                            _cx = sum(_body.data.vertices[_vi].co.x
                                      for _vi in _p.vertices) / len(_p.vertices)
                            _cy = sum(_body.data.vertices[_vi].co.y
                                      for _vi in _p.vertices) / len(_p.vertices)
                            _cz = sum(_body.data.vertices[_vi].co.z
                                      for _vi in _p.vertices) / len(_p.vertices)
                            _best = -1
                            _bestd = 1e9
                            for _zi, (_lo, _hi, _mat) in enumerate(_zones):
                                _mx = min(max(_cx, _lo[0]), _hi[0])
                                _my = min(max(_cy, _lo[1]), _hi[1])
                                _mz = min(max(_cz, _lo[2]), _hi[2])
                                _d = ((_cx - _mx) ** 2 + (_cy - _my) ** 2
                                      + (_cz - _mz) ** 2)
                                if _d < _bestd:
                                    _bestd = _d
                                    _best = _zi
                            if _best >= 0:
                                _p.material_index = _mats.index(
                                    _zones[_best][2])
                    # join 已经把散件并进 _src，只剩它要删。
                    bpy.data.objects.remove(_src, do_unlink=True)
                    bpy.context.view_layer.objects.active = _body
                    for _m in SPEC.get("fuse_mods") or []:
                        try:
                            apply_modifier(_body, _m)
                        except Exception as _e:  # noqa: BLE001
                            print("FUSE_MOD_SKIP", _m.get("type"),
                                  str(_e)[:60])
                    objs = [_body] + _detached
                    for _p in objs[0].data.polygons:
                        _p.use_smooth = True
                    print("FUSED sdf", len(_body.data.vertices),
                          "kept", len(_detached), "fillet", _it,
                          "voxel", round(_vx, 4))
                    # **结论：SDF 链能用，但不作为默认。**
                    # 实测（卡通小孩）：
                    #   voxel + 保五官 + 置换 → 15s，颜色分块正确
                    #   sdf  + 保五官 + 置换 → 50s，几何更柔和，
                    #     但材质归属**丢失**：重赋材质只能按包围盒
                    #     就近判断，结果整张脸被分到蓝色衣服上。
                    # 要修得用"最近原始顶点采样材质"，代价约等于
                    # 重做一遍；而 voxel 路径的画质已经够用。
                    # 保留这条路径给"不需要颜色"的 3D 打印用途
                    # （spec 里显式写 fuse="sdf" 才走）。
                elif _mode == "metaball":
                    _mb = bpy.data.metaballs.new("fuse_mb")
                    _mb.resolution = 0.02
                    _mb.render_resolution = 0.02
                    _mbo = bpy.data.objects.new("fuse_mbroot", _mb)
                    bpy.context.collection.objects.link(_mbo)
                    for _o in _meshes:
                        _bb = [_o.matrix_world @ Vector(c)
                               for c in _o.bound_box]
                        _cx = sum(v.x for v in _bb) / 8.0
                        _cy = sum(v.y for v in _bb) / 8.0
                        _cz = sum(v.z for v in _bb) / 8.0
                        _sx = max(v.x for v in _bb) - min(v.x for v in _bb)
                        _sy = max(v.y for v in _bb) - min(v.y for v in _bb)
                        _sz = max(v.z for v in _bb) - min(v.z for v in _bb)
                        _el = _mb.elements.new()
                        _el.co = (_cx, _cy, _cz)
                        _el.type = "ELLIPSOID"
                        _el.size_x = max(_sx / 2.0, 0.01)
                        _el.size_y = max(_sy / 2.0, 0.01)
                        _el.size_z = max(_sz / 2.0, 0.01)
                        _el.stiffness = 2.0
                    for _o in _meshes:
                        bpy.data.objects.remove(_o, do_unlink=True)
                    bpy.context.view_layer.objects.active = _mbo
                    _mbo.select_set(True)
                    bpy.ops.object.convert(target="MESH")
                    _body = bpy.context.active_object
                    objs = [_body] + _detached
                else:
                    bpy.ops.object.select_all(action="DESELECT")
                    for _o in _meshes:
                        _o.select_set(True)
                    bpy.context.view_layer.objects.active = _meshes[0]
                    bpy.ops.object.join()
                    _body = bpy.context.active_object
                    _body.name = "fused"
                    # 体素尺寸按模型大小定：太小会把细节磨没并爆面数，
                    # 太大就焊不住缝。取整体高度的 1/120，夹在 6~20mm。
                    _bbz = [_body.matrix_world @ Vector(c)
                            for c in _body.bound_box]
                    _h = (max(v.z for v in _bbz)
                          - min(v.z for v in _bbz)) or 1.0
                    _vx = min(max(_h / 120.0, 0.006), 0.02)
                    _body.data.remesh_voxel_size = _vx
                    _body.data.remesh_voxel_adaptivity = 0.0
                    _body.data.use_remesh_fix_poles = True
                    bpy.ops.object.voxel_remesh()
                    # 平滑次数是**磨掉五官的元凶**，不是体素尺寸：
                    # 实测 8 次 SMOOTH 把 4cm 的鼻子/嘴抹平。手办要的
                    # 是"体素台阶消失"，不是"表面变光滑"——2 次刚好
                    # 抹掉台阶，轮廓和凹凸都还在。
                    _sm = _body.modifiers.new("fuse_smooth", "SMOOTH")
                    _sm.factor = 0.5
                    _sm.iterations = 2
                    bpy.ops.object.modifier_apply(modifier=_sm.name)
                    # 熔完之后再叠"手工起伏"。体素重构出来的是**光板**，
                    # 没有雕刻的揉捏痕迹；细分 + 细置换能补回这层。
                    # 顺序不能反：先细分才有足够的面承载置换。
                    for _m in SPEC.get("fuse_mods") or []:
                        try:
                            apply_modifier(_body, _m)
                        except Exception as _e:  # noqa: BLE001
                            print("FUSE_MOD_SKIP", _m.get("type"),
                                  str(_e)[:60])
                    objs = [_body] + _detached
                for _p in objs[0].data.polygons:
                    _p.use_smooth = True
                print("FUSED", _mode, len(objs[0].data.vertices),
                      "kept", len(_detached))
            except Exception as _exc:  # noqa: BLE001
                print("FUSE_FAILED", _mode, str(_exc)[:160])

    # 用**真实包围盒**取景，不是物体落点平均值。
    # 之前的 focus 是各物体 location 的均值、相机距离还写死 8 米，
    # 结果一棵 1.5 米的树在白板中间只占一小点，看着像没建出来。
    # 地面不参与取景。
    # 主控几乎每个场景都铺一块 60x60 的地面；把它算进包围盒，
    # 1.6 米高的人就变成 60 米范围里的一个小点——实测人物三张图
    # 全是"画面正中一小坨"。地面是背景板，不是主体。
    #
    # **地面要按"相对场景"认，不能写死 8 米。**
    # 原判据是 dz<0.05 且长边>8 米。可 ground_cover 会把地面放大到
    # 刚好盖住场景——6 米的院子得到 7.5 米的地面，卡在 8 米门外，
    # 于是地面进了取景：跨度翻倍、物体缩成一条。更糟的是它还被
    # 后面的"人像判据"当成**最大的头**，直接把相机推到 42 米外、
    # 2.1 米高（实测城堡/庭院两张图全是地平线上一小条）。
    # 现在分两步：先把"薄板"（dz 远小于长边）挑出来，再把其中
    # **铺满整个场景**的那几块认成地面。
    def _dims(o):
        bb = [o.matrix_world @ Vector(c) for c in o.bound_box]
        return (bb,
                max(v.x for v in bb) - min(v.x for v in bb),
                max(v.y for v in bb) - min(v.y for v in bb),
                max(v.z for v in bb) - min(v.z for v in bb))

    _plates = []
    _solids = []
    for o in objs:
        bb, dx, dy, dz = _dims(o)
        if dz <= max(dx, dy) * 0.03:
            _plates.append((o, bb, dx, dy, dz))
        else:
            _solids.append((o, bb, dx, dy, dz))

    # 地面的判据：面积铺满实体的水平范围。没有实体时（只建了一块板），
    # 一块板也不能当地面丢掉，否则什么都不剩。
    _is_ground = set()
    if _solids:
        _solid_foot = max(max(d[2], d[3]) for d in _solids)
        for o, _bb, dx, dy, _dz in _plates:
            if max(dx, dy) >= _solid_foot * 0.9:
                _is_ground.add(o.name)

    subject_objs = [o for o in objs if o.name not in _is_ground] or list(objs)
    framed = [_dims(o)[0] for o in subject_objs]

    mins = Vector((1e9, 1e9, 1e9))
    maxs = Vector((-1e9, -1e9, -1e9))
    for bb in framed:
        for world_c in bb:
            mins = Vector((min(mins.x, world_c.x), min(mins.y, world_c.y), min(mins.z, world_c.z)))
            maxs = Vector((max(maxs.x, world_c.x), max(maxs.y, world_c.y), max(maxs.z, world_c.z)))
    # 室内场景的墙会挡住视线。
    #
    # 实测"精装客厅"：主控很认真地砌了四面 14 米长的墙把客厅围起来，
    # 相机在墙外，渲出来**整张图就是一面墙**，里面沙发茶几一个都看不见。
    # 相机固定在 -Y 侧，所以把 -Y 方向那面墙隐藏掉（相当于剖面图）。
    walls = []
    for o in objs:
        bb = [o.matrix_world @ Vector(c) for c in o.bound_box]
        dx = max(v.x for v in bb) - min(v.x for v in bb)
        dy = max(v.y for v in bb) - min(v.y for v in bb)
        dz = max(v.z for v in bb) - min(v.z for v in bb)
        thin = sorted((dx, dy))[0]
        long_side = sorted((dx, dy))[1]
        # 立着的、又长又薄的板 = 墙（地面 dz 很小，排除掉）
        if dz > 0.5 and long_side > 2.0 and thin < long_side * 0.35:
            walls.append((o, max(v.y for v in bb)))
    if len(walls) >= 3 and len(walls) < len(objs):
        front = min(walls, key=lambda w: w[1])
        front[0].hide_render = True
        front[0].hide_viewport = True
        objs = [o for o in objs if o is not front[0]]
        subject_objs = [o for o in subject_objs if o is not front[0]]

    focus = tuple((mins + maxs) / 2)
    diag = (maxs - mins).length

    # 相机距离跟着模型走。
    #
    # 用**水平跨度**而不是体对角线：场景类模型常有远处的高空元素
    # （太阳、云），对角线会被这些撑大，导致主体缩成画面中间一小块——
    # 实测整片树林+地面+太阳，树只占中间不到 1/5。
    # 取水平跨度和高度里大的那个，再留 1.35 倍余量。
    span_x = maxs.x - mins.x
    span_y = maxs.y - mins.y
    span_z = maxs.z - mins.z
    reach = max(span_x, span_y, span_z)
    cam_cfg = dict(SPEC["camera"])

    # 单体用亮白棚拍底，大场景用深色底。
    # 判据是跨度：人/头像/机器人都在 3 米以内，城堡客厅十几米开外。
    #
    # **机械零件反而要用深底。** 工程件是金属灰（0.42 左右），
    # 放在亮底（0.86）上对比只有 0.44，整张图糊成一片白（实测）；
    # 深底上轮廓和阶梯就分得清。所以这里不能用 `reach<4 就亮底`
    # 的通用规则，零件要单独排除。
    #
    # **注意：判定必须在 Python 侧算好传进去。** 渲染脚本
    # （_SCRIPT_TEMPLATE）在 Blender 里独立跑，看不到本模块的函数——
    # 在里面直接调 `_is_machine_part(...)` 会 NameError，整个作业崩掉。
    _is_part = bool(SPEC.get("is_part"))
    _ctr = ((mins.x + maxs.x) / 2.0,
            (mins.y + maxs.y) / 2.0,
            (mins.z + maxs.z) / 2.0)
    setup_lighting(bright=(reach < 4.0) and not _is_part, reach=reach,
                   center=_ctr)

    # 相机距离按**视场角**算，不是拍脑袋乘个系数。
    #
    # 原来写的是 distance = reach * 1.35，可镜头是 50mm、画幅 36mm，
    # 水平半视角只有 atan(18/50) ≈ 19.8°；圆心到包围盒最远角是
    # reach * 0.866（体对角线一半），要求它落在视角内，
    # 距离得是 reach * 0.866 / tan(19.8°) ≈ reach * 2.4。
    # 1.35 只够 reach * 0.46，也就是**画面只能装下整个模型的一半** ——
    # 实测拱桥（14 米宽）两端桥墩全被切在画面外。
    #
    # 而且取景要**同时满足水平和垂直**：800x600 画幅时垂直视角更窄
    # （16:9 反之）。只按水平算，城市街区这种又宽又高的场景会被
    # 上下切掉。这里两个方向都算，取更远的那个。
    # **分辨率要从 spec 读，不能写死 800x600。**
    # 主控可以给 1920x1080、也可以给 640x480，画幅比例一变，
    # 水平/垂直视场角就跟着变，按错的算会把主体切出画面。
    _RENDER_W = int((SPEC.get("render") or {}).get("width") or 800)
    _RENDER_H = int((SPEC.get("render") or {}).get("height") or 600)
    half_h = math.atan(18.0 / 50.0)                    # 水平半视角
    half_v = math.atan((18.0 * _RENDER_H / _RENDER_W) / 50.0)  # 垂直半视角
    # 相机在 -Y 侧看过去，宽度看 X 跨度，高度看 Z 跨度。
    # 不能把 r_xy 和 r_z 相加——那是把"横向半径"当成"纵向也占这么多"，
    # 实测会让城市街区缩成画面中间一小块。
    fit_h = (span_x / 2.0) / math.tan(half_h)
    # 垂直方向只看**相对焦点**的高度。
    # 原来写的是 span_z/2 + focus[2]，等于把模型的绝对高度又加了一遍：
    # 卡通小人 1.3 米高、焦点在 0.9 米，距离被算成 6.3 米而不是 3 米，
    # 渲出来小人只占画面 1/6。相机本来就是对着 focus 看的。
    fit_v = (span_z / 2.0) / math.tan(half_v)

    # ---- 俯角：按模型的**宽高比**自适应 ----
    #
    # 原来 height = focus_z + reach*0.45，对细高的东西（人、墙）刚好，
    # 对**宽而矮**的东西（城堡、街区、院子）就不够了：reach 由水平
    # 跨度决定，0.45 倍抬上去，水平距离又远，实际俯角只有十几度，
    # 渲出来像从地面平看过去，屋顶和平面布局全被压扁。
    #
    # 实测用户对城堡图的反馈就是"视角最好还能改一改，从斜上方往下的
    # 可以看的全一点"。所以改成：**越扁的模型俯角越大**。
    #
    #   flat = 水平跨度 / 高度   （1 = 接近球，4+ = 很扁）
    #   俯角 25°（高瘦）→ 55°（很扁）
    _flat = max(span_x, span_y) / max(span_z, 1e-6)
    # 超过 3 就当 3，避免极端值把角度顶到 90°
    _flat = min(max(_flat, 1.0), 3.0)
    # **实测调参**：25°~55° 那一版渲出来，城堡的塔仍被主墙体挡住、
    # 庭院的地面占了大半画面（俯得够，但因为 distance 按整个水平
    # 跨度算，主体被推得很远，看着像贴纸）。改成 32°~62°，
    # 同时**距离按投影收紧**，让主体重新占满画面。
    _tilt = math.radians(32.0 + (_flat - 1.0) * 15.0)     # 32°~62°
    # 主控指定的俯角优先。它知道自己在建什么（院子/塔/摆件），
    # 比按宽高比猜准；只有在它没给的时候才用上面的自适应值。
    if cam_cfg.get("tilt") is not None:
        _tilt = math.radians(float(cam_cfg["tilt"]))

    # 俯视时，模型在画面上的纵向范围：
    #   高度方向投影 = span_z × cos(俯角)
    #   进深方向投影 = 进深 × sin(俯角)
    #
    # **进深必须整段算。** 原来写的是 `span_y * 0.5`，理由是"整个地面
    # 按 sin 折算会把主体推远"（俯 62° 时 14 米地面折成 12.4 米）。
    # 但那次的真正问题是**地面本身不该进包围盒**，不是 sin 折算错了。
    # 砍一半的代价很直接：实测重做的小房子 span_y=13.3 米、span_z=5.6，
    # 俯 40° 实际纵向占 13.3×sin40 + 5.6×cos40 = 12.9 米，
    # 而按一半只算了 6.4 米 → 相机被拉近一倍，**整张图只剩屋顶**。
    # 地面排除之后，进深就该老老实实全算。
    _proj = span_z * math.cos(_tilt) + span_y * math.sin(_tilt)
    fit_v = max(fit_v, (_proj / 2.0) / math.tan(half_v))
    # **横向不能收紧。** 原来写的是 `fit_h * 0.85`，理由是"俯下去之后
    # 画面上下留白多了，可以靠近一点"。但水平方向的投影**不随俯角变小**
    # ——X 跨度在画面里始终占那么宽，靠近就把两边切掉。
    # 实测重做的小房子（14.6 米宽）：按 0.85 算出来 17 米，50mm 镜头
    # 在那个距离只能看到 12 米宽，**整张图只剩屋顶一角**，
    # 房子两边的墙全在画面外。留白要靠 1.15 那个系数给，不是靠先砍 15%。
    cam_cfg["distance"] = max(fit_h, fit_v, reach * 0.7) * 1.15

    # 俯角 → 相机位置。setup_camera 里 `y = -dist*cos(ang)`，ang 只是
    # 左右偏角（18°），所以**水平距离 ≈ dist**；高度是独立设的。
    # 要得到俯角 tilt，必须满足 tan(tilt) = (height - focus_z) / dist。
    #
    # 但俯视会让**视距**变长：sqrt(d² + h²)。视距一变，主体大小也跟着
    # 变，所以这里一次把两件事定下来：
    #   1) 先按 fit 算出"沿视线要多远" = D
    #   2) 水平距离 dist = D·cos(tilt)，高度差 = D·sin(tilt)
    # 这样 tan = (D·sin)/(D·cos) = tan(tilt)，角度和大小同时正确。
    _D = cam_cfg["distance"]
    cam_cfg["distance"] = _D * math.cos(_tilt)
    cam_cfg["height"] = focus[2] + _D * math.sin(_tilt)

    # ---- 单体人物/头像：改拍"胸像"，别把五官拍丢 ----
    #
    # 上面的通用取景是给**场景**设计的：相机架高俯视，整个模型塞进画面。
    # 用在人身上两头不讨好——
    #   1) 相机高度 = focus_z + reach*0.45，1.9 米的人算出来 1.45 米，
    #      **低于头顶**，是仰拍，脸被顶到画面上沿、被透视压扁；
    #   2) 相机固定侧偏 18°，正脸被推到画面一侧，看起来"五官歪了"。
    #      实测头像渲出来五官全挤在头的左下角——坐标其实是对的，
    #      是机位造成的错觉。
    # 人物就该像影棚拍胸像：镜头和脸等高、正对着脸。
    _is_figure_view = False
    if len(subject_objs) >= 5:
        _ds = []
        for _o in subject_objs:
            _bb = [_o.matrix_world @ Vector(c) for c in _o.bound_box]
            _ds.append(max(max(v.x for v in _bb) - min(v.x for v in _bb),
                           max(v.y for v in _bb) - min(v.y for v in _bb),
                           max(v.z for v in _bb) - min(v.z for v in _bb)))
        _ds.sort()
        _big = _ds[-1] or 1.0
        _med = _ds[len(_ds) // 2]
        _tight = max(span_x, span_y, span_z) <= _big * 4.0
        # 尺寸悬殊（有头这种大件 + 一堆小件）且聚在一起 = 单体人物/机械。
        #
        # **必须有绝对尺度上限**，和 blender_layout.is_figure 同一套理由：
        # "一个大件 + 一堆小件"这个形状描述对**任何建筑**都成立——实测
        # 城堡是"主墙 7 米 + 四座塔 1.2 米"，中位数远小于主墙的 0.6 倍，
        # 于是被判成人像。后果是焦点被抬到主墙中心、镜头怼近到
        # 主墙 × 3 米，俯角整段被 `cam_cfg["height"]` 覆盖掉，
        # 渲出来就是用户说的"贴地平看、模型缩成一条"。人头只存在于
        # 最大件 ≤ 2.5 米的模型里（双峰分布的空档）。
        if _tight and _med <= _big * 0.6 and _big <= 2.5:
            _is_figure_view = True

    if _is_figure_view:
        # 找最大的那个物体当"头/主体"，把焦点抬到它的中心。
        # 人物用头当焦点，全身像也能保证脸在画面正中最清晰的位置。
        _head = None
        _head_d = 0.0
        for _o in subject_objs:
            _bb = [_o.matrix_world @ Vector(c) for c in _o.bound_box]
            _d = max(max(v.x for v in _bb) - min(v.x for v in _bb),
                     max(v.y for v in _bb) - min(v.y for v in _bb),
                     max(v.z for v in _bb) - min(v.z for v in _bb))
            if _d > _head_d:
                _head_d, _head = _d, _o
        if _head is not None:
            _bb = [_head.matrix_world @ Vector(c) for c in _head.bound_box]
            _hz = sum(v.z for v in _bb) / 8.0
            _hy = sum(v.y for v in _bb) / 8.0
            # 这个"人物"是**头像特写**还是**全身/半身像**？
            # 判据：主体（头）的尺寸占整体高度多少。
            #   头像：头 0.23 / 整体 0.3        → 77%，是特写
            #   卡通：头 0.7  / 整体 1.3        → 54%
            #   站立：头 0.23 / 整体 1.7        → 14%，是全身
            # 分错了后果很直接：全身像被当头像拍，焦点抬到头上、
            # 镜头怼近，身体全被裁在画面外。
            _portrait = _head_d >= span_z * 0.5 if span_z > 0 else False
            if _portrait:
                # 头像特写：焦点对准头心，镜头与脸等高
                focus = (focus[0], _hy, _hz)
                cam_cfg["height"] = _hz + _head_d * 0.15
                cam_cfg["distance"] = max(cam_cfg["distance"], _head_d * 3.0)
            else:
                # 全身/半身：焦点仍在身体中段（别把腿挤出画面），
                # 只是相机抬到胸口高度、正对着拍，别仰拍。
                cam_cfg["height"] = focus[2] + span_z * 0.10
                # 全身像需要比"塞满画面"更远一点，否则头顶/脚会贴边
                cam_cfg["distance"] = cam_cfg["distance"] * 1.15

    # 正面在哪边？主控建的"脸"有时在 -Y（相机默认侧），有时在 +Y。
    # 实测卡通人物的头发/眼睛全建在 +Y，相机在 -Y 拍出来是个后脑勺，
    # 用户要的"可爱一点"完全看不见。判据：把**小件**（尺寸不到最大
    # 件 1/4 的细节：眼睛、鼻子、按钮）按 y 分成两半，哪边多就转过去。
    #
    # 只在**紧凑的单体**上做这件事：场景（城市/花园）里小件本来就
    # 随机撒，按 y 数一下会乱转相机。用"跨度 ≤ 最大件 4 倍"限住。
    face_side = 1.0
    if len(subject_objs) >= 5:
        sizes = []
        for o in subject_objs:
            bb = [o.matrix_world @ Vector(c) for c in o.bound_box]
            d = max(max(v.x for v in bb) - min(v.x for v in bb),
                    max(v.y for v in bb) - min(v.y for v in bb),
                    max(v.z for v in bb) - min(v.z for v in bb))
            cy = sum(v.y for v in bb) / 8.0
            sizes.append((d, cy))
        ds = sorted(s[0] for s in sizes)
        median = ds[len(ds) // 2]
        biggest = ds[-1] or 1.0
        tight = max(span_x, span_y, span_z) <= biggest * 4.0
        # **只在人体尺度上判脸**。
        # 原来靠"跨度 ≤ 最大件 4 倍"限成紧凑单体，但那条对**宽扁的
        # 大场景**完全无效：实测城市街区最大件 8 米、跨度 8.2 米，
        # 比值 1.03，照样被判成"紧凑"，然后拿楼群的小窗子投票把
        # 相机翻到背面。真正的判据是**绝对尺度**——人脸只存在于
        # 最大件 ≤ 2.5 米的模型里（和 blender_layout._is_figure 同一套）。
        human_scale = biggest <= 2.5
        # "细节件"用中位数判定，不用最大件的比例。
        # 原判据 d < biggest*0.25 在实测头像上筛出 0 个：头 0.26 米、
        # 五官 0.10 米，0.10 远大于 0.065，于是 face_side 永远是 1.0，
        # 相机一直拍后脑勺。人头本来就是"一个大球+一串同样大的小球"，
        # 按中位数取一半是对的。
        #
        # 但**不能把家具算进来**。实测"坐在椅子上的人"：椅背/椅腿
        # 也是小件，且全在人物**背后**（+Y），数下来背面小件过半，
        # 相机翻到 +Y —— 正好被椅背挡住整个人。
        # 家具的特征是**低**（离焦点远）且**贴地**：只统计 z 落在
        # 主体高度中段的细节件。
        zs_all = [(min(v.z for v in [o.matrix_world @ Vector(c)
                                     for c in o.bound_box]),
                   max(v.z for v in [o.matrix_world @ Vector(c)
                                     for c in o.bound_box]))
                  for o in subject_objs]
        zb = min(z for z, _ in zs_all)
        zt = max(t for _, t in zs_all)
        # 分带要用**中心** z，不能拿包围盒上沿当分母。
        # 实测头像：zt=1.70 是眉毛的包围盒顶（中心 1.63），算出来的
        # "头部带下限"是 1.634 —— 比眉毛中心还高，整张脸一件都进不去，
        # 拿到 0 票。这里把 zt 改成中心的最大值，和下面按中心比较对齐。
        zc_max = max(sum(v.z for v in [o.matrix_world @ Vector(c)
                                       for c in o.bound_box]) / 8.0
                     for o in subject_objs)
        # **优先听头部，中段只当退路。**
        #
        # 理由：脸一定长在头上，而椅子/家具永远不在头上。
        # 实测"坐在椅子上的人"（38 件，带 name）：
        #   - 头部带（80%~100%）：眼睛×2、瞳孔×2、鼻、嘴、眉×2，
        #     全部 y≈-0.10 → 人脸在 -Y，**判对了**
        #   - 中段带（25%~85%）：椅腿×4 在 y=+0.22、手×2 在 y=-0.26，
        #     背面 4 票 > 正面 2 票 → 翻到 +Y，**正对着椅背**
        # 两条带子混在一起投票，就是被椅子腿盖过人脸。
        # 所以：头部有 ≥2 票就只信头部；否则才退回中段。
        # **"细节件"的基准是头，不是中位数。**
        # 中位数在头像上直接失效：12 件里有 8 件是 0.04 米的五官，
        # 中位数就是 0.04，median*0.8=0.032 —— 所有五官都被判成
        # "大件"排除了，一张有完整五官的脸拿到 0 票。
        # 脸的比例本来就是相对头的：五官比头小一截。用头半径判。
        top_band = [(o, d, cy) for o, (d, cy) in zip(subject_objs, sizes)
                    if (sum(v.z for v in [o.matrix_world @ Vector(k)
                                          for k in o.bound_box]) / 8.0)
                    >= zb + (zc_max - zb) * 0.80]
        if top_band:
            head_d = max(t[1] for t in top_band) or 1.0
        else:
            head_d = biggest
        detail_max = head_d * 0.85
        mid_lo = zb + (zc_max - zb) * 0.25
        mid_hi = zb + (zc_max - zb) * 0.85
        top_lo = zb + (zc_max - zb) * 0.80
        top_hi = zc_max + 0.001
        head_ys = []
        mid_ys = []
        # **关节球不能投票，它是我们自己的补丁。**
        # `add_joint_spheres` 补的球散在四肢接缝上，样样都比头小，
        # 全是"细节件"。实测 1a153ce8（跑步的人）：头部带 3 票
        # **全部来自关节球**（y=-0.28/-0.28/-0.40），真正的五官一件
        # 都没建，于是 3 票对 0 把相机翻到背面。它不是脸的一部分。
        for o, (d, cy) in zip(subject_objs, sizes):
            if d > detail_max:
                continue
            if o.name.endswith("_关节"):
                continue
            bb = [o.matrix_world @ Vector(k) for k in o.bound_box]
            oz = sum(v.z for v in bb) / 8.0
            if top_lo <= oz <= top_hi:
                head_ys.append(cy)
            elif mid_lo <= oz <= mid_hi:
                mid_ys.append(cy)
        # **头部至少 3 票才听它的，不够就完全不翻。**
        # 实测"跑步的人"：整个 spec 没建任何五官（18 件全是头、脖子、
        # 躯干、四肢、关节）。头部带只剩 2 票，以前会退回中段带 ——
        # 而中段带里是四肢，跑步姿势前后腿分在 y=±0.3~1.0，
        # 票数纯属随机，翻过去仍是后脑勺，白折腾一场。
        # 没有脸就没有"正面"，保持默认机位最好。
        small = head_ys if len(head_ys) >= 3 else []
        if tight and human_scale and len(small) >= 2:
            # **基准线用头的 y**，不是全体均值、也不是最大件。
            # 实测这两种都翻过车：
            #   全体均值 —— 坐姿的脚在 y=-0.45 把均值拉到 -0.142，
            #               比眼睛的 -0.10 还靠前，五官全被判成背面，
            #               相机翻到 +Y 正对椅背
            #   最大件   —— 头像作业里最大的是一圈 torus(e=1,1,1)，
            #               它恰好也在头顶带，y=-0.355 成了基准
            # 头才是脸的家。头部带里**中等偏大**的那件就是头：torus
            # 那种离群大件要排掉，所以取"排掉离群件后最大的那个"。
            top_items = []
            for o, (d, cy) in zip(subject_objs, sizes):
                bb = [o.matrix_world @ Vector(k) for k in o.bound_box]
                oz = sum(v.z for v in bb) / 8.0
                if top_lo <= oz <= top_hi:
                    top_items.append((d, cy))
            body_y = None
            if top_items:
                top_items.sort(key=lambda t: -t[0])
                # **离群大件的意思是"比第二名大很多"，不是"最大"。**
                # 原来直接丢掉 top_items[0]，再取剩下的最大件。实测卡通
                # 小孩：头和头发是两个 0.64 的球（一样大），两个一起被
                # 丢掉，基准线落到一片刘海（y=-0.315）上——比眼睛的
                # -0.301 还靠前，眼睛耳朵全判成"背面"，10 票对 6 票，
                # 相机转到后脑勺。
                # 头像作业那种 2 米 torus 对 0.26 米的头，才是真离群
                # （7.7 倍），该丢。
                if len(top_items) >= 2 and top_items[0][0] > top_items[1][0] * 2.5:
                    top_items = top_items[1:]
                dmax = top_items[0][0]
                # 和头差不多大的都算"头这一坨"（头 + 头发/帽子），
                # 取它们 y 的中位数当基准。
                head_grp = sorted(t[1] for t in top_items
                                  if t[0] >= dmax * 0.75)
                body_y = head_grp[len(head_grp) // 2]
            if body_y is None:
                body_y = max(sizes, key=lambda t: t[0])[1]
            front_n = sum(1 for cy in small if cy < body_y - 1e-6)
            back_n = len(small) - front_n
            # 原来是 back_n >= 3。实测头像只有 2 个细节件能筛出来
            # （其余五官和头一样大），门槛卡死，相机永远拍后脑勺。
            # 改成"背面的细节件过半、且至少 2 个"。
            #
            # **再加一条一边倒**：背面票数要 ≥ 正面的 2 倍。
            # 实测两个对称的怪物（525f6cf3 的 29:？和 e5a321a2 的
            # 9 票对 0）都是"侧对镜头"的对称体，fy=0.0 正好把零件
            # 劈成两半，翻过去同样是侧脸，白翻。真正拍后脑勺的时候
            # 五官全在一侧，差距是多倍的。
            #
            # **还要真正有"脸"**：五官必须偏离中轴。
            # 实测新提示词产出的盆栽植物（28de6996）：叶子一圈圈对称，
            # 每层 4 片，y 有 +0.3 也有 -0.3，凭票数算出 7:3 一边倒，
            # 相机白白翻到背面——可那是个完全对称的圆东西，翻哪面一样。
            # 人脸的特征是零件整体偏在头的前方。
            # **只有拿到名字级证据才翻相机。**
            # 几何投票试过三轮，每轮都翻错一类东西：
            #   - 只看票数 → 对称的盆栽叶子（28de6996）7:3 假一边倒
            #   - 加"中位数偏离中轴" → 4 个树冠球里 3 正 1 负就过线
            #   - 加"两侧各占 30%" → 树顶只有 4 个球，25% 卡在门外
            # 根子上：**"有没有脸"这件事，几何猜不出来**。而翻错的
            # 代价是单向的——默认机位本来就是正面，翻了就把后脑勺
            # 给用户看；不翻最坏也只是看到背面（和之前一样）。
            # 所以只认最硬的证据：头部带里有名字叫"眼/鼻/嘴/眉"的件。
            _FACE_W = ("眼", "eye", "鼻", "nose", "嘴", "mouth", "眉",
                       "brow", "耳", "ear", "瞳", "pupil", "iris")
            _named_ys = []
            for o, (d, cy) in zip(subject_objs, sizes):
                if o.name.endswith("_关节"):
                    continue
                _nm = o.name.lower()
                if not any(w in _nm for w in _FACE_W):
                    continue
                _oz = sum(v.z for v in [o.matrix_world @ Vector(k)
                                        for k in o.bound_box]) / 8.0
                if _oz >= top_lo:
                    _named_ys.append(cy)
            if len(_named_ys) >= 2:
                _fm = sorted(_named_ys)[len(_named_ys) // 2]
                _fs = (max(_named_ys) - min(_named_ys)) or 1.0
                _has_face_side = abs(_fm - body_y) > _fs * 0.15
            else:
                _has_face_side = False
            if back_n >= 2 and back_n > front_n * 2 and _has_face_side:
                face_side = -1.0

    setup_camera(cam_cfg, focus, face_side, head_on=_is_figure_view)
    # 机位是"看着不对劲"类问题里最难从渲染图反推的：距离/高度/俯角
    # 三个数一旦哪个被后面的分支覆盖掉，图上只表现为"模型缩成一条"，
    # 看不出是哪一步错的。打出来，重渲时能一眼对上。
    _h_d = cam_cfg["height"] - focus[2]
    _tilt_deg = math.degrees(math.atan2(_h_d, max(cam_cfg["distance"], 1e-6)))
    print("CAMERA",
          "dist=%.2f" % cam_cfg["distance"],
          "height=%.2f" % cam_cfg["height"],
          "focus_z=%.2f" % focus[2],
          "tilt=%.1f°" % _tilt_deg,
          "figure=%s" % _is_figure_view,
          "ground=%d" % len(_is_ground),
          "span=(%.1f,%.1f,%.1f)" % (span_x, span_y, span_z))

    r = SPEC["render"]
    scene = bpy.context.scene
    scene.render.resolution_x = r["width"]
    scene.render.resolution_y = r["height"]
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = os.path.join(OUTDIR, "render")

    # 引擎名要**探测**，不能写死。
    # Blender 4.2~5.0 叫 BLENDER_EEVEE_NEXT，这台 5.1.2 已经改回
    # BLENDER_EEVEE。写死 → 赋值抛 TypeError → except 兜底成
    # WORKBENCH —— 那是无光照的"底板"渲染器，渲出来颜色发暗、
    # 没有材质质感、世界背景完全不参与。实测所有模型的画面
    # 都比参考图暗一大截，根因就在这。日志里一个字都不报。
    _want = {"EEVEE": ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"),
             "CYCLES": ("CYCLES",),
             "WORKBENCH": ("BLENDER_WORKBENCH",)}.get(r["engine"], ())
    _avail = {item.identifier for item in
              type(scene.render).bl_rna.properties["engine"].enum_items}
    for _name in _want:
        if _name in _avail:
            scene.render.engine = _name
            break
    else:
        if "BLENDER_WORKBENCH" in _avail:
            scene.render.engine = "BLENDER_WORKBENCH"

    if r["engine"] == "CYCLES":
        scene.cycles.samples = r["samples"]
        try:
            scene.cycles.device = "GPU"
        except Exception:
            pass
    elif r["engine"] == "EEVEE":
        try:
            scene.eevee.taa_render_samples = r["samples"]
        except Exception:
            pass

    # 保存工程文件
    try:
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUTDIR, "model.blend"))
    except Exception as exc:
        print("SAVE_BLEND_FAILED", exc)

    # 导出 STL
    try:
        bpy.ops.wm.stl_export(
            filepath=os.path.join(OUTDIR, "model.stl"),
            export_selected_objects=False,
        )
    except Exception as exc:
        print("EXPORT_STL_FAILED", exc)

    # 导出网格 JSON，交给 Python 侧拼成 3MF。
    # 不用 bpy.ops.export_mesh.threemf：用户机器上那个插件是
    # Blender 2.80 时代的（1.0.2），在 5.1 上直接
    # TypeError: Export3MF.__init__() takes 1 positional argument…
    # 改别人的插件目录不牢靠（升级 Blender 就白改），
    # 而 3MF 本身就是 zip + XML，自己拼更稳。
    try:
        meshes = []
        dg = bpy.context.evaluated_depsgraph_get()
        for ob in objs:
            if ob.type != 'MESH':
                continue
            ev = ob.evaluated_get(dg)
            me = ev.to_mesh()
            me.calc_loop_triangles()
            mw = ob.matrix_world
            verts = []
            for v in me.vertices:
                co = mw @ v.co
                # Blender 用米，3MF 用毫米
                verts.append([co.x * 1000.0, co.y * 1000.0, co.z * 1000.0])
            faces = [[t.vertices[0], t.vertices[1], t.vertices[2]]
                     for t in me.loop_triangles]
            if verts and faces:
                meshes.append({"name": ob.name, "vertices": verts,
                               "faces": faces})
            ev.to_mesh_clear()
        with open(os.path.join(OUTDIR, "meshes.json"), "w", encoding="utf-8") as fp:
            json.dump(meshes, fp)
        print("MESHES_JSON_DONE", len(meshes))
    except Exception as exc:
        print("MESHES_JSON_FAILED", exc)

    bpy.ops.render.render(write_still=True)
    print("RENDER_DONE", os.path.join(OUTDIR, "render.png"))
    print("OBJECTS", len(objs))
    return 0


sys.exit(main())
'''
