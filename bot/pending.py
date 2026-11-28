"""待办任务落盘：服务重启后能接着处理。

为什么需要：
router 里有 9 个 `_pending_*` 字典（blender/sw/cad/keil/origin/oc/img/gui/tasks），
全部只存在内存。服务在任务执行中途重启或崩溃，那批结果就永远丢了，
用户收不到任何回话。

这里把这些字典统一接管：
- 登记 / 完成都写盘（data/pending.json）
- 启动时读回来，继续 poll
- 超过 max_age 的自动丢弃（避免重启后涌出一堆陈年结果）
"""
import json
import os
import threading
import time
from pathlib import Path

from .config import DATA_DIR

_STATE = DATA_DIR / "pending.json"
_lock = threading.RLock()


def _load():
    try:
        data = json.loads(_STATE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save(data):
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(tmp, _STATE)
    except OSError:
        pass


def put(kind, jid, item):
    """登记一个待办。kind 是表名（cad/sw/keil/...）。"""
    with _lock:
        data = _load()
        table = data.setdefault(kind, {})
        item = dict(item)
        item.setdefault("at", time.time())
        table[str(jid)] = item
        _save(data)


def drop(kind, jid):
    with _lock:
        data = _load()
        table = data.get(kind) or {}
        if str(jid) in table:
            table.pop(str(jid), None)
            data[kind] = table
            _save(data)


def table(kind):
    """读整张表（每个值是 dict）。"""
    with _lock:
        return dict(_load().get(kind) or {})


def restore(kind, max_age=3600):
    """启动时恢复：返回 [{jid, ...item}]，丢掉太老的。"""
    now = time.time()
    out = []
    with _lock:
        data = _load()
        table = data.get(kind) or {}
        keep = {}
        for jid, item in table.items():
            try:
                age = now - float(item.get("at") or 0)
            except (TypeError, ValueError):
                age = now
            if age > max_age:
                continue
            keep[jid] = item
            out.append({"jid": jid, **item})
        if len(keep) != len(table):
            data[kind] = keep
            _save(data)
    return out


def prune(max_age=7200):
    """清掉所有表里过老的记录。"""
    now = time.time()
    total = 0
    with _lock:
        data = _load()
        changed = False
        for kind, table in list(data.items()):
            if not isinstance(table, dict):
                continue
            keep = {}
            for jid, item in table.items():
                # **item 不一定是 dict。** `__last_build__` 这类键存的是
                # 对象，但别的地方（旧版本写过、手工改过）可能留着字面量。
                # 原来只 catch TypeError，遇到字符串直接 AttributeError:
                # 'str' object has no attribute 'get'，整个 prune 崩掉，
                # 于是过期的待办永远清不掉。不是 dict 的直接丢弃。
                if not isinstance(item, dict):
                    changed = True
                    total += 1
                    continue
                try:
                    age = now - float(item.get("at") or 0)
                except (TypeError, ValueError):
                    age = now
                if age <= max_age:
                    keep[jid] = item
                else:
                    changed = True
                    total += 1
            data[kind] = keep
        if changed:
            _save(data)
    return total


def summary():
    with _lock:
        data = _load()
    return {k: len(v) for k, v in data.items() if isinstance(v, dict) and v}


# ------------------------------------------------------------------
# 上一个模型：让"改一下/重做"接得上
# ------------------------------------------------------------------
# 用户看完渲染图说"这个房子的屋顶怎么是歪的"，主控手里必须有上一版
# 的信息，否则只能反问"你说的是哪个房子？"（实测就是这样）。
# 单独放一个键，不进上面那套 pending 表——它不是待办，没有"完成"。
_LAST_KEY = "__last_build__"


def remember_build(title, shapes, jid=""):
    """记下最近一次建模的形状清单。"""
    try:
        with _lock:
            data = _load()
            data[_LAST_KEY] = {
                "title": str(title or ""),
                "shapes": list(shapes or [])[:200],
                "jid": str(jid or ""),
                "at": time.time(),
            }
            _save(data)
    except Exception:  # noqa: BLE001
        pass


def last_build(max_age=7200):
    """最近一次建模。超时返回 {}——老早就建的东西接着改没意义。"""
    try:
        with _lock:
            item = _load().get(_LAST_KEY) or {}
        if not isinstance(item, dict) or not item:
            return {}
        if time.time() - float(item.get("at") or 0) > max_age:
            return {}
        return item
    except Exception:  # noqa: BLE001
        return {}
