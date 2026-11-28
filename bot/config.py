import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_PATH = ROOT / "config.json"


def atomic_write(path, text):
    """先写 tmp 再 replace，进程崩在写一半也不会留下截断的 JSON。

    状态文件（心情/承诺/生活片段/轮询游标）都是「读出来改一点再写回」，
    直接 write_text 一旦断电或被杀，下次读到的就是半截 JSON，
    只能退回默认值——表现出来就是状态莫名其妙全丢了。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_key_file(path, field):
    """从网关的 settings.json 里读密钥，避免把它写进本项目的配置。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get(field) or "")

DEFAULTS = {
    "gateway": {
        "base_url": "http://127.0.0.1:8788/v1",
        "model": "deepseek-v4-pro",
        "summary_model": "deepseek-v4.1-flash",
        "vision_model": "",
        "api_key": "",
        "api_key_file": "",
        "api_key_field": "launcher_key",
        "api_key_env": "WB_GATEWAY_KEY",
        "timeout": 120,
    },
    "bot": {
        "name": "大肥鱼",
        "alias": ["肥鱼", "小鱼"],
        "profile": "一个读中学的女孩子",
        "persona": "",
        "reply_in_group": "mention",  # mention | keyword | all
        "group_keywords": [],
        "max_reply_chars": 300,
        "min_interval": 2.0,
        "history_turns": 12,
        "allow_all": True,
        "allowed_users": [],
        "allowed_patterns": [],
        "owner_ids": [],
        "owner_state_files": [],
        "moments": {"enabled": True, "window": ["19:30", "23:10"]},
        "sleep": {
            "enabled": True,
            "wake_after_messages": 5,
            "wake_window_minutes": 30,
            "awake_hours_after_wake": 8,
            "night_wake_probability": 0.08,
        },
        "take_breaks": {"enabled": True, "min_minutes": 25, "max_minutes": 90},
        "proactive": {
            "enabled": True,
            "idle_minutes": [90, 240],
            "daily_cap": 5,
            "night_start": "23:40",
            "night_end": "07:30",
            "night_probability": 0.03,
            "night_daily_cap": 1,
        },
    },
    "memory": {
        "core_max_chars": 1800,
        "daily_max_chars": 1000,
        "recall_days": 3,
        "raw_retention_days": 7,
        "consolidate_at": "03:10",
        "chunk_chars": 3500,
        "daily_input_max_chars": 12000,
    },
    "transport": {
        "type": "webhook",
        "host": "127.0.0.1",
        "port": 9101,
        "token": "",
        "upstream": "",
    },
}


def _merge(base, override):
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path=None):
    """读配置。

    ## 两层配置

    `config.json` 是**可以公开**的模板：模型名、超时、各种开关，
    不含任何个人信息。仓库里只有这一份。

    `config.local.json`（已在 .gitignore 里）覆盖隐私部分：
    真实姓名、微信 openid、个人目录、账号绑定。
    两份按 key 深合并，local 优先——所以换台电脑只要写这一份，
    不用动代码。

    也支持环境变量 `BOT_CONFIG_LOCAL` 指向别的路径。
    """
    path = Path(path or CONFIG_PATH)
    if path.exists():
        with open(path, "r", encoding="utf-8") as fh:
            user_cfg = json.load(fh)
        cfg = _merge(DEFAULTS, user_cfg)
    else:
        cfg = dict(DEFAULTS)

    local_path = Path(os.environ.get("BOT_CONFIG_LOCAL")
                      or (path.parent / "config.local.json"))
    if local_path.is_file():
        try:
            with open(local_path, "r", encoding="utf-8") as fh:
                cfg = _merge(cfg, json.load(fh))
        except (OSError, ValueError):
            pass

    gw = cfg["gateway"]
    if not gw.get("api_key"):
        gw["api_key"] = (
            os.environ.get(gw.get("api_key_env") or "", "")
            or _read_key_file(gw.get("api_key_file") or "", gw.get("api_key_field") or "")
        )
    return cfg


def ensure_dirs():
    for sub in ("memory/daily", "memory/archive", "logs"):
        (DATA_DIR / sub).mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def env_or(cfg_value, env_name):
    return os.environ.get(env_name) or cfg_value
