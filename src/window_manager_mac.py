# -*- coding: utf-8 -*-
"""macOS 窗口管理兼容门面（转发至 src.platform.window_mac）。"""

from .platform.window_mac import (
    ACCOUNTS,
    _classify_chrome_pids_mac,
    _compute_tile_rects,
    _detect_mac_default_browser_from_plist,
    _match_windows_to_accounts,
    _parse_ps_output,
    _sanitize_title,
    close_channel_windows,
    get_accounts_status,
    get_foreground_account,
    launch_or_focus,
    run_health_check,
    separate_account_windows,
    sync_taskbar_groups,
)

__all__ = [
    "ACCOUNTS",
    "_classify_chrome_pids_mac",
    "_compute_tile_rects",
    "_detect_mac_default_browser_from_plist",
    "_match_windows_to_accounts",
    "_parse_ps_output",
    "_sanitize_title",
    "close_channel_windows",
    "get_accounts_status",
    "get_foreground_account",
    "launch_or_focus",
    "run_health_check",
    "separate_account_windows",
    "sync_taskbar_groups",
]
