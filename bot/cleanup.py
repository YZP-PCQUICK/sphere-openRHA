"""产出清理：定期删掉过期的任务目录，防止磁盘被撑满。

为什么需要：
每个工具任务都会在 data/<工具>/<任务id>/ 下留一堆文件——
Blender 的 .blend + 渲染图、Keil 复制过来的整个工程（12M/次）、
GUI 的逐步截图（一次操作可能 40 张 PNG）。
这些东西不清理会一直涨。

策略：
- **按时间**：超过 N 天的任务目录整个删掉
- **按数量**：每个工具只保留最近 M 个任务
- **按总量**：整个 data 目录超过上限时，从最老的开始删
- **保护**：最近 1 小时内的不动（可能还在用）

清理只删 data/ 下机器人自己产出的东西，**永远不碰用户文件**。
"""

import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR

# 参与清理的工具目录（都是机器人自己产出的）
MANAGED = (
    "blender", "solidworks", "keil", "cad", "origin", "images", "gui",
)

# 运行时缓存目录：里面的 .db 是 wechatauto 解密出来的微信库副本，
# 删了虽然会重新解密（慢），但没必要动。只清 SQLite 崩溃残留的临时文件。
CACHE_DIRS = ("tmp_svc",)

# 这些后缀是 SQLite 写库时产生的中间文件，进程正常退出后就没用了。
# 残留会一直堆着（实测一次崩溃留了 60 多个）。
_SQLITE_JUNK_SUFFIX = (
    ".tmp-shm", ".tmp-wal", ".tmp.wal-shm", ".tmp.wal-wal",
    ".db-shm", ".db-wal",
)


class Cleaner:
    """按时间和数量清理产出。"""

    def __init__(self, cfg):
        self.cfg = cfg.get("cleanup") or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.keep_days = int(self.cfg.get("keep_days", 7))
        self.keep_count = int(self.cfg.get("keep_count", 30))
        self.max_total_mb = int(self.cfg.get("max_total_mb", 500))
        self.last_run = None
        self.last_result = None
        self.lock = threading.RLock()

    def status(self):
        if not self.enabled:
            return "清理已关闭"
        used = self.usage_mb()
        cache = self.cache_usage_mb()
        return (
            f"清理已开启（保留 {self.keep_days} 天 / 每类 {self.keep_count} 个，"
            f"上限 {self.max_total_mb}MB，产出 {used:.1f}MB，缓存 {cache:.1f}MB）"
        )

    # ---------- 统计 ----------

    def usage_mb(self):
        total = 0
        for name in MANAGED:
            d = DATA_DIR / name
            if not d.is_dir():
                continue
            for p in d.rglob("*"):
                try:
                    if p.is_file():
                        total += p.stat().st_size
                except OSError:
                    continue
        return total / (1024 * 1024)

    def cache_usage_mb(self):
        """运行时缓存目录占多大（不参与任务清理，但用户该看得到）。"""
        total = 0
        for name in CACHE_DIRS:
            d = DATA_DIR / name
            if not d.is_dir():
                continue
            for p in d.rglob("*"):
                try:
                    if p.is_file():
                        total += p.stat().st_size
                except OSError:
                    continue
        return total / (1024 * 1024)

    def list_tasks(self, tool):
        """列出一个工具下的任务目录，按修改时间从新到旧。"""
        d = DATA_DIR / tool
        if not d.is_dir():
            return []
        items = []
        for p in d.iterdir():
            if not p.is_dir():
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            size = 0
            for f in p.rglob("*"):
                try:
                    if f.is_file():
                        size += f.stat().st_size
                except OSError:
                    continue
            items.append({"path": p, "mtime": mtime, "size": size})
        items.sort(key=lambda x: x["mtime"], reverse=True)
        return items

    # ---------- 清理 ----------

    def clean_cache(self, dry_run=False, min_age=3600):
        """清运行时缓存里的 SQLite 临时文件。

        只删崩溃残留的 -shm/-wal/tmp 文件，**.db 一律不碰**：
        那是 wechatauto 解密出来的微信库，删了要重新解密，很慢。
        刚生成的文件也不动（可能正在被写入）。
        """
        now = time.time()
        removed, freed = [], 0
        for name in CACHE_DIRS:
            d = DATA_DIR / name
            if not d.is_dir():
                continue
            for p in d.rglob("*"):
                if not p.is_file():
                    continue
                if not p.name.endswith(_SQLITE_JUNK_SUFFIX):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if now - st.st_mtime < min_age:
                    continue          # 太新，可能正被写
                if not dry_run:
                    try:
                        p.unlink()
                    except OSError:
                        continue
                removed.append({"path": str(p), "size": st.st_size})
                freed += st.st_size
        return {"removed_count": len(removed), "freed_mb": round(freed / 1048576, 2),
                "removed": removed[:20]}

    def run(self, dry_run=False):
        """跑一次清理。返回报告。"""
        if not self.enabled:
            return {"ok": True, "skipped": "disabled"}

        with self.lock:
            now = time.time()
            cutoff = now - self.keep_days * 86400
            protected = now - 3600  # 1 小时内不动

            removed = []
            kept = []
            freed = 0

            for tool in MANAGED:
                items = self.list_tasks(tool)
                for i, it in enumerate(items):
                    old = it["mtime"] < cutoff
                    too_many = i >= self.keep_count
                    recent = it["mtime"] > protected

                    if recent:
                        kept.append(str(it["path"]))
                        continue
                    if old or too_many:
                        if dry_run:
                            removed.append(
                                {"path": str(it["path"]), "size": it["size"]}
                            )
                            freed += it["size"]
                        else:
                            try:
                                shutil.rmtree(it["path"], ignore_errors=True)
                                removed.append(
                                    {"path": str(it["path"]), "size": it["size"]}
                                )
                                freed += it["size"]
                            except OSError:
                                pass
                    else:
                        kept.append(str(it["path"]))

            # 总量兜底：还超就继续删最老的
            total_mb = self.usage_mb()
            if total_mb > self.max_total_mb:
                all_items = []
                for tool in MANAGED:
                    all_items += self.list_tasks(tool)
                all_items.sort(key=lambda x: x["mtime"])
                for it in all_items:
                    if total_mb <= self.max_total_mb:
                        break
                    if it["mtime"] > protected:
                        continue
                    mb = it["size"] / (1024 * 1024)
                    if not dry_run:
                        shutil.rmtree(it["path"], ignore_errors=True)
                    removed.append(
                        {"path": str(it["path"]), "size": it["size"], "reason": "over_limit"}
                    )
                    freed += it["size"]
                    total_mb -= mb

            report = {
                "ok": True,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "removed_count": len(removed),
                "freed_mb": round(freed / (1024 * 1024), 2),
                "usage_mb": round(self.usage_mb(), 2),
                "cache_mb": round(self.cache_usage_mb(), 2),
                "kept_count": len(kept),
                "dry_run": dry_run,
                "removed": removed[:20],
            }

            # 顺手清运行时缓存里的 SQLite 残留（.db 不动）
            try:
                cache = self.clean_cache(dry_run=dry_run)
                report["cache_removed"] = cache["removed_count"]
                report["cache_freed_mb"] = cache["freed_mb"]
            except Exception:  # noqa: BLE001
                pass
            self.last_run = report["at"]
            self.last_result = report
            return report


class CleanerThread(threading.Thread):
    """每几小时跑一次清理。"""

    def __init__(self, cleaner, interval_hours=6):
        super().__init__(daemon=True, name="cleaner")
        self.cleaner = cleaner
        self.interval = max(1, interval_hours) * 3600
        self._stop = threading.Event()

    def run(self):
        # 启动后先等一会儿，别和服务启动抢 IO
        if self._stop.wait(120):
            return
        while not self._stop.is_set():
            try:
                self.cleaner.run()
            except Exception:  # noqa: BLE001
                pass
            if self._stop.wait(self.interval):
                return

    def stop(self):
        self._stop.set()
