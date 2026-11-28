"""任务表：内存里只留最近的若干个，别无限增长。

为什么需要：
各适配器（blender / solidworks / images / cad / ...）都用
`self.jobs[job_id] = {...}` 记任务，但多数只在创建时写、完成时改，
从不删。跑久了内存里会堆几千条已完成记录（含路径、尺寸、结果）。

这里给一个统一的任务表：超过上限就淘汰最老的**已完成**任务，
running 的一律不动。
"""
import threading
from collections import OrderedDict


class JobTable:
    """有上限的任务字典。行为像 dict，但会自动淘汰旧记录。"""

    def __init__(self, keep=60):
        self._d = OrderedDict()
        # running 的任务本来就不会被淘汰（见 _prune），不需要额外抬高下限。
        # 保留一个最小值只是防止 keep=0 时把表清空。
        self._keep = max(1, int(keep))
        self._authored = OrderedDict()   # 记创建顺序，用于淘汰
        self.lock = threading.RLock()

    # ---------- 字典接口 ----------

    def __setitem__(self, key, value):
        with self.lock:
            self._d[key] = value
            self._authored.setdefault(key, True)
            self._prune()

    def __getitem__(self, key):
        with self.lock:
            return self._d[key]

    def __contains__(self, key):
        with self.lock:
            return key in self._d

    def get(self, key, default=None):
        with self.lock:
            return self._d.get(key, default)

    def pop(self, key, default=None):
        with self.lock:
            self._authored.pop(key, None)
            return self._d.pop(key, default)

    def update(self, other=None, **kw):
        """支持 `jobs[jid].update({...})` 这种原地修改。"""
        with self.lock:
            if other:
                self._d.update(other)
            if kw:
                self._d.update(kw)

    def setdefault(self, key, default=None):
        with self.lock:
            if key not in self._d:
                self._d[key] = default
                self._authored[key] = True
                self._prune()
            return self._d[key]

    def keys(self):
        with self.lock:
            return list(self._d.keys())

    def items(self):
        with self.lock:
            return list(self._d.items())

    def values(self):
        with self.lock:
            return list(self._d.values())

    def __len__(self):
        with self.lock:
            return len(self._d)

    def __iter__(self):
        return iter(self.keys())

    # ---------- 淘汰 ----------

    def _prune(self):
        """超上限就按创建顺序淘汰已完成的，running 一律不碰。

        为什么不能顺序扫到 running 就 continue：
        表里可能同时有 10 个 running 加若干 done。按创建顺序扫，
        前面全是 running 就一直跳过，容量早就超了却一条都没删——
        新加的 done 排在最后反而被删掉，用户刚发的任务当场消失。
        正确做法是先数清 running，把名额让出来，再只对 done 从老到新裁。
        """
        if len(self._d) <= self._keep:
            return

        running = 0
        for job in self._d.values():
            if isinstance(job, dict) and job.get("status") == "running":
                running += 1

        # running 优先占名额；剩下的额度留给已完成的
        budget = self._keep - running
        if budget < 0:
            budget = 0

        done_keys = []
        for key in self._authored.keys():
            job = self._d.get(key)
            if job is None:
                continue
            if isinstance(job, dict) and job.get("status") == "running":
                continue
            done_keys.append(key)

        # 从最老的 done 开始删，删到只剩 budget 条
        for key in done_keys[: max(0, len(done_keys) - budget)]:
            self._d.pop(key, None)
            self._authored.pop(key, None)
