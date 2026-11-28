import argparse
import io
import json
import sys
import threading

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from .config import load_config, DATA_DIR, ROOT
from .engine import ChatEngine, MemoryKeeper
from .llm import LLM
from .memory import MemoryStore
from .mood import MoodStore
from .promises import Promises
from .delegate import Delegate
from .guard import CommandGuard
from .senses import files as files_mod
from .life import LifeLog
from .stickers import StickerPack
from .router import Router, Scheduler


def build(cfg):
    # 这些根目录属于用户环境，不写死在代码里，启动时从配置取一次
    from . import archive as _archive
    from . import project_scope as _scope

    _archive.configure(cfg)
    _scope.configure(cfg)

    gw = cfg["gateway"]
    llm = LLM(gw["base_url"], gw["model"], gw.get("api_key", ""),
              gw.get("timeout", 120), gw.get("summary_model"),
              vision_model=gw.get("vision_model") or None)
    memory = MemoryStore(cfg)
    mood = MoodStore()
    life = LifeLog(cfg, llm, cfg["bot"]["name"], cfg["bot"].get("profile", ""))
    stickers = StickerPack()
    engine = ChatEngine(cfg, llm, memory, mood, life, stickers)
    keeper = MemoryKeeper(cfg, llm, memory)
    promises = Promises()

    # 感知与委派（只在配置开启时挂载）
    senses_cfg = cfg.get("senses") or {}
    delegate = None
    if senses_cfg.get("enabled"):
        guard = None
        if (cfg.get("guard") or {}).get("enabled"):
            guard = CommandGuard(cfg, root=ROOT)
        delegate = Delegate(cfg, memory, guard)
        # 每 10 分钟刷新一次电脑快照，避免每条消息都去查进程
        _cache = {"at": 0.0, "text": ""}

        def _snapshot():
            import time as _t

            if _t.time() - _cache["at"] < 600:
                return _cache["text"]
            try:
                from .senses import awareness

                _cache["text"] = awareness.snapshot(cfg)
                _cache["at"] = _t.time()
            except Exception:  # noqa: BLE001
                pass
            return _cache["text"]

        engine.pc_snapshot = _snapshot
        if (cfg.get("senses") or {}).get("file_roots"):
            engine.file_roots = files_mod.resolve_roots(cfg)

        # Blender：建模 + 渲染，产出图回传
        if (cfg.get("blender") or {}).get("enabled"):
            from .senses.blender import Blender

            blender = Blender(cfg)
            engine.blender = blender

        # SolidWorks：读模型、导出、出图（只读，不改模型）
        if (cfg.get("solidworks") or {}).get("enabled"):
            from .senses.solidworks import SolidWorks

            engine.solidworks = SolidWorks(cfg)

        # Keil：编译单片机工程（只编译，不烧录）
        if (cfg.get("keil") or {}).get("enabled"):
            from .senses.keil import Keil

            engine.keil = Keil(cfg)

        # CAD：用 ezdxf 画 DXF（不依赖 AutoCAD 的 COM）
        if (cfg.get("cad") or {}).get("enabled"):
            from .senses.cad import Cad

            engine.cad = Cad(cfg)

        # Origin：用官方 originpro 包画数据图
        if (cfg.get("origin") or {}).get("enabled"):
            from .senses.origin import Origin

            engine.origin = Origin(cfg)

        # 四模型分工：前置聊天，主控调度工具
        if (cfg.get("models") or {}).get("split_enabled", True):
            from .controller import Controller

            engine.tasker = Controller(cfg, llm)

        # OpenClaw：生态更强的外挂 Agent（只有用户能用）
        if (cfg.get("openclaw") or {}).get("enabled"):
            from .senses.openclaw import OpenClaw

            engine.openclaw = OpenClaw(cfg)

        # GUI 自动化：模拟点屏幕，驱动没有 API 的软件
        if (cfg.get("gui") or {}).get("enabled"):
            from .senses.gui import Gui

            engine.gui = Gui(cfg)

        # 无头浏览器（Playwright）
        if (cfg.get("browser") or {}).get("enabled"):
            from .senses.browser import Browser

            engine.browser = Browser(cfg)

        # 嘉立创 EDA（截图 + 坐标点击，UIA 不可用）
        if (cfg.get("lceda") or {}).get("enabled", True):
            from .senses.lceda import LcEda

            engine.lceda = LcEda(cfg)

        # VMware（vmrun CLI）
        if (cfg.get("vmware") or {}).get("enabled", True):
            from .senses.vmware import VMware

            engine.vmware = VMware(cfg)

        # 远程桌面（mstsc）
        if (cfg.get("rdp") or {}).get("enabled", True):
            from .senses.rdp import RemoteDesktop

            engine.rdp = RemoteDesktop(cfg)

        # MATLAB（matlab -batch，无界面）
        if (cfg.get("matlab") or {}).get("enabled", True):
            from .senses.matlab import Matlab

            engine.matlab = Matlab(cfg)

        # Cinema 4D（c4dpy + Commandline）
        if (cfg.get("c4d") or {}).get("enabled", True):
            from .senses.c4d import Cinema4D

            engine.c4d = Cinema4D(cfg)

        # Adobe 系（AE 渲染 / PR / AU 脚本）
        if (cfg.get("adobe") or {}).get("enabled", True):
            from .senses.adobe import Adobe

            engine.adobe = Adobe(cfg)

        # Photoshop（JSX 脚本驱动）
        if (cfg.get("photoshop") or {}).get("enabled", True):
            from .senses.photoshop import Photoshop

            engine.photoshop = Photoshop(cfg)

        # LINGO（UIA 驱动，演示版无 API）
        if (cfg.get("lingo") or {}).get("enabled", True):
            from .senses.lingo import Lingo

            engine.lingo = Lingo(cfg)

        # Creo（trail 文件重放）
        if (cfg.get("creo") or {}).get("enabled", True):
            from .senses.creo import Creo

            engine.creo = Creo(cfg)

        # 操作用户自己的微信（wechatauto-replica）
        if (cfg.get("wechat_desktop") or {}).get("enabled"):
            from .senses.wechat_desktop import WeChatDesktop

            engine.wxdesk = WeChatDesktop(cfg)

        # 操作用户自己的 QQ（NapCat OneBot）
        if (cfg.get("qq_desktop") or {}).get("enabled"):
            from .senses.qq_desktop import QQDesktop

            engine.qqdesk = QQDesktop(cfg)

        # 图片处理：ImageMagick
        if (cfg.get("images") or {}).get("enabled"):
            from .senses.images import Images

            engine.images = Images(cfg)

    router = Router(
        cfg, engine, memory, promises=promises, delegate=delegate,
        guard=guard if senses_cfg.get("enabled") else None,
    )
    if senses_cfg.get("enabled"):
        if (cfg.get("blender") or {}).get("enabled"):
            router.blender = getattr(engine, "blender", None)
        if (cfg.get("solidworks") or {}).get("enabled"):
            router.solidworks = getattr(engine, "solidworks", None)
        if (cfg.get("keil") or {}).get("enabled"):
            router.keil = getattr(engine, "keil", None)
        if (cfg.get("cad") or {}).get("enabled"):
            router.cad = getattr(engine, "cad", None)
        if (cfg.get("origin") or {}).get("enabled"):
            router.origin = getattr(engine, "origin", None)
        if (cfg.get("openclaw") or {}).get("enabled"):
            router.openclaw = getattr(engine, "openclaw", None)
        if (cfg.get("gui") or {}).get("enabled"):
            router.gui = getattr(engine, "gui", None)
        if (cfg.get("images") or {}).get("enabled"):
            router.images = getattr(engine, "images", None)
        if (cfg.get("wechat_desktop") or {}).get("enabled"):
            router.wxdesk = getattr(engine, "wxdesk", None)
        if (cfg.get("qq_desktop") or {}).get("enabled"):
            router.qqdesk = getattr(engine, "qqdesk", None)
        if (cfg.get("browser") or {}).get("enabled"):
            router.browser = getattr(engine, "browser", None)
        # 这三个是后加的：engine 上建好实例，还要转一份给 router，
        # 否则 router 的 try_* 里 self.lceda / self.vmware / self.rdp 都是 None，
        # 工具会静默不执行（done=False），模型说了等于没说。
        if (cfg.get("lceda") or {}).get("enabled", True):
            router.lceda = getattr(engine, "lceda", None)
        if (cfg.get("vmware") or {}).get("enabled", True):
            router.vmware = getattr(engine, "vmware", None)
        if (cfg.get("rdp") or {}).get("enabled", True):
            router.rdp = getattr(engine, "rdp", None)
        if (cfg.get("matlab") or {}).get("enabled", True):
            router.matlab = getattr(engine, "matlab", None)
        if (cfg.get("c4d") or {}).get("enabled", True):
            router.c4d = getattr(engine, "c4d", None)
        if (cfg.get("adobe") or {}).get("enabled", True):
            router.adobe = getattr(engine, "adobe", None)
        if (cfg.get("photoshop") or {}).get("enabled", True):
            router.photoshop = getattr(engine, "photoshop", None)
        if (cfg.get("lingo") or {}).get("enabled", True):
            router.lingo = getattr(engine, "lingo", None)
        if (cfg.get("creo") or {}).get("enabled", True):
            router.creo = getattr(engine, "creo", None)
        from .permissions import Permissions

        router.perms = Permissions(cfg)

        # 任务结果经前置模型润色成人话
        from .relay import Relay

        router.relay = Relay(cfg, llm)
    return llm, memory, router, keeper


def cmd_chat(cfg):
    llm, memory, router, _ = build(cfg)
    print(f"命令行聊天模式（Ctrl-C 退出）。当前模型：{cfg['gateway']['model']}")
    while True:
        try:
            text = input("你：").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text in ("/quit", "/exit"):
            break
        answer = router.handle(
            {
                "session_key": "cli",
                "chat_name": "命令行",
                "is_group": False,
                "sender_id": "cli_user",
                "sender_name": "你",
                "text": text,
                "mentioned": False,
            }
        )
        print(f"{cfg['bot']['name']}：{answer or '（跳过）'}\n")


def cmd_consolidate(cfg):
    _, memory, _, keeper = build(cfg)
    print(keeper.consolidate())


def _self_check(cfg, router):
    """启动自检：装配错了立刻说出来，别等用户用的时候才发现。

    只报警不阻止启动——服务带病跑着也比完全起不来强，
    但用户得在日志里一眼看见哪里不对。
    """
    warns = []

    # 1. 主控在不在（开着 split 却没有 =
    #    所有任务都进来却没人调度，表现为"她答应了但什么都不做"）
    if (cfg.get("models") or {}).get("split_enabled", True):
        if not getattr(router.engine, "tasker", None):
            warns.append("主控未装配：任务会全部落到聊天模型，工具不会被调用")

    # 2. 主控提示词必须带上各模块规范
    try:
        from .controller import tools_block

        block = tools_block()
        for needle, what in (
            ("单位统一用毫米", "SolidWorks"),
            ("图元坐标要精确", "CAD"),
            ("不做群发", "发消息"),
        ):
            if needle not in block:
                warns.append(f"主控提示词缺少{what}规范：产出质量会不稳定")
    except Exception as exc:  # noqa: BLE001
        warns.append(f"主控提示词组装失败：{type(exc).__name__}")

    # 3. 参数别名层
    try:
        from .spec import canon

        probe = canon({"filePath": "x"})
        if probe.get("path") != "x":
            warns.append("参数别名失效：模型写 filePath 之类的字段会取不到值")
    except Exception as exc:  # noqa: BLE001
        warns.append(f"参数别名模块不可用：{type(exc).__name__}")

    # 4. 待办落盘（重启后能不能接上没跑完的任务）
    try:
        from . import pending as pstore

        pstore.summary()
    except Exception as exc:  # noqa: BLE001
        warns.append(f"待办落盘不可用：{type(exc).__name__}")

    # 5. 通道
    if not getattr(router, "outbox", None):
        pass  # 由 cmd_serve 在 transport 起来后赋值，这里不判

    if warns:
        print("启动自检发现问题：")
        for w in warns:
            print("  ! " + w)
    else:
        print("启动自检通过")
    return warns


def cmd_serve(cfg):
    kind = cfg["transport"].get("type", "webhook")
    if kind == "wechatauto":
        from .transport.wechatauto import WechatTransport

        _, memory, router, keeper = build(cfg)
        Scheduler(cfg, memory, keeper).start()
        transport = WechatTransport(cfg, router)
        transport.start()
        print(f"已接入微信（wechatauto），数据目录：{DATA_DIR}")
        print(f"记忆整理时间：每天 {cfg['memory']['consolidate_at']}。Ctrl-C 退出。")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            transport.stop()
        return

    from .transport.webhook import MomentScheduler, WebhookTransport
    from .background import EpisodeKeeper, MoodTicker, Outbox, ProactiveScheduler

    llm, memory, router, keeper = build(cfg)

    # **先别等模型。** _wait_for_model 最坏要试 5 次、每次 llm.chat
    # 自身还有 120 秒超时，加起来好几分钟。而 HTTP 端口是在这之后
    # 才监听的——这段时间通道发来的消息全是 fetch failed，
    # 用户看到的就是"机器人不理我"。
    # 改成后台探测：服务立刻开始监听，模型连通与否只影响日志。
    def _probe_model():
        if _wait_for_model(llm):
            print(f"模型已连接：{cfg['gateway']['model']}")
        else:
            print("模型一直连不上，服务已启动，之后会自动重试")

    threading.Thread(target=_probe_model, daemon=True,
                     name="model-probe").start()
    scheduler = Scheduler(cfg, memory, keeper)
    scheduler.start()
    moments = MomentScheduler(cfg, router.engine, DATA_DIR / "moments")
    if (cfg["bot"].get("moments") or {}).get("enabled", True):
        moments.start()

    accounts = _accounts(cfg, router)
    outbox = Outbox()
    tasks = [scheduler, moments]
    if router.engine.mood is not None:
        ticker = MoodTicker(router.engine.mood, int(cfg["bot"].get("mood_tick_minutes", 15)))
        ticker.start()
        tasks.append(ticker)

    if router.engine.life is not None:
        # 放到后台生成，别挡住服务监听（开机时生成 20 条要几十秒）
        threading.Thread(
            target=_ensure_today_life, args=(router.engine, cfg), daemon=True, name="life-warmup"
        ).start()
    if (cfg["bot"].get("proactive") or {}).get("enabled", True):
        proactive = ProactiveScheduler(
            cfg, router.engine, memory, outbox, accounts, router.promises
        )
        proactive.start()
        tasks.append(proactive)
    episodes = EpisodeKeeper(cfg, router.engine, memory, accounts)
    episodes.start()
    tasks.append(episodes)

    transport = WebhookTransport(cfg, router, outbox)
    router.outbox = outbox
    router.accounts = accounts
    router.transport = transport
    _self_check(cfg, router)
    if router.delegate:
        router.delegate.outbox = outbox
        router.delegate.accounts = accounts
    # 定期清理产出，防止磁盘被撑满
    if (cfg.get("cleanup") or {}).get("enabled", True):
        from .cleanup import Cleaner, CleanerThread

        _cleaner = Cleaner(cfg)
        CleanerThread(
            _cleaner, int((cfg.get("cleanup") or {}).get("interval_hours", 6))
        ).start()

    if (router.blender or router.solidworks or router.keil
            or router.cad or router.origin or router.openclaw
            or router.gui or router.images):
        _start_blender_poller(router)
    host, port = transport.start()
    print(f"已启动，监听 http://{host}:{port}")
    print(f"数据目录：{DATA_DIR}")
    print(f"记忆整理时间：每天 {cfg['memory']['consolidate_at']}")
    print(f"最近 {cfg['memory'].get('recent_hours', 4)} 小时对话直接读原文，更早的用分段摘要")
    if router.engine.mood:
        print(f"当前心情：{router.engine.mood.describe()}")
    for account, person, name in accounts:
        print(f"  家人：{name} -> {account}")
    print("Ctrl-C 退出。")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        transport.stop()
        for task in tasks:
            try:
                task.stop()
            except Exception:  # noqa: BLE001
                pass


def _start_blender_poller(router):
    """每几秒看一次后台任务，完成的把结果推给对方。"""
    import time

    def loop():
        while True:
            for fn in ("poll_blender", "poll_solidworks", "poll_keil",
                       "poll_cad", "poll_origin", "poll_tasks",
                       "poll_openclaw", "poll_gui",
                       "poll_images"):
                try:
                    getattr(router, fn)()
                except Exception:  # noqa: BLE001 - 轮询线程不能死
                    pass
            time.sleep(3)

    threading.Thread(target=loop, daemon=True, name="tool-poller").start()


def _wait_for_model(llm, attempts=5, base_wait=3):
    """开机时网关可能还没起来，等它一会儿再干活。"""
    import time

    for i in range(attempts):
        try:
            llm.chat([{"role": "user", "content": "ping"}], max_tokens=8)
            return True
        except Exception as exc:  # noqa: BLE001
            wait = base_wait * (i + 1)
            print(f"模型还没就绪（{str(exc)[:60]}），{wait} 秒后重试 {i+1}/{attempts}")
            time.sleep(wait)
    return False


def _ensure_today_life(engine, cfg):
    """今天没生成就生成，生成过就跳过。开机时模型可能还没起来，会重试。"""
    life = engine.life
    today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
    data = life._load()
    if today in data and data[today].get("events"):
        return data[today]
    for attempt in range(3):
        try:
            return life.for_today()
        except Exception as exc:  # noqa: BLE001
            print(f"生成生活片段失败（{str(exc)[:60]}），第 {attempt+1} 次")
            import time
            time.sleep(5 * (attempt + 1))
    return None


def _accounts(cfg, router):
    """[(机器人账号, 平台原始 ID, 显示名)]，来自已登录的 state 文件和身份映射。"""
    rows = []
    seen = set()
    profiles = cfg["bot"].get("profiles") or {}
    identities = cfg["bot"].get("identities") or {}
    # 微信ID -> 统一身份键
    by_wechat = {
        e["wechat"]: k for k, e in identities.items() if e.get("wechat")
    }
    for rel in cfg["bot"].get("owner_state_files") or []:
        try:
            data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        account, person = data.get("accountId"), data.get("userId")
        if not account or not person or person in seen:
            continue
        seen.add(person)
        unified = by_wechat.get(person, person)
        name = (profiles.get(unified) or {}).get("name") or person
        rows.append((account, person, name))
    return rows


def main():
    parser = argparse.ArgumentParser(description="微信 DeepSeek 机器人")
    parser.add_argument("command", choices=["serve", "chat", "consolidate"], nargs="?", default="serve")
    args = parser.parse_args()
    cfg = load_config()
    {"serve": cmd_serve, "chat": cmd_chat, "consolidate": cmd_consolidate}[args.command](cfg)


if __name__ == "__main__":
    main()
