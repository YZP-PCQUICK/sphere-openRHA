"""委派：把编码任务交给 Claude Code CLI，自己不碰文件。

安全设计：
- git 仓库：另开 worktree，不污染主分支
- 普通目录：就地 git init 后原地改，改动落在项目里、有基线可回退
- 大目录不提交基线（几十 GB 会把磁盘塞满），只初始化
- 受限 CLI 参数：--restricted（文件工具只能动 cwd 内）
- 工具白名单：只给 Read/Edit/Glob/Grep，**不给 Bash**
- 预算和轮数上限
- 绝不使用 --dangerously-skip-permissions
- 需要微信确认才执行（B 档）
"""

import json
import os
import random
import re
import subprocess
import threading
import uuid
from datetime import datetime
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 自动建基线时的体积上限，超了就退回子目录，不把几十 GB 塞进 git
_AUTO_GIT_MAX_FILES = 4000
_AUTO_GIT_MAX_BYTES = 150 * 1024 * 1024

# 标记：这个 .git 是机器人自己建的，下次继续原地干活
_AUTO_MARKER = "pcquick-auto-init"

_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__",
    "dist", "build", ".next", ".idea", ".vscode", ".pytest_cache",
}

_IGNORE_DEFAULTS = (
    ".venv/", "venv/", "env/", "node_modules/", "__pycache__/",
    "*.pyc", ".pytest_cache/", ".mypy_cache/",
    "dist/", "build/", "target/", "out/", ".next/",
    ".idea/", ".vscode/", ".DS_Store", "Thumbs.db",
    "*.log", "*.tmp", "*.bak", "*.zip", "*.7z", "*.rar",
    "*.mp4", "*.mkv", "*.avi", "*.iso", "*.img",
    "*.pth", "*.onnx", "*.pt", "*.ckpt", "*.safetensors",
)


def _scan_budget(root, max_files, max_bytes):
    """快速估算目录规模。超预算立刻返回，不遍历整棵树。"""
    total = count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
            count += 1
            if count > max_files or total > max_bytes:
                return total, count, True
    return total, count, False


class DelegationError(Exception):
    pass


def find_cli():
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Claude-3p" / "claude-code"
    if not base.exists():
        return None
    for candidate in sorted(base.glob("*/*/claude.exe"), reverse=True):
        if candidate.is_file():
            return candidate
    return None


def _run(cmd, cwd, timeout=300, env_extra=None):
    env = None
    if env_extra:
        env = os.environ.copy()
        env.update(env_extra)
    try:
        out = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        return out.returncode, out.stdout or "", out.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", "任务超时"
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)[:200]


class Delegate:
    """管理待确认和正在执行的任务。"""

    def __init__(self, cfg, memory=None, guard=None):
        self.cfg = cfg.get("senses") or {}
        self.memory = memory
        self.guard = guard
        self.pending = {}      # id -> {task, project, at}
        self.running = {}      # id -> {status, result}
        self.lock = threading.RLock()
        self._load_pending()

    # ---------- 项目白名单 ----------

    def projects(self):
        """允许委派的项目目录。git 仓库和非 git 目录都支持。"""
        raw = self.cfg.get("delegate_projects") or []
        out = []
        for item in raw:
            p = Path(str(item)).expanduser()
            if p.exists() and p.is_dir():
                out.append(p)
        return out

    def project_root(self):
        """新建项目应该放在哪。

        **取 delegate_projects 的第一个**（它存在的话）。
        原来是"取层级最浅的那个"，于是 project/ 永远赢过
        project/robot/，新代码全散到 project/ 根上。用户明确要求
        "默认写在 project\\robot 下面写"，所以改成显式的第一个——
        列表顺序由用户决定，代码别自作主张。

        第一个不存在时退回"最浅的那个"，保持旧行为不炸。
        """
        raw = self.cfg.get("delegate_projects") or []
        cands = [Path(str(x)).expanduser() for x in raw]
        cands = [p for p in cands if p.exists() and p.is_dir()]
        if not cands:
            return None
        # 把第一个配的当默认根；它没建就顺手建出来（用户就是要写那儿）
        first = Path(str(raw[0])).expanduser()
        if not first.exists():
            try:
                first.mkdir(parents=True)
                return first
            except OSError:
                pass
        if first.exists() and first.is_dir():
            return first
        return sorted(cands, key=lambda p: len(p.parts))[0]

    def ensure_project(self, name):
        """按名字拿到项目目录，不存在就新建。返回 (路径, 是否新建, 说明)。"""
        name = str(name or "").strip()
        if not name:
            return None, False, "没给项目名"
        # 名字里不许带路径分隔符，防止跑出根目录
        if any(ch in name for ch in "/\\:*?\"<>|") or name in (".", ".."):
            return None, False, f"项目名不合法：{name}"

        for p in self.projects():
            if p.name.lower() == name.lower():
                return p, False, "已存在"

        root = self.project_root()
        if not root:
            return None, False, "没有可用的项目根目录"
        target = root / name
        if target.exists():
            return target, False, "已存在"
        try:
            target.mkdir(parents=True)
        except OSError as exc:
            return None, False, f"建不了：{exc}"
        return target, True, "新建"

    def is_git(self, project):
        return (Path(project) / ".git").exists()

    def is_auto_git(self, project):
        """.git 是不是机器人自己建的。"""
        marker = Path(project) / ".git" / _AUTO_MARKER
        return marker.exists()

    def _ensure_git(self, project):
        """让普通目录变成 git 仓库，并在体积可承受时打一个基线提交。

        返回 (ok, note)。体积过大就返回 False，调用方退回隔离子目录。
        """
        total, count, over = _scan_budget(project, _AUTO_GIT_MAX_FILES, _AUTO_GIT_MAX_BYTES)
        if over:
            mb = total / (1024 * 1024)
            return False, f"目录太大（约 {mb:.0f} MB / {count}+ 文件），不建基线"

        code, _o, err = _run(["git", "init", "-q"], project, timeout=60)
        if code != 0:
            return False, f"git init 失败：{err[:80]}"

        # 标记来源，下次知道这是自己建的
        try:
            (project / ".git" / _AUTO_MARKER).write_text("created by bot", encoding="utf-8")
        except OSError:
            pass

        # 补一份 .gitignore，别把虚拟环境/依赖/大文件吸进来
        ignore = project / ".gitignore"
        if not ignore.exists():
            try:
                ignore.write_text("\n".join(_IGNORE_DEFAULTS) + "\n", encoding="utf-8")
            except OSError:
                pass

        _run(["git", "add", "-A"], project, timeout=120)
        code, _o, err = _run(
            [
                "git", "-c", "user.name=bot", "-c", "user.email=bot@local",
                "commit", "-q", "-m", "机器人接手前的基线",
            ],
            project,
            timeout=120,
        )
        if code != 0:
            # 空仓库（没有文件）也算成功，只是没有基线可回退
            return True, "仓库已初始化（空目录，无基线）"
        return True, f"已建 git 基线（{count} 个文件）"

    # ---------- 待确认 ----------

    # 待确认的委派要落盘。只放内存的话，机器人重启一次（看守每 10 秒
    # 都会检查）用户回一句"确认"就找不到任务了，表现是"说了确认没反应"。

    def _load_pending(self):
        try:
            from . import pending as pstore

            for tid, item in pstore.table("delegate").items():
                if isinstance(item, dict) and item.get("project"):
                    self.pending[tid] = item
        except Exception:  # noqa: BLE001
            pass

    def _save(self, tid, item=None):
        try:
            from . import pending as pstore

            if item is None:
                pstore.drop("delegate", tid)
            else:
                pstore.put("delegate", tid, item)
        except Exception:  # noqa: BLE001
            pass

    def propose(self, task, project_path):
        """登记一个待确认的委派请求。"""
        tid = uuid.uuid4().hex[:8]
        item = {
            "task": str(task)[:500],
            "project": str(project_path),
            "at": datetime.now().strftime("%H:%M"),
        }
        with self.lock:
            self.pending[tid] = item
        self._save(tid, item)
        return tid

    def take_pending(self, tid=None):
        with self.lock:
            if tid and tid in self.pending:
                item = self.pending.pop(tid)
                self._save(tid, None)
                return item
            if self.pending:
                key = next(iter(self.pending))
                item = self.pending.pop(key)
                self._save(key, None)
                return item
        return None

    def list_pending(self):
        with self.lock:
            return dict(self.pending)

    # ---------- 执行 ----------

    def execute(self, tid):
        """真正调用 Claude Code。返回 (ok, message)。"""
        item = self.take_pending(tid)
        if not item:
            return False, "没有待确认的任务"
        project = Path(item["project"])
        if not project.exists():
            return False, "项目目录不存在"

        cli = find_cli()
        if not cli:
            return False, "找不到 Claude Code CLI"

        worktree, mode = self._make_worktree(project)
        if not worktree:
            return False, f"无法创建隔离工作区（{mode}）"

        # 记下改动前的状态，验收时只算这次改动
        base_ref = self._head_of(worktree)

        with self.lock:
            self.running[tid] = {"status": "running", "started": item["at"]}

        def work():
            ok, out = self._invoke(cli, worktree, item["task"])
            # 做完了自己验一遍，别嘴上说完成
            verified, proof = (False, "")
            files = []
            if ok:
                verified, proof = self._verify(worktree, item["task"], base_ref)
                files = self._changed_files(worktree, base_ref)
                # 原地改的项目：把这次的成果提交掉，下次的基线才是干净的，
                # 不然上次没提交的文件会被当成这次的改动。
                if verified and worktree == project:
                    self._commit_result(worktree, item["task"])
            with self.lock:
                self.running[tid] = {
                    "status": "done" if ok else "failed",
                    "verified": verified,
                    "proof": proof,
                    "files": files,
                    "result": out,
                    "finished": datetime.now().strftime("%H:%M"),
                    "worktree": str(worktree),
                    "mode": mode,
                }
            self._notify(tid, ok, out, worktree, verified, proof, files)

        threading.Thread(target=work, daemon=True).start()
        # 起手那句也让她自己说，不用写死的模板
        started = "行，我去看看" if worktree == project else "行，我去弄一下"
        return True, started

    def _head_of(self, path):
        """当前 HEAD，验收时用来区分「本来就有的改动」和「这次改的」。"""
        code, out, _err = _run(["git", "rev-parse", "HEAD"], Path(path), timeout=15)
        return out.strip() if code == 0 else ""

    def match_project(self, text):
        """匹配项目名。支持全名、部分名、以及"现在的 project"这类说法。"""
        raw = str(text or "").strip()
        if not raw:
            return None
        low = raw.lower()
        projects = self.projects()

        # 1. 全名精确匹配
        for p in projects:
            if p.name.lower() == low:
                return p
        # 2. 目录名包含
        for p in projects:
            if p.name.lower() in low or low in p.name.lower():
                return p
        # 3. 父目录名（"project" 能匹配到 PCQUICK/project 下的项目）
        for p in projects:
            if p.parent.name.lower() and p.parent.name.lower() in low:
                return p
        # 4. 只有一个项目时，怎么说都指向它
        if len(projects) == 1:
            return projects[0]
        return None

    def project_for(self, text):
        """给这次委派分配一个项目目录。**永远返回一个可用的路径。**

        原来匹配不到就 `return None`，`propose_delegation` 直接放弃，
        用户说"帮我写个爬虫"会什么都没发生。现在：
          1. 先按名字匹配已有项目
          2. 匹配不到就在默认根（project/robot）下新建一个目录，
             目录名取这次要干的事，避开非法字符
        这样"写代码"永远有地方落，不用用户先交代放哪。
        """
        hit = self.match_project(text)
        if hit:
            return hit
        # 用任务描述起一个目录名：去掉标点和多余空白，限长
        raw = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", str(text or "")).strip()
        raw = re.sub(r"\s+", "_", raw)[:24].strip("._")
        name = raw or "scratch"
        # 名字可能正好撞上已有项目（match_project 没认出来是因为路径没建）
        target = self.project_root()
        if not target:
            return None
        cand = target / name
        if cand.exists():
            return cand
        try:
            cand.mkdir(parents=True)
            return cand
        except OSError:
            return None

    def _make_worktree(self, project):
        """隔离工作区。

        - 已经是 git 仓库：另开 worktree，不碰原目录
        - 普通目录：先 git init（体积允许时建基线），然后**原地**改
        - 目录过大或 init 失败：退回隔离子目录
        """
        stamp = datetime.now().strftime("%m%d-%H%M%S")
        if self.is_git(project):
            # 机器人自己建的仓库：继续原地改，成果直接可见
            if self.is_auto_git(project):
                return project, "auto-git（原地）"
            target = project.parent / f"{project.name}-delegate-{stamp}"
            branch = f"delegate-{stamp}"
            code, _out, _err = _run(
                ["git", "worktree", "add", "-b", branch, str(target), "HEAD"], project, timeout=60
            )
            if code != 0 or not target.exists():
                return None, "worktree"
            return target, branch

        # 非 git：尝试就地建仓，改动直接落在项目里
        ok, note = self._ensure_git(project)
        if ok:
            return project, note

        # 建不了仓（太大 / 失败）：退回子目录，至少不污染原目录
        target = project / f"_delegate_{stamp}"
        try:
            target.mkdir(parents=True, exist_ok=False)
        except OSError:
            return None, "mkdir"
        return target, f"subdir（{note}）"

    def _wrap_task(self, task):
        """给委派的任务套上工作要求。

        原来直接把用户的话扔给 Claude Code，它不知道隔离目录的限制、
        也不知道做完要报什么，产出很不稳定。
        """
        try:
            from .prompt_pack import DELEGATE_TASK, UNIVERSAL

            return (
                f"{DELEGATE_TASK}\n\n{UNIVERSAL}\n\n"
                f"【具体任务】\n{task}"
            )
        except Exception:  # noqa: BLE001
            return task

    def _invoke(self, cli, worktree, task, fresh_session=False):
        """受限调用。

        权限说明：
        - --restricted：文件工具只能操作 cwd（即隔离目录）内的文件
        - acceptEdits：允许在隔离目录里改文件，但仅限 Edit 类工具
        - 工具白名单不含 Bash：没有 shell，就不存在 rm/mv 这类破坏操作
        - 所有改动都在隔离目录，原项目不受影响
        """
        cmd = [
            str(cli),
            "-p", self._wrap_task(task),
            "--output-format", "json",
            "--restricted",
            "--permission-mode", "acceptEdits",
            "--tools", "Read,Edit,Write,Glob,Grep",
            "--disallowedTools", "Bash,WebFetch,WebSearch,NotebookEdit",
            "--max-turns", "40",
            "--max-budget-usd", str(self.cfg.get("max_budget_usd", 2)),
        ]
        code, out, err = _run(
            cmd,
            worktree,
            timeout=int(self.cfg.get("timeout_s", 600)),
            env_extra=self._cli_env(),
        )
        if code != 0:
            return False, (err or out or "执行失败")[:500]
        try:
            data = json.loads(out)
            if data.get("terminal_reason") == "api_error":
                return False, "Claude Code 连不上模型服务（API 配置问题）"
            result = str(data.get("result") or "")[:600]
            cost = data.get("total_cost_usd")
            if cost:
                result += f"\n（花费 ${cost:.2f}）"
            return True, result or "执行完成，但没有输出"
        except ValueError:
            return True, out[:600]

    def _cli_env(self):
        """让 Claude Code 走本地网关，而不是官方 API。

        密钥从配置读（不落进提示词、不进日志）。
        """
        base = self.cfg.get("cli_base_url") or "http://127.0.0.1:8788"
        key = self.cfg.get("cli_api_key") or ""
        if not key:
            try:
                import json as _j

                settings = Path(
                    r"D:\software\application\workbuddy2api-hub-v1.7.24"
                    r"\wb-proxy\accounts\settings.json"
                )
                key = _j.loads(settings.read_text(encoding="utf-8")).get("launcher_key", "")
            except (OSError, ValueError):
                key = ""
        env = {"ANTHROPIC_BASE_URL": base}
        if key:
            env["ANTHROPIC_API_KEY"] = key
        # 网关没有 claude-* 模型，要指定它支持的
        model = self.cfg.get("cli_model") or "space-bunny"
        env["ANTHROPIC_MODEL"] = model
        env["ANTHROPIC_SMALL_FAST_MODEL"] = model
        return env

    def _verify(self, worktree, task, base_ref=""):
        """改完之后自己检查一遍：有没有真的产生改动。

        有 base_ref 时只统计那之后的改动，避免把项目原有的未提交内容算进来。
        """
        if base_ref:
            code, out, _err = _run(
                ["git", "diff", "--name-only", base_ref], Path(worktree), timeout=20
            )
            if code == 0 and out.strip():
                n = len(out.strip().splitlines())
                return True, f"有 {n} 个文件改动"
            # 基线之后只有新文件时 diff 为空，用未跟踪文件补上
            code, out, _err = _run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                Path(worktree),
                timeout=20,
            )
            if code == 0 and out.strip():
                n = len(out.strip().splitlines())
                return True, f"新增 {n} 个文件"
            return False, "没有检测到改动"

        code, out, _err = _run(["git", "status", "--porcelain"], Path(worktree), timeout=20)
        if code == 0 and out.strip():
            return True, f"有 {len(out.strip().splitlines())} 个文件改动"
        # 非 git 目录：比对文件修改时间
        try:
            import time as _t

            newest = 0.0
            for root, dirs, files in os.walk(worktree):
                dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
                for f in files:
                    try:
                        newest = max(newest, os.path.getmtime(os.path.join(root, f)))
                    except OSError:
                        continue
            if _t.time() - newest < 600:
                return True, "有文件被修改"
        except OSError:
            pass
        return False, "没有检测到改动"

    def _changed_files(self, worktree, base_ref=""):
        """这次改了哪些文件。用于让她说人话时提到具体的东西。

        有 base_ref 时只算基线之后的改动，避免把项目里原有的
        未提交/未跟踪文件误报成这次做的。
        """
        files = []
        if base_ref:
            code, out, _err = _run(
                ["git", "diff", "--name-only", base_ref], Path(worktree), timeout=20
            )
            if code == 0:
                for line in out.splitlines():
                    line = line.strip()
                    if line:
                        files.append(line)
            # 新文件：只认基线之后改过的，别把历史遗留算进来
            cutoff = self._ref_time(worktree, base_ref)
            code, out, _err = _run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                Path(worktree),
                timeout=20,
            )
            if code == 0:
                for line in out.splitlines():
                    line = line.strip()
                    if not line or line in files:
                        continue
                    try:
                        mtime = (Path(worktree) / line).stat().st_mtime
                    except OSError:
                        continue
                    if not cutoff or mtime >= cutoff:
                        files.append(line)
            return files

        code, out, _err = _run(["git", "status", "--porcelain"], Path(worktree), timeout=20)
        if code == 0:
            for line in out.splitlines():
                line = line.strip()
                if line:
                    files.append(line[3:].strip())
        return files

    def _ref_time(self, worktree, ref):
        """基线提交的时间戳，用来判断哪些新文件是这次产生的。"""
        code, out, _err = _run(
            ["git", "show", "-s", "--format=%ct", ref], Path(worktree), timeout=15
        )
        try:
            return float(out.strip())
        except (TypeError, ValueError):
            return 0.0

    def _commit_result(self, worktree, task):
        """把这次的成果提交掉，让下次委派有个干净的起点。"""
        _run(["git", "add", "-A"], Path(worktree), timeout=60)
        msg = f"机器人改动：{str(task)[:60]}"
        _run(
            ["git", "-c", "user.name=bot", "-c", "user.email=bot@local",
             "commit", "-q", "-m", msg],
            Path(worktree),
            timeout=60,
        )

    def _notify(self, tid, ok, text, worktree, verified=False, proof="", files=None):
        """把结果写进 outbox。用大白话说人话，不提技术细节。"""
        outbox = getattr(self, "outbox", None)
        accounts = getattr(self, "accounts", []) or []
        if not outbox or not accounts:
            return
        # 只发给能使用电脑控制的人
        allowed = set((self.cfg.get("pc_allowed_users") or []))
        targets = [a for a in accounts if not allowed or a[1] in allowed]
        if not targets:
            return

        line = self._human_result(ok, verified, files or [], text)
        try:
            for account, person, _n in targets[:1]:
                outbox.put(account, person, line)
        except Exception:  # noqa: BLE001
            pass

    def _human_result(self, ok, verified, files, detail=""):
        """把技术结果包装成她平时说话的样子。"""
        names = [Path(f).name for f in files]
        shown = "、".join(names[:3])
        if len(names) > 3:
            shown += f" 这些 {len(names)} 个"

        if not ok:
            return random.choice([
                "啊……没弄成，报错了。",
                "搞砸了，刚出错停下来了。",
                "试了但是没跑通，等我再看看。",
            ])
        if not verified:
            return random.choice([
                "跑完了，但我看好像啥也没变？你瞄一眼。",
                "跑是跑完了，可我没看出改动……",
                "嗯……跑完了，但好像没动到东西。",
            ])
        if shown:
            return random.choice([
                f"弄好了，改的是{shown}。",
                f"搞定了，动的是{shown}。",
                f"好了，{shown}都改完了。",
            ])
        return random.choice(["弄好了。", "好了。", "搞定。"])

    def diff_summary(self, tid):
        """看某个任务改了什么。"""
        with self.lock:
            item = self.running.get(tid) or {}
        wt = item.get("worktree")
        if not wt or not Path(wt).exists():
            return ""
        code, out, _err = _run(["git", "diff", "--stat", "HEAD"], Path(wt), timeout=30)
        return out[:1500] if code == 0 else ""
