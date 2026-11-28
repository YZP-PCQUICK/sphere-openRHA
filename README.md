# sphere-openRHA

> 一个住在微信里的桌面自动化助手。发一条消息，它能在你的电脑上建模、画 CAD、
> 编译单片机、跑 MATLAB、操作 SolidWorks、查文件、控制软件。
>
> A desktop automation assistant that lives in WeChat. Send one message and it can
> build 3D models, draw CAD, compile firmware, run MATLAB, drive SolidWorks,
> search files, and control desktop software on your machine.

---

## 目录 / Table of Contents

- [项目简介 / Introduction](#项目简介--introduction)
- [核心特性 / Features](#核心特性--features)
- [工作原理 / How It Works](#工作原理--how-it-works)
- [环境要求 / Requirements](#环境要求--requirements)
- [安装部署 / Installation](#安装部署--installation)
- [配置说明 / Configuration](#配置说明--configuration)
- [使用方式 / Usage](#使用方式--usage)
- [支持的软件 / Supported Software](#支持的软件--supported-software)
- [项目结构 / Project Structure](#项目结构--project-structure)
- [安全设计 / Security](#安全设计--security)
- [常见问题 / FAQ](#常见问题--faq)
- [许可证 / License](#许可证--license)

---

## 项目简介 / Introduction

**中文**

sphere-openRHA 是一个把大语言模型接到个人电脑上的自动化框架，通过微信作为交互入口。
它的目标不是"聊天"，而是**让模型真的把活干完**：你说"帮我建一个房子"，它调 Blender
出模型和渲染图；你说"这根轴按图纸做出来"，它读工程图、生成三维模型、导出 STL。

与传统"AI 助手"的区别在于：它有**真实的执行能力**和**明确的安全边界**——
能做危险操作的账号才有权限，删文件走回收站，shell 命令有三层审核。

**English**

sphere-openRHA is an automation framework that connects large language models to
your personal computer, using WeChat as the interface. Its goal is not conversation
but **actually getting work done**: say "build me a house" and it drives Blender to
produce a model and render; say "make this shaft from the drawing" and it reads the
engineering drawing, generates a 3D model, and exports STL.

Unlike typical "AI assistants", it has **real execution capability** with **explicit
safety boundaries** — only authorized accounts can trigger dangerous operations,
deletions go to the recycle bin, and shell commands pass through three layers of review.

---

## 核心特性 / Features

| 特性 | 说明 |
|---|---|
| **微信即入口** | 不用装 App，直接用微信聊天框下达任务 |
| **27 个工具处理器** | 建模、CAD、PCB、单片机、统计、文档、图像、系统控制 |
| **工程图 → 3D 模型** | 发一张零件图纸，直接出可加工的 STL/3MF |
| **双层记忆** | 短期原文 + 长期摘要，按重要度衰减，按账号隔离 |
| **人格与情绪** | 情绪状态机渐变而非突变，两套人设可独立配置 |
| **三层安全审核** | 硬规则 → cc-safety-net → 快照回滚 |
| **静默自愈** | 服务掉了自动拉起，不打扰用户 |
| **配置外置** | 隐私信息与代码完全分离，仓库可公开 |

| Feature | Description |
|---|---|
| **WeChat as the entry point** | No app to install — issue tasks from a chat window |
| **27 tool handlers** | Modeling, CAD, PCB, firmware, statistics, documents, images, system control |
| **Drawing → 3D model** | Send an engineering drawing, get a machinable STL/3MF back |
| **Two-layer memory** | Short-term raw text + long-term summaries, salience decay, per-account isolation |
| **Persona & mood** | A gradual mood state machine; two personas configured independently |
| **Three-layer safety** | Hard rules → cc-safety-net → snapshot rollback |
| **Silent self-healing** | Services auto-restart without bothering the user |
| **Externalized config** | Private data fully separated from code; the repo stays publishable |

---

## 工作原理 / How It Works

### 中文

```
       微信消息
          │
          ▼
  微信通道 (Node)          收消息 / 发消息 / 扫码登录
          │  HTTP POST /message
          ▼
  机器人服务 (Python)
          │
          ├─ Router       白名单？群聊@？限流？睡觉？
          │
          ├─ 正则粗筛     「这是不是个任务？」
          │     命中 ↓
          ├─ 主控模型     决定用哪个工具、填什么参数
          │
          ├─ 工具处理器   Blender / SolidWorks / Keil / MATLAB / CAD...
          │
          └─ 输出闸门     剥掉所有工具标记，绝不让用户看到 JSON
          │
          ▼
      结果回到微信
```

**为什么分成 Python + Node 两层**：微信协议需要 WebSocket 长连接和特定握手，
Node 生态已有成熟实现；而桌面自动化（COM / UI 自动化）在 Python 上更顺手。
两层之间只用本地 HTTP 通信。

**为什么用"正则粗筛 + 主控模型"两级判断**：每条闲聊都跑大模型太慢太贵；
只用正则又理解不了复杂意图。先用廉价正则筛，命中才交给主控模型。

### English

```
       WeChat message
          │
          ▼
  WeChat channel (Node)    receive / send / QR login
          │  HTTP POST /message
          ▼
  Bot service (Python)
          │
          ├─ Router        whitelist? group @? rate limit? asleep?
          │
          ├─ Regex sieve   "is this a task?"
          │     hit ↓
          ├─ Controller    decide which tool, fill which params
          │
          ├─ Tool handlers Blender / SolidWorks / Keil / MATLAB / CAD...
          │
          └─ Output gate   strip every tool marker; users never see raw JSON
          │
          ▼
      Result back to WeChat
```

**Why two layers (Python + Node)**: the WeChat protocol needs a WebSocket long
connection and a specific handshake, which is mature in the Node ecosystem;
desktop automation (COM / UI automation) is far easier in Python. The two layers
communicate only over local HTTP.

**Why "regex sieve + controller model"**: running an LLM on every chat line is slow
and costly; regex alone can't understand intent. A cheap regex filter runs first,
and only hits go to the controller.

---

## 环境要求 / Requirements

### 中文

- **操作系统**：Windows 10 / 11（桌面自动化依赖 COM 和 Windows UI 自动化）
- **Python**：3.10 及以上（开发时使用 3.12）
- **Node.js**：18 及以上（微信通道）
- **模型网关**：任意 OpenAI 兼容接口

### English

- **OS**: Windows 10 / 11 (desktop automation relies on COM and Windows UI Automation)
- **Python**: 3.10+ (developed on 3.12)
- **Node.js**: 18+ (WeChat channel)
- **Model gateway**: any OpenAI-compatible endpoint

---

## 安装部署 / Installation

### 1. 获取代码 / Clone

```bash
git clone https://github.com/YZP-PCQUICK/sphere-openRHA.git
cd sphere-openRHA
```

### 2. 创建虚拟环境 / Create a virtual environment

```bash
python -m venv .venv
.venv\Scripts\activate
```

macOS / Linux：

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. 安装依赖 / Install dependencies

```bash
pip install -r requirements.txt
```

如果要用浏览器自动化，再装一次内核 / For browser automation, install the engine:

```bash
playwright install chromium
```

### 4. 配置 / Configure

```bash
copy config.example.json config.json            # Windows
cp config.example.json config.json              # macOS / Linux
```

再复制一份本地隐私配置 / Then copy the private local config:

```bash
copy config.local.example.json config.local.json
```

编辑 `config.local.json`，填入你自己的账号、目录等信息（该文件已被 git 忽略）。

Edit `config.local.json` and fill in your accounts and paths (it is git-ignored).

**最少要改的 / Minimum edits**:

| 文件 | 字段 | 说明 |
|---|---|---|
| `config.json` | `gateway.base_url` | 你的模型网关地址 |
| `config.json` | `gateway.model` | 聊天模型名 |
| `config.json` | `models.controller_model` | 主控模型名 |
| `config.local.json` | `senses.file_roots` | 允许机器人读写的目录 |

### 5. 微信通道 / WeChat channel

```bash
cd channels/ilink
npm install
```

首次登录会生成二维码，用微信扫码即可。登录凭据保存在 `channels/ilink/state.json`
（已被 git 忽略）。

The first run prints a QR code — scan it with WeChat. Credentials are stored in
`channels/ilink/state.json` (git-ignored).

### 6. 启动 / Start

```bash
python -m bot.main serve
```

一键启动全部服务（含看守模式）/ Start everything including the watchdog:

```bash
python boot/launcher.py --watch
```

---

## 配置说明 / Configuration

配置分两份，**按 key 深合并，本地优先**：

Configuration is split in two files, **deep-merged by key, local wins**:

| 文件 File | 内容 Contents | 是否入库 Committed |
|---|---|---|
| `config.json` | 模型名、超时、开关等公开配置 | ✅ 是 |
| `config.local.json` | 真实姓名、账号、个人目录 | ❌ 否（git 忽略） |

### 本地配置示例 / Private config example

```json
{
  "bot": {
    "identities": {
      "father": { "name": "张三", "wechat": "oXXXX@im.wechat" }
    },
    "allowed_users": ["oXXXX@im.wechat"]
  },
  "senses": {
    "file_roots": ["D:/Documents"],
    "file_layout": [
      {"name": "代码项目", "path": "D:/code", "note": "每个文件夹一个项目"}
    ]
  }
}
```

也可以用环境变量指向别处 / Or point it elsewhere with an env var:

```bash
set BOT_CONFIG_LOCAL=D:\secure\my-config.json
```

### 密钥 / Secrets

密钥**不要写进任何 json**，用环境变量：

Never put secrets in JSON — use environment variables:

```bash
set WORKBUDDY_API_KEY=your-key-here
```

---

## 使用方式 / Usage

### 中文

直接在微信里说人话就行：

```
帮我建一座带花园的两层小楼
把这张图纸做成三维模型          （附图片）
这个房子的屋顶歪了，重做一版
帮我查一下 D 盘还剩多少空间
把刚才那个模型转成 STEP
```

也可以显式指定工具（绕过模型判断，更快更准）：

```
【查】{"op":"system"}
【查】{"op":"read","path":"D:/报告.docx"}
【实体】{"op":"建模","name":"支架","width":100,"height":60,"thickness":20}
```

### English

Just talk naturally in WeChat:

```
Build me a two-story house with a garden
Turn this drawing into a 3D model       (attach an image)
The roof is crooked, redo it
How much space is left on drive D?
Convert that model to STEP
```

Or name the tool explicitly (skips model routing — faster and more accurate):

```
【查】{"op":"system"}
【查】{"op":"read","path":"D:/report.docx"}
```

> 工具标记是中文的，因为模型和用户都是中文环境。见 `bot/controller.py` 的
> `TOOLS_FULL` 里有完整清单。
>
> Tool markers are in Chinese since both the model and the user work in Chinese.
> The full list lives in `TOOLS_FULL` in `bot/controller.py`.

---

## 支持的软件 / Supported Software

| 软件 Software | 接口 Interface | 能力 Capability |
|---|---|---|
| **Blender** | CLI `--background --python` | 三维建模、渲染、导出 |
| **SolidWorks** | COM | 建模、导 STEP/STL、读质量属性 |
| **嘉立创 EDA Pro** | 官方扩展 API + CDP | PCB 设计、布线、铺铜、DRC |
| **Keil MDK** | CLI | 编译、烧录 |
| **MATLAB** | CLI `-batch` | 数值计算 |
| **Origin** | `originpro` | 数据绘图 |
| **AutoCAD / Creo / C4D** | CLI / COM | 按需调用 |
| **Adobe PS / AE / PR** | ExtendScript | 图像与视频处理 |
| **ImageMagick / ffmpeg** | CLI | 图像、音视频 |
| **微信 / QQ 桌面版** | UI 自动化 | 发消息、发文件 |

> 除 Python 依赖外，这些**软件本身需要另外安装**，且要有合法授权。
> Besides Python packages, each application **must be installed separately**
> with a valid license.

---

## 项目结构 / Project Structure

```
sphere-openRHA/
├── bot/                     机器人 (Python)
│   ├── main.py              进程入口
│   ├── router.py            消息路由 + 工具处理器
│   ├── engine.py            对话引擎（人设 / 记忆 / 工具循环）
│   ├── controller.py        主控模型（决定用哪个工具）
│   ├── llm.py               模型客户端
│   ├── memory.py            双层记忆
│   ├── mood.py / life.py    情绪状态机 / 生活线
│   ├── guard.py             shell 命令安全层
│   ├── config.py            配置加载（支持两层合并）
│   ├── archive.py           成果归档
│   └── senses/              50+ 桌面自动化模块
│       ├── solidworks.py    COM 自动化
│       ├── blender.py       CLI + 脚本生成
│       ├── blender_layout.py 几何纠偏
│       ├── lceda_api.py     嘉立创扩展 API
│       ├── cad_vision.py    工程图 → 建模参数
│       └── docs.py          67 种扩展名 / 16 个读取器
├── channels/ilink/          微信通道 (Node)
│   ├── channel.mjs          主循环
│   ├── client.mjs           协议实现
│   └── rescue.mjs           凭据失效自动救援
├── boot/                    启动器 + 测试探针
│   ├── launcher.py          服务编排 + 看守
│   ├── covmin.py            轻量覆盖率工具（标准库实现）
│   └── probe_*.py           测试探针
├── data/                    运行时数据（不入库）
├── config.json              公开配置模板
├── config.local.json        私有配置（不入库）
├── requirements.txt
└── LICENSE
```

---

## 安全设计 / Security

### 中文

**三层命令审核**

1. **硬规则**（`bot/guard.py`）——确定性正则，拦截格式化磁盘、删根目录、
   fork bomb、删注册表、强推代码等
2. **cc-safety-net**（可选）——外部规则引擎，更细的模式匹配
3. **快照回滚**——执行前打快照，失败自动还原

**权限分级**

| 账号 | 能力 |
|---|---|
| 主人账号 | 全部能力，可操作电脑 |
| 家人账号 | 只能纯聊天，任何电脑操作被拒 |

**其他措施**

- 删文件走回收站，可恢复
- 危险命令被拒时用自然语言婉拒，不暴露技术细节
- 配置文件里的 `protected_paths` 不允许被修改
- 所有密钥通过环境变量或 git-ignored 文件提供

### English

**Three layers of command review**

1. **Hard rules** (`bot/guard.py`) — deterministic regex blocking disk formatting,
   root deletion, fork bombs, registry deletion, force-push, etc.
2. **cc-safety-net** (optional) — external rule engine with finer pattern matching
3. **Snapshot rollback** — snapshot before execution, auto-restore on failure

**Permission tiers**

| Account | Capability |
|---|---|
| Owner | Full capability, may control the PC |
| Family | Chat only; every PC operation is refused |

**Other measures**

- Deletions go to the recycle bin and are recoverable
- Dangerous commands are declined in natural language without leaking internals
- Paths in `protected_paths` cannot be modified
- All secrets come from environment variables or git-ignored files

---

## 常见问题 / FAQ

**Q: 不装微信能跑吗？**
A: 能。`bot/main.py` 暴露的是本地 HTTP 接口（默认 `127.0.0.1:9101`），
任何客户端都能接。微信只是默认入口。

**Q: Can I use it without WeChat?**
Yes. `bot/main.py` exposes a local HTTP endpoint (`127.0.0.1:9101` by default)
that any client can call. WeChat is just the default front end.

**Q: 必须用 Windows 吗？**
A: 聊天、记忆、文件查询、CAD(DXF)、Excel/Word/PDF 这些跨平台都能跑。
但 SolidWorks、微信桌面自动化、UI 自动化依赖 Windows。

**Q: Is Windows required?**
Chat, memory, file search, CAD (DXF), and Office documents are cross-platform.
SolidWorks, WeChat desktop automation, and UI automation require Windows.

**Q: 模型必须用哪个？**
A: 任意 OpenAI 兼容接口都行。项目里默认的三模型分工（聊天 / 主控 / 视觉）
是为了省钱——聊天用便宜的小模型，主控用聪明的模型。只用一个模型也能跑，
把 `models.split_enabled` 设为 `false` 即可。

**Q: Which model should I use?**
Any OpenAI-compatible endpoint. The default three-model split (chat / controller /
vision) is a cost optimization. A single model works too — set
`models.split_enabled` to `false`.

**Q: 会不会误删我的文件？**
A: 删文件走回收站；危险命令有硬规则拦截；执行前打快照可回滚。
但仍建议先在测试目录试，并做好备份。

**Q: Can it delete my files by accident?**
Deletions go to the recycle bin, hard rules block dangerous commands, and
snapshots allow rollback. Still, try it in a test directory first and keep backups.

---

## 许可证 / License

本项目采用 [MIT License](LICENSE)。

This project is licensed under the [MIT License](LICENSE).

### 第三方组件 / Third-party components

本项目调用了多个开源库，各自遵循其原始许可证，详见 `requirements.txt`
和 [项目原理与依赖说明](项目原理与依赖说明.md)。

This project builds on many open-source libraries, each under its own license.
See `requirements.txt` and the dependency notes for details.

---

## 致谢 / Acknowledgements

- [Blender](https://www.blender.org/) — 开源三维创作套件
- [ezdxf](https://ezdxf.readthedocs.io/) — DXF 读写
- [Playwright](https://playwright.dev/) — 浏览器与 CDP 自动化
- [pywin32](https://github.com/mhammond/pywin32) / [comtypes](https://github.com/enthought/comtypes) — Windows COM 绑定

---

<p align="center">
  <sub>Built for real desktop automation, with safety boundaries that actually hold.</sub>
</p>
