# -*- coding: utf-8 -*-
"""Windows 任务栏独立分组兼容门面（转发至 src.platform.taskbar）。"""

from .platform.taskbar import (
    ICONS_DIR,
    apply_window_identity,
    build_icon_specs,
    ensure_account_icons,
    set_window_aumid,
    set_window_icons,
)

__all__ = [
    "ICONS_DIR",
    "apply_window_identity",
    "build_icon_specs",
    "ensure_account_icons",
    "set_window_aumid",
    "set_window_icons",
]
