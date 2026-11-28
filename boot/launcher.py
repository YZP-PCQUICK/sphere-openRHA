"""One-shot launcher: bring up every service the bot needs.

Idempotent - anything already listening is left alone, so it is safe to run
both at logon and by hand.
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ILINK = ROOT / "channels" / "ilink"
GATEWAY_BAT = Path(r"D:\software\application\workbuddy2api-hub-v1.7.24\wb-proxy\start-wb-proxy.bat")
LOG_DIR = ROOT / "data" / "logs"

PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
# node 写绝对路径，别依赖 PATH：
# 开机自启时环境变量可能还没完全就绪，PATH 里找不到 node 就会静默起不来，
# 表现是"开机后机器人一句话都不回"，很难查。
_NODE_CANDIDATES = (
    Path(r"F:\software\node\node.exe"),
    Path(r"C:\Program Files\nodejs\node.exe"),
    Path(r"C:\Program Files (x86)\nodejs\node.exe"),
)
NODE = next((str(p) for p in _NODE_CANDIDATES if p.is_file()), "node")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with open(LOG_DIR / "launcher.log", "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def port_open(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


def wait_for(port, timeout=60, label=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(2)
    log(f"等待 {label or port} 超时")
    return False


def spawn(cmd, cwd, name, env=None):
    out = open(LOG_DIR / f"{name}.log", "a", encoding="utf-8")
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=out,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=full_env,
        creationflags=NO_WINDOW,
    )
    log(f"已启动 {name}")


def gateway_alive():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8788/health", timeout=5) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def ensure_gateway():
    if gateway_alive():
        log("网关已在运行，跳过")
        return
    if not GATEWAY_BAT.exists():
        log(f"找不到网关启动脚本：{GATEWAY_BAT}")
        return
    # Direct pythonw call, bypassing cmd.exe: cmd.exe creates a console window
    # that flashes on screen at logon.
    _pyw = GATEWAY_BAT.parent / "python" / "pythonw.exe"
    _venv_pyw = GATEWAY_BAT.parent / ".venv" / "Scripts" / "pythonw.exe"
    _script = GATEWAY_BAT.parent / "wb_proxy.py"
    _launcher = None
    if _script.exists():
        if _pyw.exists():
            _launcher = [str(_pyw), str(_script), "--port", "8788"]
        elif _venv_pyw.exists():
            _launcher = [str(_venv_pyw), str(_script), "--port", "8788"]
    if _launcher:
        spawn(_launcher, GATEWAY_BAT.parent, "gateway", env={"WB_NO_LOG_VIEWER": "1"})
    else:
        # Last resort: no pythonw found. Do not spawn cmd.exe (it flashes a console).
        # Try the launcher bat through VBS-free hidden path or log and give up.
        _sys_pyw = Path(sys.executable).parent / "pythonw.exe"
        if _sys_pyw.exists():
            spawn([str(_sys_pyw), str(GATEWAY_BAT)], GATEWAY_BAT.parent, "gateway",
                  env={"WB_NO_LOG_VIEWER": "1"})
        else:
            log("找不到 pythonw，跳过网关启动（避免弹窗）")
    wait_for(8788, timeout=90, label="WorkBuddy 网关")


def bot_server_alive():
    try:
        with urllib.request.urlopen("http://127.0.0.1:9101/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8")).get("ok") is True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def server_process_ids():
    # **必须排除查询者自己。** 这条 PowerShell 的命令行里也含有
    # "bot.main" 和 "serve" 两个词，Where-Object 会把自己也算进去，
    # 于是看守认为"还有一个进程在跑"，白等宽限再杀一次。
    # 更糟的是它去杀那个 PID 时可能杀到无关进程。
    script = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -like '*bot.main*serve*' "
        "-and $_.CommandLine -notlike '*Get-CimInstance*' "
        "-and $_.ProcessId -ne $PID } | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split() if x.isdigit()]


_last_spawn_at = 0.0


def ensure_bot_server():
    global _last_spawn_at

    if bot_server_alive():
        log("机器人服务已在运行，跳过")
        return

    # **健康检查失败 ≠ 卡死。** 开机或刚启动时它要加载模型、
    # 生成当天生活片段（20 条要几十秒），这段时间 /health 是打不通的。
    # 原来只探一次就判死、把好端端的进程杀掉，表现为"服务莫名其妙没了"，
    # 用户那头就是"机器人不理我"。
    # 现在只要进程还在，就再宽限 90 秒看看。
    alive_pids = server_process_ids()
    # 只有**刚启动没多久**的进程才值得宽限。
    # 服务已经跑了一阵子却突然不健康，多半是真卡住，直接重启更快；
    # 而 taskkill 之后残留的僵尸 PID 也不算数——它不是"正在启动"。
    starting_up = (time.time() - _last_spawn_at) < 120
    if alive_pids and starting_up:
        log(f"健康检查没通，但进程 {alive_pids} 还在，先给它 15 秒")
        # **宽限期里只探健康，不要再查进程列表。**
        # server_process_ids() 每次都要起一个 PowerShell，1~2 秒，
        # 循环里反复调会把机器拖慢，健康检查反而更容易超时——
        # 然后被判"30 秒仍未就绪"再杀一次，陷入死循环。
        deadline = time.time() + 15
        while time.time() < deadline:
            if bot_server_alive():
                log("服务已就绪，不重启")
                return
            time.sleep(1)
        log("15 秒仍未就绪，判定为真卡死，重启")

    # 到这里：要么真卡死，要么进程已经没了。清干净再起，避免端口占用
    #
    # 注意：taskkill 返回 ≠ 进程已消失。Windows 上要过一两秒它才真正退出，
    # 这段时间 server_process_ids() 还能查到它。不显式等干净的话，
    # 下面 spawn 出来的新进程还没起好，看守下一轮又会看到一个"活着但不健康"
    # 的旧 PID，白等 90 秒宽限再杀一次 —— 实测就这样把恢复拖到 106 秒。
    stale = server_process_ids()
    for pid in stale:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                timeout=10,
                creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if stale:
        log(f"清理了卡死的机器人进程：{stale}")
        # 等它们真消失，别让残留 PID 干扰下一轮判断
        for _ in range(20):
            if not server_process_ids():
                break
            time.sleep(0.5)
    exe = PYTHONW if PYTHONW.exists() else PYTHON
    _last_spawn_at = time.time()
    spawn([str(exe), "-m", "bot.main", "serve"], ROOT, "bot-server")
    # 等**健康检查通过**，不是等端口被占。
    # 端口被一个正在退出的旧进程占着时，wait_for 会立刻返回 True，
    # 看守以为起来了，下一轮又发现不健康 —— 白折腾一轮。
    deadline = time.time() + 90
    while time.time() < deadline:
        if bot_server_alive():
            log("机器人服务已就绪")
            return
        time.sleep(2)
    log("机器人服务没起来，看 data/logs/bot-server.log")


def channel_pids(state_name):
    """Return PIDs of node processes running channel.mjs for this state file."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
        "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []

    pids = []
    for line in out.splitlines():
        if "channel.mjs" not in line:
            continue
        pid, _, cmd = line.partition("|")
        # state2.jsons are told apart by the state file name in the command line,
        # which node inherits through ILINK_STATE only in the environment - so we
        # also compare against a marker we pass on the command line instead.
        marker = f"--state={state_name}"
        if marker in cmd:
            pids.append(int(pid))
    return pids


def restart_channel(state_name):
    """关掉指定通道并重新启动。

    ## 为什么要这个

    `kill_stale_channels()` 只杀「没有 --state 参数」的旧版进程。
    正常情况下通道一直在跑，改了 channel.mjs 的代码之后没有
    任何办法让它重新加载——只能手动去任务管理器杀进程。

    这个函数补上：按 state 文件名找到进程，杀掉，再启动。

    返回 True 表示重启成功。
    """
    pids = channel_pids(state_name)
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True, timeout=30,
                creationflags=NO_WINDOW,
            )
            log(f"停了通道 {state_name}（pid {pid}）")
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"停 {pid} 失败：{exc}")
    if pids:
        time.sleep(4)
    return ensure_channel(ILINK / state_name)


def kill_stale_channels():
    """Older channel processes (started before --state existed) hold the poll."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
        "Where-Object { $_.CommandLine -like '*channel.mjs*' -and $_.CommandLine -notlike '*--state=*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=NO_WINDOW,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return
    if out:
        log(f"清理了旧版通道进程：{out}")


def ensure_channel(state_file):
    if not state_file.exists():
        log(f"{state_file.name} 不存在，跳过这个机器人")
        return
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except ValueError:
        log(f"{state_file.name} 内容损坏，跳过")
        return
    if not data.get("token"):
        log(f"{state_file.name} 里没有 token，跳过")
        return

    name = f"channel-{state_file.stem}"
    if channel_pids(state_file.name):
        log(f"{name} 已在运行，跳过")
        return

    log_path = state_file.stem.replace("state", "login")
    bot_cfg = _bot_tuning()
    spawn(
        [NODE, "channel.mjs", f"--state={state_file.name}"],
        ILINK,
        name,
        env={"ILINK_STATE": state_file.name, **bot_cfg},
    )
    time.sleep(3)


# **服务重启告警默认关闭。**
#
# 用户明确要求："如果服务断开了重新拉起，不要在电脑和邮箱提醒我，
# 自己拉起就行了。"
#
# 所以默认只写日志、静默自愈。想看告警的话在 config.json 里加：
#     "launcher": {"alert": true}
# 或者设环境变量 LAUNCHER_ALERT=1。
_ALERT_ON = None


def _alert_enabled():
    global _ALERT_ON
    if _ALERT_ON is not None:
        return _ALERT_ON
    on = False
    try:
        if os.environ.get("LAUNCHER_ALERT") == "1":
            on = True
        else:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            on = bool((cfg.get("launcher") or {}).get("alert"))
    except Exception:  # noqa: BLE001
        on = False
    _ALERT_ON = on
    return on


def _notify_email(subject, body):
    """发一封告警邮件（**默认不调用**，见 `_alert`）。"""
    try:
        smtp_path = ROOT / "data" / "smtp.json"
        if not smtp_path.is_file():
            return False
        d = json.loads(smtp_path.read_text(encoding="utf-8"))
        if not (d.get("host") and d.get("user") and d.get("to")):
            return False
        payload = json.dumps({
            "host": d.get("host"),
            "port": int(d.get("port") or 465),
            "ssl": d.get("ssl", True) is not False,
            "user": d.get("user"),
            "password": d.get("password") or "",
            "to": d.get("to"),
            "subject": str(subject)[:120],
            "body": str(body)[:4000],
            "link": "",
            "image": "",
        }, ensure_ascii=False)
        script = ROOT / "channels" / "ilink" / "send_mail.py"
        if not script.is_file():
            return False
        env = dict(os.environ)
        env["MAIL_PAYLOAD"] = payload
        p = subprocess.run(
            [str(PYTHON), str(script)], env=env,
            capture_output=True, text=True, timeout=60,
            creationflags=NO_WINDOW,
            encoding="utf-8", errors="replace",
            cwd=str(script.parent),
        )
        ok = p.returncode == 0
        log("告警邮件%s：%s" % ("已发送" if ok else "发送失败",
                             (p.stderr or p.stdout or "")[:150]))
        return ok
    except Exception as exc:  # noqa: BLE001
        log("告警邮件异常：%s: %s" % (type(exc).__name__, str(exc)[:150]))
        return False


def _alert(title, body):
    """告警（桌面气泡 + 邮件）。**默认关闭，只写日志。**

    用户明确说过不要提醒，所以这里先看开关。关着的时候只记一行
    日志，方便事后查，但不打扰人。
    """
    log("[告警] %s：%s" % (title, str(body)[:200]))
    if not _alert_enabled():
        return
    try:
        notify(title, body)
    except Exception:  # noqa: BLE001
        pass
    _notify_email(title, body)


def notify(title, body):
    """桌面托盘气泡提醒。服务掉线时告诉用户一声。

    为什么要弹：服务默默消失时，用户只看到"机器人不理我"，
    根本不知道是本机程序停了。弹一下至少他知道该找谁。
    用的是气球提示（几秒自动消失），不是模态窗口——
    会一直挡在屏幕上的弹窗比不提醒还烦。
    """
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$n = New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon = [System.Drawing.SystemIcons]::Warning;"
        "$n.Visible = $true;"
        "$n.ShowBalloonTip(10000, 'TITLE', 'BODY', "
        "[System.Windows.Forms.ToolTipIcon]::Warning);"
        "Start-Sleep -Seconds 11; $n.Dispose()"
    ).replace("TITLE", str(title).replace("'", "''")).replace(
        "BODY", str(body).replace("'", "''"))
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _bot_tuning():
    """把 config.json 里的节奏参数传给 node 通道。"""
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        bot = cfg.get("bot") or {}
    except (OSError, ValueError):
        return {}
    env = {}
    if "typing_scale" in bot:
        env["TYPING_SCALE"] = str(bot["typing_scale"])
    if "merge_wait_ms" in bot:
        env["MERGE_WAIT_MS"] = str(bot["merge_wait_ms"])
    return env


def watch(interval=10):
    """常驻看守：服务掉一个就补一个。

    ## 为什么需要
    服务会无声无息地消失（被误判卡死、崩了、重启系统后没自启），
    而用户唯一的感受是"机器人不理我了"，却不知道为什么。
    实测就有一次：21:00 判死重启，之后 31 分钟没有任何进程在跑，
    微信那头一直显示"调用机器人失败"，没人发现。

    这里每 60 秒摸一次，缺什么补什么，日志里留痕。
    """
    import time

    log("=== 看守模式启动（每 %d 秒检查）===" % interval)
    was_down = {"gateway": False, "server": False}
    # 连续拉起失败次数。到 3 次就发邮件喊人（见下面注释）。
    _fail_streak = 0
    # **看守自己的心跳。** 实测有一次看守进程整个没了（重启/崩溃），
    # 之后没人重启服务、也没人弹气泡——用户只看到"微信不理我"，
    # 一整夜都不知道。这里每轮写一次时间戳，启动时如果发现上次
    # 心跳已经超过 5 分钟，说明上一任看守是异常死的，发邮件说明。
    _hb_path = LOG_DIR / "watch_heartbeat.txt"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if _hb_path.is_file():
            _prev = _hb_path.read_text(encoding="utf-8").strip()
            _age = time.time() - float(_prev or 0)
            if _age > 300:
                # 只记日志，不打扰用户（用户明确要求静默自愈）
                log("看守进程上次在 %.0f 分钟前停止响应，现已重新接管"
                    % (_age / 60.0))
    except Exception:  # noqa: BLE001
        pass

    while True:
        try:
            try:
                _hb_path.write_text(str(time.time()), encoding="utf-8")
            except OSError:
                pass
            # 网关
            if not gateway_alive():
                if not was_down["gateway"]:
                    log("网关掉了，重新拉起")
                    was_down["gateway"] = True
                ensure_gateway()
            else:
                was_down["gateway"] = False

            # 机器人服务
            if not bot_server_alive():
                if not was_down["server"]:
                    log("机器人服务掉了，重新拉起")
                    was_down["server"] = True
                ensure_bot_server()
                _fail_streak += 1
                # 连续失败只记日志——**静默重试，不弹窗不发邮件**。
                # 用户明确说过："服务断开了重新拉起，不要在电脑和邮箱
                # 提醒我，自己拉起就行了。"
                if _fail_streak in (3, 10, 30):
                    log("机器人服务已连续 %d 次拉起失败，继续重试"
                        "（详见 data/logs/launcher.log）" % _fail_streak)
            else:
                was_down["server"] = False
                if _fail_streak:
                    log("机器人服务恢复正常（之前连续失败 %d 次）"
                        % _fail_streak)
                _fail_streak = 0

            # 通道
            for state in ("state.json", "state2.json"):
                if not channel_pids(state):
                    log(f"通道 {state} 没了，重新拉起")
                    ensure_channel(ILINK / state)
        except Exception as exc:  # noqa: BLE001 - 看守线程不能死
            log(f"看守异常：{type(exc).__name__}: {str(exc)[:150]}")

        time.sleep(interval)


def main():
    import sys

    if "--watch" in sys.argv:
        watch()
        return

    log("=== 启动检查 ===")
    ensure_gateway()
    ensure_bot_server()
    kill_stale_channels()
    ensure_channel(ILINK / "state.json")
    ensure_channel(ILINK / "state2.json")
    log("=== 完成 ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - launcher must never crash silently
        log(f"启动失败：{exc}")
        raise
