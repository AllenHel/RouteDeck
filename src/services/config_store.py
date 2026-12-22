# -*- coding: utf-8 -*-
"""可编辑配置原子读写、共享写锁与通用辅助工具（L3 业务服务底座）。"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Optional

from .. import config

_MGR_LOCK = threading.RLock()

COLOR_PRESETS = [
    {"name": "海蓝", "badge_color": "#0369a1", "taskbar_color": "#0284c7", "taskbar_border": "#7dd3fc"},
    {"name": "翠绿", "badge_color": "#15803d", "taskbar_color": "#16a34a", "taskbar_border": "#86efac"},
    {"name": "琥珀", "badge_color": "#c2410c", "taskbar_color": "#ea580c", "taskbar_border": "#fdba74"},
    {"name": "紫罗兰", "badge_color": "#6d28d9", "taskbar_color": "#7c3aed", "taskbar_border": "#c4b5fd"},
    {"name": "玫红", "badge_color": "#be185d", "taskbar_color": "#db2777", "taskbar_border": "#f9a8d4"},
    {"name": "青碧", "badge_color": "#0f766e", "taskbar_color": "#0d9488", "taskbar_border": "#5eead4"},
    {"name": "靛蓝", "badge_color": "#4338ca", "taskbar_color": "#4f46e5", "taskbar_border": "#a5b4fc"},
    {"name": "赤红", "badge_color": "#b91c1c", "taskbar_color": "#dc2626", "taskbar_border": "#fca5a5"},
]


def _load_editable_raw_config(config_file: Optional[Path] = None) -> dict:
    """读取当前用于编辑持久化到 config.local.json 的完整原始配置字典。"""
    target = config_file or config.LOCAL_CONFIG_FILE
    if target == config.LOCAL_CONFIG_FILE and not config.USING_EXAMPLE_CONFIG and target.exists():
        return config.get_raw_config_copy()
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    raw = config.get_raw_config_copy()
    if not raw:
        raw = {
            "app_name": config.APP_NAME,
            "panel": {
                "host": config.PANEL_HOST,
                "port": config.PANEL_PORT,
                "check_interval_sec": config.CHECK_INTERVAL_SEC,
                "max_fails_before_rescue": config.MAX_FAILS_BEFORE_RESCUE,
                "delay_test_url": config.DELAY_TEST_URL,
            },
            "paths": {},
            "channels": [],
            "accounts": [],
            "subscription_sync": {},
            "health_checks": {},
        }
    return raw


def save_raw_config(raw_cfg: dict, config_file: Optional[Path] = None) -> dict:
    """原子写入本地私有配置并触发内存配置原地热重载。"""
    target = config_file or config.LOCAL_CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return config.reload_runtime_config(raw_cfg, using_example=False)


def _slugify_id(prefix: str, text: str, existing: set[str]) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    if ascii_part:
        base = f"{prefix}_{ascii_part[:20]}"
    else:
        base = f"{prefix}_{int(time.time() * 1000) % 1000000}"
    candidate = base
    idx = 2
    while candidate in existing:
        candidate = f"{base}_{idx}"
        idx += 1
    return candidate


def _used_ports_from_raw(raw: dict) -> set[int]:
    ports: set[int] = set()
    for ch in raw.get("channels") or []:
        if ch.get("port"):
            ports.add(int(ch["port"]))
        if ch.get("ctrl_port"):
            ports.add(int(ch["ctrl_port"]))
    return ports


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_keywords(val) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        parts = re.split(r"[,，\s]+", val.strip())
        return [x for x in parts if x]
    return []
