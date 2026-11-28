"""自己实现 3MF 导出（不依赖 Blender 插件）。

## 为什么不用现成插件
用户机器上装的 Blender3mfFormat 是 1.0.2（面向 Blender 2.80），
在 Blender 5.1 上直接报：
    TypeError: Export3MF.__init__() takes 1 positional argument but 2 were given
改插件源码能通，但那是别人的目录，升级 Blender 就白改一次。

## 3MF 是什么
本质就是一个 zip，里面放几份 XML：
    [Content_Types].xml        声明每种后缀的 MIME
    _rels/.rels                指向主模型
    3D/3dmodel.model           真正的网格数据（顶点 + 三角面）
所以直接导就行，格式简单且稳定。

单元测试见 boot/probe_3mf.py。
"""

import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

CONTENT_TYPES = '''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
'''

RELS = '''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
'''

MODEL_HEAD = '''<?xml version="1.0" encoding="UTF-8"?>
<model unit="{unit}" xml:lang="en-US"
       xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <basematerials id="1">
      <base name="default" displaycolor="#FFFFFFFF"/>
    </basematerials>
{objects}
  </resources>
  <build>
{builds}
  </build>
</model>
'''

OBJECT_TMPL = '''    <object id="{oid}" type="model" pid="1" pindex="0">
      <mesh>
        <vertices>
{verts}
        </vertices>
        <triangles>
{tris}
        </triangles>
      </mesh>
    </object>'''


def export_3mf(meshes, path, unit="millimeter"):
    """把若干网格写成 3MF。

    meshes: [{"name": str, "vertices": [(x,y,z), ...],
              "faces": [(i,j,k), ...]}]
            坐标单位与 unit 一致（默认毫米）。
    path:   输出 .3mf 路径。
    返回 (成功?, 说明)。
    """
    if not meshes:
        return False, "没有可导出的网格"

    objects, builds = [], []
    oid = 2  # 1 已经被 basematerials 占了
    tris_total = 0

    for m in meshes:
        verts = m.get("vertices") or []
        faces = m.get("faces") or []
        if not verts or not faces:
            continue
        v_xml = "\n".join(
            '          <vertex x="%.5f" y="%.5f" z="%.5f"/>' % (v[0], v[1], v[2])
            for v in verts
        )
        t_xml = "\n".join(
            '          <triangle v1="%d" v2="%d" v3="%d"/>' % (f[0], f[1], f[2])
            for f in faces
        )
        objects.append(OBJECT_TMPL.format(
            oid=oid, verts=v_xml, tris=t_xml,
            name=escape(str(m.get("name") or "object")),
        ))
        builds.append('    <item objectid="%d"/>' % oid)
        tris_total += len(faces)
        oid += 1

    if not objects:
        return False, "网格数据为空"

    model = MODEL_HEAD.format(
        unit=unit,
        objects="\n".join(objects),
        builds="\n".join(builds),
    )

    out = Path(str(path))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", CONTENT_TYPES)
            z.writestr("_rels/.rels", RELS)
            z.writestr("3D/3dmodel.model", model)
    except (OSError, zipfile.BadZipFile) as exc:
        return False, f"写文件失败：{exc}"

    return True, f"{out}（{len(objects)} 个物体，{tris_total} 个三角面，{out.stat().st_size} 字节）"


def meshes_from_objects(count_mm=1.0):
    """占位：真正的网格由 Blender 侧通过 JSON 传过来。

    这个函数只是让调用方知道接口形状，实际不用。
    """
    return []
