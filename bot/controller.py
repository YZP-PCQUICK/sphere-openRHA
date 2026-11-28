"""四模型分工（用户指定的架构）。

架构：
    微信（主人账号 / 家人账号）
        ↓
    【前置模型】minimax-m3.1-flash —— 只管聊天、人设、记忆
        │  发现是任务，原话转发
        ↓
    【主控模型】glm-5.3 —— 判断用哪个工具、生成参数
        │
        ├─ 工程软件（SolidWorks / Blender / Keil / CAD / Origin / EDA）
        ├─ Claude Code（写代码，模型不动）
        └─ OpenClaw（kimi-k3-1 兜底强生态）

选型依据（本地实测，网上跑分查不到所以自己测的）：

前置 minimax-m3.1-flash：
  - 情感回复最自然（"今天真的辛苦你啦，抱抱你。你不需要一直表现得很好"）
  - x0.08 最便宜，适合高频聊天
  - 5.4s 可接受

主控 glm-5.3：
  - 工具调用 5/5 全对，参数完整
  - 3.5s 比 pro 系快一倍
  - 官方描述明确是「复杂软件工程和长程 agent 任务」
  - 1M 上下文，能吃下完整的工具文档

OpenClaw kimi-k3-1：
  - 工具 5/5，长程任务官方描述「复杂、长程自主任务」
  - 1M 上下文适合兜底复杂场景
  - 比 k3.1-pro 便宜（x1.62 → x1.62 同价但更快）

为什么不选 deepseek-v4-pro：
  实测工具也对，但 9.6s 聊天明显慢于 flash，x0.51 也不便宜。
  主控位置 glm-5.3 在速度和价格上都更优。

为什么不选 kimi-k2.7（原来用的）：
  工具 5/5 没问题，但 4.6s 比 glm-5.3 慢，且 fixed medium 推理不可调。
"""

import json
import re
import threading
import time
import uuid
from datetime import datetime

# 主控模型的系统提示：只做调度判断，不管聊天
CONTROLLER_PROMPT = r"""你是执行调度器。用户下达了任务，你要判断用哪个工具、填什么参数。

【可用工具】
{tools}

【用户的文件习惯】（找东西先看这里，别乱猜路径）
{file_layout}

【规则】
1. 只输出要执行的东西。不要解释、不要寒暄、不要列步骤、不要问"要不要我"。
2. 需要几个工具就写几行标记，一行一个，按执行顺序。
3. 参数必须完整：路径写全，尺寸带数值。不要用"那个文件""之前的"指代。
4. **参数缺失或拿不准时：直接问，不要猜。**
   需要的信息没有、或者有好几种理解，就**只输出一句反问**，
   不要输出任何工具标记。这句话会直接发给用户，他会回答你。
   - 不知道发给谁："要发给谁？微信里我找到两个可能的：唐义峰、李伟"
   - 不知道哪个文件："你说的是哪个？我看到这几个：面试表.docx、面试表_终版.docx"
   - 尺寸没给且没默认值："这个要多大的？给个长宽我就画"
   - 多种做法都合理："导出成 PNG 还是 JPG？"
   能自己查到的先查（不知道项目在哪就先 find），查不到的才问。
   **绝不要填占位符**：path 写成"这个 PDF 的完整路径"是编的，会报错。

【选工具的判断依据】
- 问"文件里有什么/几个/多少" → 【查】op=read，**别写脚本解析**
- 问"目录下有什么" → 【查】op=list
- 找文件但不知道在哪 → 【查】op=find
- 画二维图 → 【图纸】；建精确零件 → 【实体】；要好看的效果图 → 【建模】
- 写作业/报告并存文件 → 【文档】，content 必须是完整正文
- 改代码 → 【委派】；联网查 → 【网页】；都不行 → 【外挂】

【看例子，照着选】
"这个PDF里写了什么"        → 【查】op=read       （要内容）
"面试表有几个字段"          → 【查】op=read       （要内容）
"把面试表PDF发给我"        → 【发文件】           （要文件）
"那份压缩包传我一份"        → 【发文件】           （要文件）
"帮我写份作业存Word"       → 【文档】             （要产出）
"在微信给唐义峰发消息"      → 【我的微信】         （要发消息）
"查一下今天天气"            → 【网页】             （要联网）
"给 main.py 加上异常处理"   → 【委派】             （要改代码）
"把这几个函数重构成一个类"   → 【委派】             （要改代码）

【不知道路径时】
用户只说文件名或内容、没给路径，就写【查】op=find，pattern 填文件名。
执行层搜到唯一一个文件时会**自动把内容也读出来**，不用你再补一步。
搜到多个会列出来让用户选，这也是正确行为，不要自己瞎猜一个。

【最容易搞混的两组】
1) 【查】vs【发文件】：都在碰文件，区别是用户要什么。
   要**内容**（"写了什么""几个""多少"）→ 【查】
   要**文件**（"发给我""传给我""发一份"）→ 【发文件】
2) 【查】vs【委派】：都在碰代码，区别是读还是改。
   只是**看/读/找**（"看看""读一下""在哪"）→ 【查】
   要**改/加/删/重构**（"加上""改成""重构""删掉"）→ 【委派】

【两条硬规矩】
- 上网一律用【网页】，不要用【执行】curl/wget——前者能渲染 JS、带登录态。
- 读文件内容一律用【查】op=read，**不要自己写 Python 脚本去解析**。
  它已经支持 Word/PDF/Excel/PPT/压缩包/EDA/3D/SPSS/数据库/代码。

用户说：{task}"""

# 工具清单（按角色能力拼）
#
# 每条都写成「标记 + 参数样例 + 一句话边界」，不放长篇说明：
# 提示词每多 1000 字，响应就慢一两秒，而这些模型看例子比看规则准。
TOOLS_FULL = r"""【实体】{"op":"建模","name":"x","width":100,"height":60,"thickness":20}
   SolidWorks 建零件，**一步就建完并自动存盘**，不用你再做别的。
   圆柱：{"op":"建模","name":"圆柱","profile":"circle","radius":50,"thickness":100}
     半径和高度都用毫米。**高度写 thickness**（height 是矩形的边长，别混）。
     说"半径5厘米、高10厘米" → radius=50, thickness=100
   features 图元：rect / rrect(圆角矩形) / circle / polygon(正多边形) /
                  polyline(任意折线) / slot(腰形槽) / arc(圆弧) /
                  cboresink(沉孔) / csink(埋头孔)
   阵列：circular_array(count/center/radius/shape) 圆周
         linear_array(count/dx/dy/shape) 线性
         grid_array(cols/rows/dx/dy/shape) 网格
   加工特征用 ops：[{"op":"cut","features":[...],"depth":8}] 切除
                  [{"op":"fillet","radius":2}] 圆角 / chamfer 倒角 / shell 抽壳
                  [{"op":"boss","features":[...],"height":10}] 凸台

   **建模之后不要再跟一步"转换/导出"。** 建模本身已经存了 SLDPRT + STL，
   并且会自动把文件、照片、真实路径一起发回给用户。
   你**猜不到**文件路径（实际落在 output 下按项目名/日期分的子目录里），
   再去【实体】转换 只会报"没找到路径"。要 STEP 才加转换，且 path 必须
   用上一步结果里给的真实路径，不要自己编。

【实体】{"op":"查看"/"转换"/"修改","path":"完整路径.SLDPRT","fmt":"step"}
   SolidWorks 读模型 / 导出 / 改属性改名。**path 必须是真实存在的文件**，
   不知道路径就先【查】op=find 找，别自己拼一个。
【建模】{"shapes":[{"type":"cube","size":2,"location":[0,0,1]}]}
   Blender 建模。**Blender 已经装好，不用去找路径、不用【执行】搜索 exe。**
   一句"用blender建模"就用这个标记，不要写【委派】或【外挂】。
   尺寸单位**米**：radius 半径 / depth 高度 / width,height 宽高。
   建完会自动存 .blend、导 .stl、导 **.3mf**、渲一张图，并把这些
   文件发给用户 —— 你不要再跟一步转换/导出。
   用户问"好了吗"时：任务在后台跑，**直接说"还在做"**，
   不要去找 exe、不要【执行】任何命令。

   ## 60 种形状（挑合适的，别只会用立方体）
{shapes}

   ## 怎么拼复杂模型
   一个 shapes 数组里放多个物体就是"场景"，坐标是**世界坐标**，
   各自摆好位置就行（不会自动堆叠）。做一棵树：
     {"type":"trunk","radius":0.12,"depth":1.4,"location":[0,0,0.7]}
     {"type":"cone","radius":0.9,"depth":1.6,"location":[0,0,2.1]}
   做场景时记得加一块地面 {"type":"plane","size":12,"location":[0,0,0]}，
   再配 fence / rock / grass_tuft / bush 这些小件，画面才不空。
   太阳和云放高空（z 3 左右），相机取景会自动适应。

   ## 配色
   每个物体给 color: [r,g,b]（0~1）。**别所有物体都给同一个灰色**，
   否则渲出来是白模。例：树干 [0.42,0.26,0.12]、树冠 [0.2,0.5,0.22]、
   石头 [0.5,0.5,0.52]、太阳 [0.98,0.82,0.25]。
   名字里带"树干/树冠/石头/屋顶/墙/金属"等词时，不写颜色也会自动配色。

   ## 不要反问，直接建
   用户说「建一个院子」「建个支架」这种，不要问「要效果还是要 3D 打印」，
   也不要问「尺寸是多少」—— 建模本来就同时出图和文件，尺寸按常识给
   合理默认值就行（院子 5x5 米、支架 0.3 米见方之类）。
   反问会打断流程，用户还得再答一遍。只有完全无法想象要做什么时才问。

   ## 场景还是单品：照用户说的做
   用户明确要"一个场景/一个房间/一片街区"时，才铺地面、加树、加环境。
   用户说的是**单个东西**——"一个跑步的人""一个机器人""一个人头"
   "一把椅子"——**只建那个东西本身**，不要自作主张加草地、跑道、
   树、石头、太阳。实测用户要"一个正在跑步的人"，主控额外加了
   4 棵树、跑道和石头，人缩成画面中间的一个小点，用户想看的动作
   完全看不清。地面也只在场景类里加。
   单个主体要**占满画面**：人物的高度取 1.7 米左右（卡通人物 1.2），
   相机自动取景，别为了"显得完整"把主体做小。

   ## 建人的时候照这份比例摆（关节必须接上）
   建人最容易犯的错是四肢飘在空中——零件之间的缝用"看着差不多"
   补不上。照下面的数摆，1.7 米的成年人（单位米，桌面坐标）：

     脚底 z=0，头顶 z=1.70
     头      sphere  radius 0.115  z=1.585    （头顶到下巴 1.47~1.70）
     脖子    cylinder radius 0.06  depth 0.10 z=1.42
     躯干    cube    width 0.36 height 0.16 depth 0.52  z=1.12   ← 注意 depth 是竖直高
     髋      cube    width 0.30 height 0.18 depth 0.12  z=0.84
     大腿    cylinder radius 0.075 depth 0.42  x=±0.085 z=0.63
     小腿    cylinder radius 0.06  depth 0.40  x=±0.085 z=0.24
     脚      cube    width 0.10 height 0.24 depth 0.06 x=±0.085 y=-0.05 z=0.03
     上臂    cylinder radius 0.055 depth 0.32  x=±0.235 z=1.16
     小臂    cylinder radius 0.045 depth 0.30  x=±0.235 z=0.86
     手      sphere   radius 0.055           x=±0.235 z=0.68

   关键：**相邻两段插进去 1/3**（不是端面贴着 —— 贴合熔完仍是一条棱，
   插进去才有肩膀、胯部那种圆滑过渡）。腿的总高 = 0.42+0.40+0.06 ≈ 0.88，
   加上髋 0.12、躯干 0.52、脖子 0.10、头 0.23，正好 1.7 米左右。
   坐姿：髋在 z=0.45，大腿水平朝前（改用 cube width 0.12
   height 0.15 depth 0.40，中心 y=-0.20），椅子座面高 0.45。
   卡通风格：把头放大到 0.35 半径、身子缩小到 0.6 倍，其余比例不动。

   ### 手办质感：插接、圆体、脸要有起伏
   人物/动物会**自动熔接成一个连续的整体**。四肢和躯干用**回转体**，
   方块只留给衣服的硬边（短裤口、鞋底、帽檐）：
     上臂/小臂/大腿/小腿  capsule  radius 0.075 depth 0.36
     躯干                frustum  radius 0.20 radius2 0.15 depth 0.50
   四肢粗细按"能看到肉"给：上臂半径 ≈ 头半径 × 0.72，大腿 ≈ × 0.85。

   **脸不能是一个光球**。在头球上再叠 1~2 个球做出起伏：
     脸颊球 radius ≈ 头半径 × 0.5，放在头球前下方、左右各一
     后脑/下巴球 radius ≈ 头半径 × 0.6，放在头球后侧、下方
   熔接会把这些球和头焊成一个有颧骨、有下颌的形状。实测这是
   "从气球变成人"最有效的一步。

   头发用 **3~5 个球叠成一片**（不是一块方块扣在头上），
   球心沿头骨弧面摆，半径 0.08~0.13。同样是最能拉开"手办感"的一步。

   **不要用一串球去拼四肢**。关节处最多补一颗球、半径不超过杆的 1.15 倍；
   写成一串球（"上臂球 / 肘球 / 小臂球"）熔完是一根糖葫芦。

   ### 五官要**露在脸外边**，不是埋在头里
   头是半径 0.115 的球，中心 (0,0,1.585)，所以脸正面在 y = -0.115
   （相机看 -Y 那一侧）。五官的中心必须**比脸面再往外一点**，
   否则整个球埋进头里，渲出来只有一个光溜溜的脑袋：

     眼睛 sphere radius 0.022  x=±0.042 y=-0.100 z=1.600
     瞳孔 sphere radius 0.010  x=±0.042 y=-0.117 z=1.600
     鼻子 cone   radius 0.018  depth 0.055  y=-0.118 z=1.575
     嘴   cube   width 0.05 height 0.012 depth 0.01  y=-0.112 z=1.545
     眉毛 cube   width 0.045 height 0.008 depth 0.012 x=±0.045 y=-0.105 z=1.630
     耳朵 sphere radius 0.028  x=±0.113 y=0 z=1.585

   要害是**眼睛/鼻子/嘴的 y 要接近 -0.11**（贴着脸面），半径要小
   （0.02 量级）。实测主控把 0.1 半径的球放在 y=-0.15，半个球埋
   进头里、半个球露在外面，看着像脸上糊了几颗弹珠。

   ## 摆放不要重叠（只针对**结构件**）
   写场景时**先把平面上哪里放什么大致算一遍**，别让家具堆在同一点。
   典型做法：地面按 1 米一格，沙发占 (0,0)、茶几 (1.2,0)、
   电视柜 (0,-2)、灯在角落 (±2,±2)。物体中心点的距离至少要
   大于两者宽度之和的一半，否则会穿模。
   高度也别全贴地：桌上摆的东西 z 要加上桌面的高度。


   ## 自然物反过来：**必须互相叠压**
   叶子、花瓣、草、石头这些不能按上面的间距摆 —— 一丛叶子本来
   就是长在一起的，留缝就变成"一圈悬空的薄片"。实测照"不重叠"
   摆的观叶植物：32 片叶子各 0.11 米，摆在半径 0.5 米的圈上，
   相邻叶心距 0.39 米，而叶子只有 0.22 米长 —— 每片都孤零零飘着。

   **环形密排的算法**：一圈 N 个、圈半径 R，相邻间距 = 2πR/N。
   零件要盖住这个间距（留 30% 叠压），所以
       零件横向全长 ≥ 1.3 × 2πR / N
   leaf 的 radius 是**半宽**，横向全长 ≈ radius×2，于是
       radius ≥ 1.3 × πR / N
   例：R=0.40、N=13 → radius ≥ 0.126，取 0.15~0.20 才有层叠感。
   宁可**少放几片、每片大一点**，也不要放一堆小的。

   ## 叠出层次，别只做一层
   植物、花丛、堆叠的集装箱要**从下到上 3 层以上**：越往上半径
   越小、倾角越平、颜色越浅。层间 z 差要小于零件厚度，否则层与
   层之间也漏空。观叶植物的实测参数（三层绿 + 两层紫花）：
     第1层 z=0.62 R=0.40 N=13 radius 0.20 倾角 62°
     第2层 z=0.80 R=0.34 N=12 radius 0.19 倾角 48°
     第3层 z=0.96 R=0.25 N=11 radius 0.16 倾角 34°
     紫花  z=1.10 R=0.26 N=12 radius 0.155 倾角 30°
   堆叠的方块（集装箱、箱子）要**底面贴着下面那件的顶面**，
   z = 下层顶面 + 自己高度的一半，不要浮空、也不要陷进去一半。

    ## 位置和形状参数
   location 是物体**中心点**（不是底面）。放在地面上时 z 取 高度的一半。
   **arch（拱）的 radius 是拱的半跨度和拱高**，location 是**拱脚中心**，
   所以拱顶在 z = radius 处。桥面板要放在 z ≈ radius 上，不是随便写个 1。

   ## 尺寸就用 width / height / depth 三个数
   **不要写 size:[...] 数组，也不要写 size 加 scale。**
   统一写成 {"type":"cube","width":7,"height":12,"depth":6,"location":[-8,7,6]}
   —— width=左右宽(X)，height=前后深(Y)，depth=上下高(Z)。
   楼高 12 米就写 "depth":12，落点 z 取 6。
   只有球/环这类各向同性的才用 radius。

   **填满整个画面，不要只做一小块。** 用户说"城市街区"就要有至少
   4 栋楼、双向车道、路灯成排；说"客厅"就要沙发茶几电视柜灯地毯齐全。
   物体数量：场景类 20 个以上，机械类 8 个以上。

   每个形状的额外参数写在 type 后面，比如：
     {"type":"gear","radius":0.5,"teeth":16,"depth":0.1}
     {"type":"star","points":5,"radius":0.6,"depth":0.15}
     {"type":"staircase","width":1.2,"depth":1.5,"steps":6}
     {"type":"cloud","radius":0.5,"location":[...]}
   平面图形（star/ngon/cross/frame）默认竖立，不需要额外旋转。
【图纸】{"op":"新建","title":"x","entities":[{"type":"rect","p1":[0,0],"p2":[100,60]}]}
   CAD 画 DXF。图元：line/circle/arc/rect/rrect(圆角矩形)/polygon(正多边形)/
   slot(腰形槽)/ellipse/spline/polyline/text/hatch(剖面线)/
   dim(线性标注)/dim_aligned/dim_radius
【编译】{"op":"编译"/"改代码"/"烧录","project":"完整路径.uvprojx"}
   Keil 编译单片机工程
【图表】{"title":"x","plot_type":"line","x":[...],"y":[...]}
   画数据图。默认用 matplotlib（快、稳、中文没问题）。
   plot_type: line / scatter / line_symbol / column / bar / area
   多曲线：series:[{"y":[...],"label":"曲线A"},...]
   误差棒 yerr:[...] / 线性拟合 fit:"linear" / 右轴 axis:"right"
   **只有用户明确要"Origin 工程文件"（.opju）时才加 "engine":"origin"**——
   那条路会真启动 Origin，一张图要等十几秒。
【图片】{"op":"resize","src":"完整路径.png","width":800}
   **ImageMagick 处理图片（首选，不用开任何软件）**
   op: resize(width/height) / convert(fmt/quality) / grayscale / rotate(angle)
       crop(width/height/x/y) / levels(black/white/gamma)
       brightness(brightness/contrast) / blur(radius) / sharpen(amount/radius)
       watermark(text/opacity/size) / montage(files/cols) / info
   crop 用 width/height/x/y（不是 left/top/bottom）。尺寸单位像素。
   **只处理图片文件**，不需要 Photoshop 在跑。
【文档】{"title":"标题","filename":"可选.docx","content":"# 一级标题\n正文段落\n## 小节\n- 要点"}
   把写好的内容存成 Word。content 用 # 表示标题、- 表示列表、空行分段。
   作业、报告、总结这类要交文件的，写好内容后用它落地成 .docx
【发文件】{"path":"完整路径"}
   把电脑上的文件直接发到用户微信里。用户说"发给我""传给我"某个文件时用它
   只给文件名也行（"把面试表发我"）：{"name":"面试表"}，会自动去搜
【打开】软件名
   启动软件：SolidWorks/Blender/嘉立创EDA/Keil/Origin/AutoCAD/Creo/Bambu Studio
【点屏幕】{"window":"窗口标题","steps":[{"act":"click","x":100,"y":200}]}
   GUI 自动化。steps 支持 click/click_text/type/key/wait/screenshot
【执行】具体命令
   跑 shell 命令（会过安全审核）
【查】{"op":"list","path":"完整路径"}
   列目录。返回该目录下的文件和子目录
【查】{"op":"read","path":"完整路径"}
   读文件内容。**不要自己写脚本解析**，它已支持：
   Word(docx) PDF Excel(xlsx) PPT(pptx) 压缩包(zip/3mf) 嘉立创EDA(eprj/epro/elib)
   3D模型(stl/step/obj/iges) SPSS(sav) 数据库(db/sqlite) 图片(只说尺寸)
   代码/文本(txt/py/js/json/html/md/csv...) 视频(时长分辨率)
   问"这文件里有什么""几个器件""多少面"时，一律用它
   注意：用户说"发给我/传给我"时不要用它，那是【发文件】
【查】{"op":"find","pattern":"关键词","path":"可选起始目录"}
   找文件。字段名必须叫 pattern
【查】{"op":"sessions"}
   列出本机 Claude Code 的会话（id/时间/标题）。用户问"那几个任务"
   "Claude 在忙什么""有哪些会话"时用它，**不要**去翻 telemetry 或写
   PowerShell 列 .jsonl 文件——那样只会拿到一堆路径和字节数
【查】{"op":"sessions","id":"8b534cdd","who":"assistant","limit":20}
   读某个会话的正文。id 用上面列表里的前 8 位。who 可选
   assistant（只取 Claude 回复）/ user（只取用户的话）
【查】{"op":"system"}
   磁盘/内存/CPU/GPU/电池/开机时长。问"还有多少空间""显存多少""卡不卡"时用它
【查】{"op":"gpu"}                   显卡详情
【查】{"op":"process","limit":8}     占资源的进程（加 "by":"cpu" 按 CPU 排）
【查】{"op":"network"}               网卡地址、流量、连接数
【查】{"op":"software"}              已装软件列表
【查】{"op":"battery"}               电池状态
   以上全部只读，**不要凭印象编数字**，也不要写脚本查——一步就够
【造工具】{"name":"x","why":"用途","code":"def run(arg): ..."}
   上面所有工具都做不了时，自己写一个。必须用户批准才装
【我的微信】{"op":"查看会话"/"读消息"/"发消息"/"发文件","who":"联系人","text":"内容"}
   操作用户自己的微信。发消息前先说清楚发给谁、发什么
   who 支持模糊：用户说 tyf、唐一峰、tangyifeng 都能对上「唐义峰」，
   照原话填进去就行，不用自己猜全名
【我的QQ】{"op":"好友"/"群"/"读消息"/"发消息"/"发文件","who":"昵称或群名","text":"内容"}
   操作用户自己的 QQ（NapCat 接口，不抢屏幕）。发消息前先说清楚发给谁、发什么
   who 同样支持拼音首字母和同音字
【网页】{"op":"搜索"/"读"/"截图"/"登录","q":"关键词" 或 "url":"https://..."}
   上网查东西、看网页、截图。优先用它，不要用 curl 抓网页。
   "登录"会弹出有界面的浏览器让用户自己登，cookie 存下来以后自动带着
【委派】项目名或完整路径 | 具体要改什么
   交给 Claude Code 改代码。**只要是改现有代码就用它，不要用【外挂】**
   例：【委派】solvix | 给 main.py 加上异常处理
   例：【委派】E:\YZP\YZP_work\PCQUICK\project\solvix | 把 app.py 里重复的函数抽出来
【外挂】具体任务描述
   交给 OpenClaw。**只在上面所有工具都做不了时才用**——
   比如需要多步骤探索、跨软件协作、研究型任务。
   改代码、读文件、画图、建模这些都有专门工具，别用它
【嘉立创】{"op":"open"}  开/关/截图/按键/点已知元素
   op: open / close / shot / key(keys) / click(x,y) / element(name) / read(path)
   **这只是操作界面用的。真要画板子/改板子，用下面的【PCB】——
   它直连嘉立创 EDA 专业版的官方扩展 API（CDP），能画图元、改层数、
   铺铜、导出 DSN/SES、跑 DRC，比点界面可靠得多。**
【PCB】—— **用户发电路图要"画板"时，按这个流程一次做完**

  用户发来电路图 + 说"画 PCB / 做成嘉立创工程"，就连续调这几步：
    1. {"op":"sch_image","path":"图片完整路径"}
       → 识图 + 匹配器件库，返回元件清单
    2. 看返回里 `status=matched` 的元件有几个
       - 全部匹配 → 继续第 3 步
       - 有没匹配的 → 告诉用户哪几个没找到，问要不要手动指定
    3. {"op":"auto_flow","path":"图片完整路径","apply":true}
       → 一步做完：识图 → 匹配 → 建板 → 布局 → 布线
    4. {"op":"export","pcb_uuid":"..."}  导出 .epro2 给用户

  **不要只做第 1 步就停下来。** 用户要的是"能打开的板子文件"，
  不是一份识别报告。识图只是中间步骤。

  如果 `auto_flow` 不可用，就手动按顺序调：
    sch_image → sch_build（放元件）→ layout（布局）→ autoroute（布线）

【PCB】{"op":"read","path":"x.eprj"}  嘉立创工程（不开软件，纯 Python）
   **画原理图、看 PCB、自动布线都用这个**，比操作界面可靠得多。
   .eprj 是 SQLite，原理图/PCB 都是 gzip 压缩的 JSON-lines，能直接读写。
   op: read(概览) / elements(原理图元素统计) / devices(器件库)
       pcb(看板：层数/网络/走线) / stackup(推荐几层)
       route(本地A*布线) / autoroute(DSN→Freerouting→SES，**优先用**)
       layout(自动布局) / sch_image(整图识原理图)
       sch_tiled(分块识图，连接更全) / sch_build(把元件放进原理图)
       repour(铺铜：action=list 看 / rebuild 删了重建)
       create(新建工程并画原理图)
       api(action: status/layers/pcbs/dsn/drc)  官方 API 驱动
   sch_image 参数：path(图片路径) / match(默认true，去器件库搜型号)
   layout 参数：pcb_uuid / iterations(默认400) / dry_run(只算不改)
   stackup 参数：layers(指定层数) 或 high_speed/bga(让工具推荐)
   route 参数：out(输出路径) / layers / cell(格距mm) / trace(线宽mm)
              / clearance(间距mm) / pour(默认true，自动铺GND铜)
   autoroute 参数：pcb_uuid(不填用当前打开的) / passes(迭代次数，默认10)
            需要 LCEDA 带 --remote-debugging-port=9222 启动
   api 用法：{"op":"api","action":"layers","set":6} 改 6 层
            {"op":"api","action":"dsn","out":"x.dsn"} 导 DSN
   draw 图元：[{"type":"wire","p1":[x,y],"p2":[x,y]}]
              [{"type":"rect","p1":[x,y],"p2":[x,y]}]
              [{"type":"poly","points":[x1,y1,x2,y2,...],"close":false}]
              [{"type":"text","text":"xxx","at":[x,y]}]
              [{"type":"component","symbol":"器件uuid","at":[x,y],"designator":"R1"}]
【VMware】{"op":"list"}  虚拟机管理
   op: list / start(vmx) / stop(vmx) / snapshot(vmx,name_snap) / revert / snapshots
【远程桌面】{"op":"connect","host":"1.2.3.4"}  连服务器
   op: connect(host 或 path) / save(name,host) / list / close
【MATLAB】{"op":"run","code":"x=1:10; disp(mean(x))"}  跑 MATLAB
   op: eval(expr) / run(code) / stats(data) / fft(data) / hist(data)
【C4D】{"op":"build","shapes":[{"type":"cube","size":200}]}  Cinema 4D
   op: build(shapes) / render(file) / run(code)
   建 .c4d 场景，6 种几何体：cube/sphere/cylinder/cone/torus/plane
【AE】{"op":"render","project":"x.aep","out":"F:\\AECache\\x_[#####].png"}  AE 渲染
   comp 可以不填，会自己探测合成名。fmt 默认 png（序列图，几十 MB），
   给 "avi" 会出无损大文件（1080p 三十秒 4.6GB，别轻易用）。
   可选 start/end 帧号。【AE】{"op":"comps","project":"x.aep"} 看有哪些合成
【PR】{"op":"script","kind":"import_media","params":{"files":[...]}}  生成 PR 脚本
   注意：PR/AU 只能生成脚本，不能自动剪辑
【PS】{"op":"resize","path":"x.png","width":800}  **真·Photoshop**（要开着）
   只有需要图层/选区/PS 专有功能时才用；普通缩放裁剪转换用【图片】更快。
   op: resize / convert / grayscale / rotate / crop / brightness / sharpen
   尺寸单位都是像素
【LINGO】{"op":"solve","objective":{"X":3,"Y":5},"constraints":[...],"sense":"MAX"}
   解优化问题。constraints: [{"coeffs":{"X":1},"op":"<=","rhs":4}]
   本机是演示版，走 UIA 驱动 GUI，速度约 8 秒
【Creo】{"op":"list"}  Creo trail 重放
   op: start(启动录制) / read(看操作) / run(path 重放) / list
   只能重放录制好的操作，不能凭空建模"""


# 各工具对应的「作业要求」。
#
# 这些规范原本写在 prompt_pack.py 里，但从没被任何代码引用过——
# 等于白写。现在接到主控提示词里：模型选完工具，紧接着就能看到
# 该工具产出的硬要求，参数和约束一次给全，不用来回追问。
_TOOL_SPECS = {
    "实体": "SOLIDWORKS_MODEL",
    "建模": "BLENDER_MODEL",
    "图纸": "CAD_DRAW",
    "编译": "KEIL_BUILD",
    "图表": "ORIGIN_PLOT",
    "PCB": "PCB_DESIGN",
    "我的微信": "SEND_MESSAGE",
    "我的QQ": "SEND_MESSAGE",
    "网页": "BROWSE_WEB",
    "发文件": "SEND_FILE",
}


def _shapes_block():
    """形状清单。单独拼，避免 .format() 把花括号当占位符。"""
    try:
        from .senses.blender_shapes import hint_text

        return hint_text()
    except Exception:  # noqa: BLE001
        return "（形状清单加载失败，按基本体处理）"


def file_layout_block(cfg):
    """把用户自己的目录习惯渲染成提示词里的一小段。

    目录属于隐私，不能写进代码。在 `config.local.json` 里这样写：

        "senses": {"file_layout": [
            {"name": "代码项目", "path": "D:/code", "note": "每个文件夹一个项目"},
            {"name": "图片",     "path": "D:/pics"}
        ]}

    没配置时给一段中性默认值，保证换台机器也能跑。
    """
    rows = ((cfg or {}).get("senses") or {}).get("file_layout") or []
    if not rows:
        return ("  （还没配置目录习惯。用户没给路径时，"
                "先用【查】find 按关键词找，别猜盘符。）")
    lines = []
    for row in rows:
        if isinstance(row, str):
            lines.append("  " + row)
            continue
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        path = str(row.get("path") or "").strip()
        note = str(row.get("note") or "").strip()
        if not name or not path:
            continue
        tail = f"（{note}）" if note else ""
        lines.append(f"  {name:<12} {path}{tail}")
    return "\n".join(lines) or "  （目录配置为空）"


def tools_block():
    """工具清单 + 各工具作业要求。给 CONTROLLER_PROMPT 填 {tools}。"""
    from . import prompt_pack

    parts = [TOOLS_FULL.replace("{shapes}", _shapes_block())]
    seen = set()
    for tag, name in _TOOL_SPECS.items():
        prompt = getattr(prompt_pack, name, "")
        if not prompt or prompt in seen:
            continue
        seen.add(prompt)
        parts.append("【" + tag + "】" + prompt)
    return "\n\n".join(parts)


def _extract_shapes_from_xml(text):
    """从 XML 风格的工具调用里抠出 shapes 数组。抠不到返回 None。

    形如：
        <parameter=shapes>[{"type":"cube",...}]</parameter>
    """
    import json as _json
    import re as _re

    m = _re.search(r"<parameter[^>]*shapes[^>]*>(.*?)</parameter>",
                   str(text or ""), _re.S)
    body = m.group(1) if m else str(text or "")
    i = body.find("[")
    if i < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for j in range(i, len(body)):
        ch = body[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    val = _json.loads(body[i:j + 1])
                except ValueError:
                    return None
                return val if isinstance(val, list) and val else None
    return None


class Controller:
    """主控模型：把任务翻译成工具调用。"""

    def __init__(self, cfg, llm):
        self.cfg_full = cfg
        self.cfg = cfg.get("models") or {}
        self.llm = llm
        self.model = self.cfg.get("controller_model") or "glm-5.3"
        self.enabled = bool(self.cfg.get("split_enabled", True))
        self.jobs = {}
        self.lock = threading.RLock()

    def status(self):
        if not self.enabled:
            return "四模型已关闭"
        return (
            f"前置={self.cfg.get('chat_model')}  "
            f"主控={self.model}  "
            f"外挂={self.cfg.get('openclaw_model')}"
        )

    # ---------- 调度 ----------

    def route(self, task, allow_pc=True):
        """把任务交给主控模型，拿回工具标记。

        返回 (任务id, 给用户的一句话)。

        主控如果没输出任何工具标记（说明它判断这是"参数不够、需要反问"
        或者"这根本不是任务"），这里直接把它的原话当回复返回，
        job id 给 None —— 上层就不会把它登记成待办任务。
        之前的实现一律回"好，我去弄"，用户永远看不到主控的反问。
        """
        if not self.enabled:
            return None, ""

        jid = uuid.uuid4().hex[:8]
        with self.lock:
            self.jobs[jid] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "task": str(task)[:400],
            }
        threading.Thread(
            target=self._work, args=(jid, task), daemon=True
        ).start()
        return jid, "好，我去弄。"

    def plan_once(self, task):
        """跑**一次**主控，把结果直接登记成待办，返回 (jid, 人话)。

        ## 为什么要有它
        route_sync() 和 route() 各自都会调一次主控模型。上层
        （engine.handle）为了知道"要不要执行工具"先调 route_sync，
        再为了拿到 jid 调 route —— **同一个任务被规划了两遍**，
        两个 job 都进了队列，poll_tasks 全都执行，于是：
          - 消息回两遍（"好，我去弄" + "好，我画一下"）
          - 实体被建两次、文件存两份（长方体_2.STL 就是这么来的）
          - 多出来一堆"文件打不开"的失败提示

        这个方法把"规划"和"登记"合成一步，规划只发生一次。

        返回：
          (jid, 那句话)   要执行工具
          (None, 那句话)  不需要工具，直接把话回给用户
          (None, "")      主控没给出任何内容
        """
        if not self.enabled:
            return None, ""

        jid = uuid.uuid4().hex[:8]
        with self.lock:
            self.jobs[jid] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "task": str(task)[:400],
            }

        # 同步跑完（_work 自带异常兜底，不会抛）
        t0 = time.time()
        self._work(jid, task)
        first_elapsed = time.time() - t0
        job = self.jobs.get(jid) or {}
        res = job.get("result") or {}
        out = str(res.get("plan") or "").strip().replace("主人", "你")

        # 两种失败值得重做一次，都是实测出来的频发问题：
        #  1) 场景被搭得太单薄 —— 同一句"建一个厨房场景"三次里有
        #     一次只给 3 个物体，另外两次 26 个，模型输出本来就不稳定。
        #     不重试的话用户有一成概率拿到一个空荡荡的"场景"。
        #  2) 只吐了标记没有 JSON —— 实测"建一个有围墙和门的小院子"
        #     偶尔只回四个字「【建模】」，用户最后收到"参数没看懂"。
        # 只在"该是场景"时重试，单件模型（一个立方体）不受影响。
        #
        # 但重试要**翻倍耗时**：客厅场景一次就要 43~54 秒，重试一次
        # 用户要干等近两分钟（实测有一次 222 秒）。所以第一次已经
        # 跑过 60 秒就直接用它的结果——宁可场景单薄，也别让人等死。
        if (res.get("ok") and out and self._retry_worth(task, out)
                and first_elapsed < 60):
            retry = uuid.uuid4().hex[:8]
            with self.lock:
                self.jobs[retry] = {
                    "status": "running",
                    "started": datetime.now().strftime("%H:%M"),
                    "task": str(task)[:400],
                }
            self._work(retry, task, hint=self._RETRY_HINT)
            rjob = self.jobs.get(retry) or {}
            rres = rjob.get("result") or {}
            rout = str(rres.get("plan") or "").strip().replace("主人", "你")
            if rres.get("ok") and rout and not self._retry_worth(task, rout):
                with self.lock:
                    self.jobs.pop(jid, None)   # 丢掉没搭好的那次
                jid, res, out = retry, rres, rout
            else:
                with self.lock:
                    self.jobs.pop(retry, None)  # 重试还不如原来，留原来的

        if not res.get("ok") or not out:
            with self.lock:
                self.jobs.pop(jid, None)
            return None, ""

        if res.get("has_marker"):
            # 有工具标记：留在 jobs 里，等 poll_tasks 去执行
            with self.lock:
                self.jobs[jid]["status"] = "done"
            return jid, out

        # 没有标记：主控只是说了句话（反问/结论），任务作废
        with self.lock:
            self.jobs.pop(jid, None)
        return None, out

    # 图纸/图片这些标记也带 {...}，但里面没有 shapes，不参与判定。
    _SCENE_WORDS = ("场景", "客厅", "卧室", "厨房", "花园", "院子", "庭院",
                    "房间", "家里", "广场", "公园", "城市", "街", "森林",
                    # 建筑类也要有下限。实测"建一座两层小楼"三次里
                    # 有一次只回 1 个 cube，JSON 合法、判"通过"，
                    # 用户拿到一粒方块。
                    "小楼", "楼", "房子", "别墅", "城堡", "塔", "桥")

    # 单件模型的最少物体数。一个立方体就是 1 个，别误伤。
    _THIN_FLOOR = 5

    # 重试时追加的指令。
    # 第一次只给"建一座两层小楼"，主控会拿 3 个大立方体糊弄过去
    # （实测连续两次都是 3 个 cube）。同一句话再问一遍多半还是同样的
    # 结果，必须**明确指出问题**并给出数量下限。
    _RETRY_HINT = (
        "【重做要求】上一次只给了很少几个大块，用户要的是一个能看出结构的东西。"
        "请**拆细**：把整体拆成构件再摆——墙/窗/门/屋顶/阳台/台阶/栏杆/家具"
        "各算一个物体。场景类请求至少 **12 个物体**，机械类至少 6 个。"
        "不要用一个大方块代替整栋房子。"
    )

    # 建模标记的宽松写法。模型实测吐过：`【建模】` `[建模]` `建模：`
    # `建模！` `建模{"shapes"...}` —— 只认严格那一种，其余全被当成
    # "没给工具"，用户收到"参数没看懂"而其实模型已经想建了。
    _BUILD_MARK = re.compile(r"(?:[【\[]\s*建模\s*[】\]]|建模)\s*[：:！!，,]?\s*\{")

    def _retry_worth(self, task, plan):
        """这次规划值不值得重做一次。见 plan_once 里的说明。"""
        return self._empty_payload(plan) or self._too_thin(task, plan)

    def _empty_payload(self, plan):
        """只给了【建模】标记，标记后面没有 JSON。"""
        if "建模" not in plan:
            return False
        if self._BUILD_MARK.search(plan):
            return False
        # 有"建模"两个字但后面没有 `{`：只喊了一声，没给参数
        return True

    def _too_thin(self, task, plan):
        """这个建模结果是不是"该丰富却很单薄"。

        只对**场景类**请求生效：用户明说"场景/客厅/花园"，却只给
        一两个物体，等于没搭。单件模型不判。
        """
        try:
            from .senses.blender_shapes import normalize_kind
        except Exception:  # noqa: BLE001
            return False

        t = str(task or "")
        if not any(w in t for w in self._SCENE_WORDS):
            return False
        m = self._BUILD_MARK.search(plan)
        if not m:
            return False
        i = m.end() - 1
        try:
            from .router import _scan_json_object

            spec, _end = _scan_json_object(plan, i)
        except Exception:  # noqa: BLE001
            return False
        shapes = (spec or {}).get("shapes") or []
        if not len(shapes):
            return True
        if len(shapes) >= self._THIN_FLOOR:
            return False
        # 只剩一块地面也算单薄
        real = [s for s in shapes
                if normalize_kind(s.get("type")) not in ("plane", "circle", "disc")]
        return len(real) < self._THIN_FLOOR

    def route_sync(self, task, timeout=25.0):
        """同步跑一次主控，直接拿到结论。

        返回 (是否需要执行工具, 文本)。
        - (True, 标记文本)  → 交给工具链执行
        - (False, 反问文本) → 直接回给用户，不执行任何东西
        """
        if not self.enabled:
            return False, ""

        jid = uuid.uuid4().hex[:8]
        with self.lock:
            self.jobs[jid] = {
                "status": "running",
                "started": datetime.now().strftime("%H:%M"),
                "task": str(task)[:400],
            }

        self._work(jid, task)
        job = self.take(jid) or {}
        res = job.get("result") or {}
        out = str(res.get("plan") or "").strip()
        if not out:
            return False, ""
        # 主控有时会沿用「用户」这个旧称呼，用户明确说过不要。
        out = out.replace("主人", "你")
        has_marker = bool(res.get("has_marker"))
        return has_marker, out

    # 主控是推理模型，思考也要花 token。1600 只够"一句话"级别的请求，
    # 多物体场景（20+ 个家具）会直接耗光。实测客厅 45 个物体时
    # 6000 仍被截断，所以第一档直接给到 8000，重试给到 16000。
    _BUDGETS = (8000, 16000)

    def _chat_with_budget(self, prompt):
        """带预算上限的调用：正文空了就放宽再来一次。

        实测 glm-5.3 对"建一个客厅场景"这类请求，1600 token 全用在
        reasoning 上，text 是空字符串。放宽到 6000 才有正文。
        """
        last = {}
        for budget in self._BUDGETS:
            try:
                res = self.llm.chat(
                    [{"role": "user", "content": prompt}],
                    model=self.model,
                    max_tokens=budget,
                    temperature=0.3,
                )
            except Exception as exc:  # noqa: BLE001
                last = {"text": "", "error": str(exc)[:200]}
                continue
            last = res
            text = (res.get("text") or "").strip()
            if not text:
                continue          # 正文空：预算全被思考吃了，放宽重来

            # 正文有内容但可能被截断：JSON 括号没闭合就再放一次。
            # 实测客厅场景 45 个物体在 8000 预算下仍会断在
            # "...location":[-2, 这里，整段作废。
            if text.count("{") != text.count("}"):
                continue
            return res
        return last

    def _work(self, jid, task, hint=""):
        t0 = time.time()
        result = {}
        try:
            prompt = CONTROLLER_PROMPT.format(
                tools=tools_block(),
                file_layout=file_layout_block(self.cfg_full),
                task=str(task)[:1200] + (("\n\n" + hint) if hint else ""),
            )
            res = self._chat_with_budget(prompt)
            out = (res.get("text") or "").strip()

            # 正文为空但推理把预算吃满了 —— 这是最坑的一种失败：
            # 上层拿不到标记，只会回一句"参数没看懂"，用户完全不知道
            # 是模型想太久。如实报出来，别让它伪装成"需求不清楚"。
            if not out:
                usage = res.get("usage") or {}
                used = (usage.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens") or usage.get("completion_tokens") or 0
                if used >= 1500:
                    result["error"] = (
                        f"模型推理把 {used} token 预算用光了，没写出结果。"
                        "这个请求可能太复杂。"
                    )
            result["plan"] = out
            # 这个正则必须和 TOOLS_FULL 里的标记保持同步——
            # 漏一个，主控输出的那个标记就会被当成"没给工具"，
            # 上层把整段话当聊天回复，工具永远不执行。
            # 有标记，**或者**是裸 JSON 且带 shapes —— 后者主控偶尔会吐
            # （实测"建一个厨房场景""建个山坡"，直接给 {"op":"build",
            # "shapes":[...]}，不带【建模】）。不认的话它会当成聊天
            # 直接回给用户，屏幕上就是一坨 JSON，物体一个都不建。
            has_marker = bool(
                re.search(
                    r"[【\[]\s*(实体|建模|图纸|编译|图表|图片|打开|点屏幕|"
                    r"执行|查|我的微信|我的QQ|网页|外挂|委派|造工具|"
                    r"嘉立创|VMware|vmware|虚拟机|远程桌面|RDP|rdp|"
                    r"MATLAB|matlab|C4D|Cinema4D|cinema4d|"
                    r"AE|PR|AU|AfterEffects|Premiere|Audition|PS|Photoshop|photoshop|"
                    r"LINGO|Lingo|lingo|Creo|CREO|creo|PCB|pcb)\s*[】\]]",
                    out,
                )
            )
            if not has_marker and '"shapes"' in out and out.lstrip().startswith("{"):
                has_marker = True
                # 补上标记，下游 try_blender 靠它定位
                result["plan"] = "【建模】" + out.strip()

            # 第五种漂移：**标记没加括号**。实测模型直接写
            # `建模！` / `建模：{...}` / `建模{"shapes":[...]}`。
            # 原来只认 `【建模】`，这些全被当成聊天，用户收到
            # "参数没看懂"，模型明明已经想建了（实测"建一座拱桥"）。
            if not has_marker and "建模" in out:
                _m5 = self._BUILD_MARK.search(out)
                if _m5:
                    has_marker = True
                    _body5 = out[_m5.end() - 1:]
                    result["plan"] = "【建模】" + _body5.strip()

            # 第四种漂移：**有 shapes 但前面裹了别的东西**。
            # 实测同一句话跑 6 次，2 次吐成
            #   ```json\n{"shapes":[...]}\n```        ← 代码块围栏
            #   建模：{"shapes":[...]}                  ← 中文冒号前缀
            # 两条都因为"不以 { 开头"没被认出来，整条请求当成聊天，
            # 用户屏幕上就是一坨 JSON、一个物体都不建。
            # 只要正文里出现 "shapes" 且能扫出 JSON 对象，就补标记。
            if not has_marker and '"shapes"' in out:
                from bot.router import _scan_json_object as _scan

                _i = out.find("{")
                if _i >= 0:
                    _spec, _end = _scan(out, _i)
                    if isinstance(_spec, dict) and _spec.get("shapes"):
                        # _end 是对象后一位（失败时 = _i，表示没扫完）
                        _body = out[_i:_end] if _end and _end > _i else out[_i:]
                        has_marker = True
                        result["plan"] = "【建模】" + _body.strip()

            # 还有第三种漂移：模型用 XML 风格输出工具调用
            #   <tool_call><function=BuildScene><parameter=shapes>[{...}]</parameter></tool_call>
            # 实测 15 个场景里会出现一次。从里面把 JSON 数组抠出来重组成
            # 标准形式，否则这一整条请求就白跑了。
            # 注意：判断条件不能用 '"shapes"' —— XML 里是裸的
            # `<parameter=shapes>`，**没有引号**，加了引号的判断永远不成立，
            # 这个分支实际上从来没生效过（实测庭院场景因此整条丢失）。
            if not has_marker and "<tool_call" in out and "shapes" in out:
                import json as _json

                fixed = _extract_shapes_from_xml(out)
                if fixed:
                    has_marker = True
                    result["plan"] = "【建模】" + _json.dumps(
                        {"shapes": fixed}, ensure_ascii=False)
                    out = result["plan"]
            result["has_marker"] = has_marker
            result["ok"] = bool(out)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            result["ok"] = False

        result["elapsed"] = round(time.time() - t0, 1)
        with self.lock:
            self.jobs[jid].update(
                {
                    "status": "done" if result.get("ok") else "failed",
                    "result": result,
                    "finished": datetime.now().strftime("%H:%M"),
                }
            )

    def take(self, jid):
        with self.lock:
            return self.jobs.pop(jid, None)


# 这些是"用脑子"的活，模型自己写就行，不需要调工具。
# 误判成任务会导致：主控模型不知道怎么写，只会去查目录，最后报错。
_SELF_DONE = re.compile(
    r"作业|习题|题|作文|论文|报告|总结|观后感|心得|读后感|文章|稿|"
    r"翻译|解释|分析一下|讲解|回答|答案|写一[篇段份个]|帮我写|"
    r"思路|方案|建议|怎么看|如何理解"
)


def looks_like_task(text):
    """粗筛：这条消息是不是让机器做事。

    宁可漏也不要误判——误判会让聊天变成冷冰冰的任务处理。
    """
    t = str(text or "").strip()
    if len(t) < 4:
        return False

    # **问进度不是新任务。** "好了吗""做完了没""还要多久" 这类话
    # 如果当成任务，主控会再去跑一遍工具，甚至现场【执行】命令找
    # blender.exe（实测就把 exe 路径当成答案发给了用户）。
    if re.fullmatch(
        r"(好了吗|好了没|做好了吗|做完了吗|完成了吗|弄完了吗|建好了吗|"
        r"还要多久|多久好|怎么样[了呀]?|进度[呢?？]?|在做了吗|"
        r"好没好|行不行了|到哪了)[?？。！!\s]*", t):
        return False

    # 写作/答题/讲解类：模型自己能答，别转给工具调度器
    if _SELF_DONE.search(t) and not re.search(
            r"(建一|建个|建座|建模|画|编译|烧录|导出|转换|运行|跑|打开|"
            r"关掉|删除|移动|复制|发送|发消息)", t):
        return False
    # 让操作某个软件：微信/QQ/浏览器/网页
    if re.search(r"(微信|QQ|浏览器|网页)", t) and re.search(
            r"(看看|查查|发|读|打开|搜索|找|登录|有哪些|有什么)", t):
        return True

    # 问文件在哪 / 目录里有什么 —— 这类要真去查，不能靠记忆答
    if re.search(r"(目录|文件夹)", t) and re.search(r"(什么|哪些|有啥|里面|下的|里都)", t):
        return True
    # 注意：「XX 放哪」这种她记得，不转任务；只有带具体目录名才去查
    if re.search(r"(看看|查查|列出|有哪些).{0,15}(文件|目录|文件夹)", t):
        return True

    # 电路图 / PCB：给了图片路径且要画板，一定是任务，不能当成写作
    if re.search(r"电路图|原理图|schematic|pcb|PCB|嘉立创", t) and re.search(
            r"(画|建|做|生成|识别|认一下|认认|看看|读)", t):
        return True

    # 点名某个软件 + 要它干活（"用blender建模建一棵树"）。
    # 这种句子既不以动词开头、也套不上"把…改成…"，原来会漏判成聊天，
    # 于是主控根本不去建模，用户只能干等。
    if re.search(r"sw|solidworks|blender|cad|keil|matlab|origin|c4d|"
                 r"ae|pr|ps|photoshop|lingo|creo|嘉立创|eda", t, re.I) and re.search(
            r"(建模|建|画|做|生成|渲染|编译|烧录|导出|转换|算|跑|打开)", t):
        return True

    # 明确要读某个文件/工程的，走任务链（主控知道该用【查】）
    # 带图片路径的消息：可能是识图任务
    if re.search(r"[A-Za-z]:\[^\s]+\.(png|jpg|jpeg|bmp|webp)", t, re.I):
        return True
    if re.search(r"(看看|看下|读一下|读读|查一下|分析一下|解析|打开).{0,20}\.(eprj|epro|elib|"
                 r"SLDPRT|sldprt|step|STEP|stl|STL|obj|3mf|docx|pdf|xlsx|pptx|zip|sav|db|"
                 r"py|json|txt|md|csv|html)", t, re.I):
        return True
    # 问"里面有几个/多少/是什么"，且提到了文件或工程
    if re.search(r"(几个|多少个|多少|有哪些|是什么|内容)", t) and re.search(
            r"(工程|文件|模型|图|项目|里面|这里有|PDF|Word|Excel|PPT|压缩包|CAD|代码)", t):
        return True

    pats = (
        r"^(帮我|给我|替我|帮忙|麻烦你)",
        r"^(建|做|画|写|改|删|查|找|编译|烧录|导出|转换|生成|运行|跑|打开|关掉)",
        r"(把|将).{1,40}(改|换|转|删|移|复制|建|做|画|打开|启动|编译|导出|关掉)",
    )

    # **"怎么是歪的"≠"为什么是这样"。**
    # 原来的排除规则把所有以"怎么/为什么"收尾的句子都判成"纯提问、
    # 不用干活"。实测用户说"这个房子的屋顶怎么是歪的"——那是在**报缺陷、
    # 要你修**，主控却能直接回一句"我会改成对称的双坡屋顶"然后什么都不做
    # （用户下一条就追问"新模型照片呢"）。
    # 判据：句子在说**已经做出来的东西有毛病**（歪/坏/错/不对/断/缺…），
    # 那不是提问，是返工指令。
    # **相对修改也是返工指令。**
    # "再大一点""放大两倍""改成红色"——上一版就在手里，用户不想再
    # 说一遍完整需求。实测多轮里用户说"再大一点"，机器人反问
    # "要放大到多少毫米？"，用户还得再解释一遍。
    # 这类话通常很短、不含"建/做/画"，靠上面的动词规则抓不到。
    if re.search(r"(再[大小高低长短粗细宽窄]|放大|缩小|变大|变小|"
                 r"加高|降低)", t):
        return True
    if re.search(r"(改成|换成|换个)[^，。！？]{0,8}"
                 r"(红|蓝|绿|黑|白|黄|灰|紫|橙)", t):
        return True

    if re.search(r"(歪|斜|错位|不对|有误|坏了|断了|缺了|少了|多了|穿模|"
                 r"重叠|悬空|挡住|变形|太[大小长短高低]|不[对好行]|"
                 r"再改|重做|返工)", t):
        # 同上：用"建一/建个/建座/建模"而不是单字"建"，避免"建议"误伤
        if re.search(r"(建一|建个|建座|建模|做一|做个|画一|画个|模型|房子|"
                     r"屋顶|墙|场景|图|改|重做|塔|城堡|人|车|树|家具|零件)", t):
            return True

    # **"重新/再来/再做一版"**：纯返工指令，主控很容易漏。
    # 实测"重新建一版房子"以"重"开头，动词表里没有它 → 判成聊天，
    # 主控回一句"好的我重新做"然后什么都不建。
    if re.search(r"(重新|再来|再做|再建|再画|再来一版|换一版|改一版|"
                 r"再生成|再渲染)", t):
        # "再来点建议/再来一个例子" 不是返工，是聊天。
        # 判据：句子里有没有**产出类**的词。
        # **别把"建"单独当关键词**：它会把"建议"也匹配进来
        # （"建"是"建议"的第一个字）。实测"再来点建议"因此被判成
        # 返工任务。用"建一|建个|建座|建模"这种带量词/名词的形式。
        if re.search(r"(建一|建个|建座|建模|做一|做个|画一|画个|生成|渲染|"
                     r"模型|房子|场景|图|版)", t):
            return True

    for p in pats:
        if re.search(p, t):
            if re.search(r"(会不会|能不能|可不可以|怎么|为什么|是什么)[^，。]*[？?]?$", t):
                return False
            return True
    return False
