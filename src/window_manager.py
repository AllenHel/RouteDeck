# -*- coding: utf-8 -*-
"""跨平台浏览器窗口管理分发门面（按系统路由至 src.platform.window_win / window_mac）。"""

import sys

if sys.platform == "win32":
    from .platform.window_win import (
        ACCOUNTS,
        _match_windows_to_accounts,
        _sanitize_title,
        close_channel_windows,
        get_accounts_status,
        get_foreground_account,
        launch_or_focus,
        run_health_check,
        separate_account_windows,
        sync_taskbar_groups,
    )
elif sys.platform == "darwin":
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
else:
    def close_channel_windows(
        ch_id: str,
        include_apps: bool = False,
        account_ids: list[str] | None = None,
    ) -> dict:
        return {"ok": False, "error": "当前操作系统暂不支持自动关闭窗口"}

    def get_accounts_status() -> list[dict]:
        return []

    def launch_or_focus(acc_id: str, channel_snapshot=None) -> dict:
        return {"ok": False, "error": "当前操作系统暂不支持自动控制窗口"}

    def get_foreground_account() -> dict:
        return {"active": False, "acc_id": None}

    def separate_account_windows() -> dict:
        return {"ok": False, "error": "当前操作系统暂不支持自动分屏"}

    def sync_taskbar_groups(force: bool = False) -> dict:
        return {"ok": True, "updated": 0, "skipped": True}

    def run_health_check() -> list[dict]:
        return []
