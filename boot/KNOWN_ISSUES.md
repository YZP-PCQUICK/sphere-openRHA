# 测试中发现的问题

> 约定：测试阶段先记录、继续往下测；全部测完再逐个解决。

---

## ✅ 已解决 1. SolidWorks：建完零件立刻 inspect/convert 报"打不开文件"

**解决日期**：2026-11-03
**原因（三层叠加）**：
1. `_open` 收到的 `app` 是 **comtypes 的 `POINTER(ISldWorks)`**
   （建模走 comtypes），拿它调 `OpenDoc6(..., errs, warns)` 会抛
   `TypeError: 'VARIANT' object cannot be interpreted as an integer`
   —— 两个 COM 桥不通用。
2. `_close`/`_connect` 用了 `win32com.client.dynamic.Dispatch`，
   它拿不到 byref VARIANT 签名，`OpenDoc6` **静默返回 None**。
3. 建一个零件会留下 **2 个未关闭的文档**
   （`测试方块_N.SLDPRT` + `work_测试方块_N.SLDPRT`），
   它们锁着文件，下一步 `OpenDoc6` 报 `err=0x200000`
   （swFileNotSaved / 文件被占用）。

**修法**：
- `_open` 里**自己拿一个干净的 `win32com.client.Dispatch`**，
  不用传进来的 comtypes 对象
- `_connect` 从 `dynamic.Dispatch` 改成 `Dispatch`
- `_open` 打开前**先扫一遍 GetDocuments，关掉同名/同路径的旧文档**
- `_close` 关完轮询 `GetDocuments` 确认真的关掉了
- 每次循环**新建 VARIANT**（原来复用导致错误码残留）

**验证**：`probe_solidworks_real` 连续三轮 27/27，建完能立刻
inspect、能导出 STEP。

---

## ✅ 已解决 2. SolidWorks：`close_all_docs()` 返回 0

**解决日期**：2026-11-03
**原因**：用 `win32com.client.GetActiveObject` —— 实测直接抛
`com_error: 操作无法使用`；而且 `GetDocuments` / `GetTitle`
有的是属性有的是方法，代码当方法调。
**修法**：改用 `Dispatch`，并且 `callable()` 判断后再调。
**验证**：现在能一次关掉全部 5 个文档。

---

## 3. `origin_plot_worker.py` 覆盖率只有 6.7%

**状态**：非缺陷（工具限制）
**说明**：该文件跑在子进程里，`sys.settrace` 采集器看不到子进程的执行。
功能是通过的（`probe_origin_real` 里 4 条断言专门验证它），
只是覆盖率统计不到。要修得让采集器支持跨进程，性价比低。

---

## 4. 主控场景测试会留下大量 `data/blender/` 作业目录

**状态**：待清理
**说明**：每次跑 `probe_controller_scenes` 都会建 15 个模型，
历史 spec 累积导致 `probe_layout_regress` 的"判成人"数量虚高。
不影响正确性，但会拖慢回归。
**候选解法**：回归跑完后清理掉测试产生的作业目录（保留产物）。

---

## ✅ 已解决 3. 显式标记直通漏了 7 个工具

**解决日期**：2026-11-03
**现象**：用户直接发 `【图片】{"op":"info","src":"x.png"}`、
`【查】{"op":"list","path":"..."}` 时，机器人永远回
"这次没处理成图片 / 这次没查到"，而功能明明是好的。

**原因**：`handle()` 里那份"显式工具指令直通"名单只列了 15 个
`try_xxx`，漏了 **`try_images` / `try_word` / `try_gui` /
`try_send_file` / `try_browser` / `try_openclaw` /
`try_wechat_desktop` / `try_qq_desktop`**。
标记没人认领 → 走到 `_strip_unhandled_markers` → 回一句"没做成"。

**修法**：补全名单，并让 `【查】` 单独走 `engine.try_file_query`。

---

## ✅ 已解决 4. "再大一点" 被反问"要放大到多少毫米？"

**解决日期**：2026-11-03
**现象**：多轮对话第 3 轮说"再大一点"，机器人反问
"这个立方体要放大到多少毫米？也可以直接说放大到现在的 1.5 倍或 2 倍。"

**原因（两处都漏）**：
1. `looks_like_task("再大一点")` 返回 False —— 句子里没有
   "建/做/画"这类动词，也不是"把X改成Y"的结构，直接判成聊天
2. 就算进了主控，`_is_defect_report` 也不认 —— 它只认"歪/坏/错"

**修法**：两处都加上**相对修改**识别：
`再大/再小/放大/缩小/变大/变小/加高/降低`、`改成{颜色}`。

---

## ✅ 已解决 5. 嘉立创启动要等 14 分钟

**解决日期**：2026-11-03
**现象**：用户说"打开嘉立创"，`open()` 阻塞了 **846 秒**。

**原因**：嘉立创 EDA 首次启动（扫描工程、加载器件库）真的要好几分钟，
而 `open()` 是同步等窗口出现。等不到就回"启动超时"。

**修法**：改成**后台启动、立刻返回**。只探 8 秒，探到就说"打开了"，
探不到就说"正在启动（首次比较慢）"——不让用户干等。
现在 4 秒返回。

---

## ⏳ 待解决 1. 用户模拟里 blender 出图时序

**状态**：非缺陷（探针问题）
**说明**：`probe_user_sim` 的 blender 那轮 `pump()` 只等了 90 秒，
图其实渲出来了（render_113），只是探针没等到。真实使用没有这个限制。

---

## ✅ 已解决 6. SolidWorks 反复崩溃（"遇到问题，需要关闭"）

**解决日期**：2026-11-03
**现象**：SolidWorks 弹崩溃报告框，COM 全程假死。

**原因（两条）**：
1. **我测试时反复 `Stop-Process -Force` 强杀它** —— 每次强杀都被
   标记成"非正常退出"，下次启动弹崩溃恢复框
2. 连续建 20+ 个零件，每次都 `NewDocument` 加载 `.prtdot` 模板
   （性能日志里 `CMD:DocOpen ".prtdot"` 反复出现），
   PrivateBytes 涨到 1.79GB、GDI 句柄 1609，资源累积

**修法**：
- 新增 `quit_app()`：走 COM 的 `ExitApp` **优雅退出**，不杀进程
- 新增 `_maybe_restart()`：连续建够 `restart_after`（默认 12）个
  零件后自动优雅重启，释放资源
- 新增 `_crash_dialog()`：连之前先探测崩溃框（2 秒超时），
  检测到就明确告诉用户"请先手动点掉那个框"，不硬跑

---

## ✅ 已解决 7. Webhook 鉴权头名称

**解决日期**：2026-11-03
**说明**：`_authorized` 用的是 `X-Bot-Token`，不是 `Authorization: Bearer`。
写测试时踩到，记录下来免得下次再猜。
**验证**：`probe_webhook_http` 真起 HTTP 服务，26/26 全过。
