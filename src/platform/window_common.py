# -*- coding: utf-8 -*-
"""Windows / macOS 窗口管理共享纯规则（标题脱敏与防裸连/防串线门禁，L2）。"""

import re
from typing import Callable, Optional


def sanitize_title(title: str) -> str:
    """对窗口标题中可能包含完整邮箱的部分做轻量打码。"""
    return re.sub(
        r"([a-zA-Z0-9_.+-]{2})[a-zA-Z0-9_.+-]*(@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)",
        r"\1***\2",
        title,
    )


def check_channel_launch_guard(
    acc: dict,
    channel_snapshot: Optional[dict],
    port_check_fn: Callable[[int], bool],
    is_app: bool = False,
) -> Optional[dict]:
    """校验端口在线、通道未熔断且无异常告警；拦截时返回错误响应字典，通过返回 None。"""
    port = int(acc.get("port") or 0)
    region = acc.get("region", "")
    if not port_check_fn(port):
        if is_app:
            return {
                "ok": False,
                "error": f"{region}代理端口 {port} 未运行，为防裸连已阻止启动 {acc['name']}",
            }
        return {
            "ok": False,
            "error": f"{region}代理端口 {port} 未运行，为防裸连已阻止打开窗口",
        }

    if channel_snapshot:
        ch_snap = channel_snapshot.get(acc.get("channel", ""), {})
        if ch_snap.get("killed"):
            return {
                "ok": False,
                "error": f"{region}通道已熔断断流，请先在总控台恢复通道",
            }
        if ch_snap.get("status") in ("alert", "ip_drift"):
            tail = "请先处理后再启动" if is_app else "请先处理后再开窗"
            return {
                "ok": False,
                "error": f"{region}通道当前处于异常告警状态（{ch_snap.get('message')}），{tail}",
            }
    return None


def check_chrome_unsafe_default_guard(acc: dict, unsafe_default_pids: set[int]) -> Optional[dict]:
    """校验共用默认 Chrome 目录账号是否面临裸连默认 Chrome 串线风险。"""
    if not acc.get("user_data_dir") and unsafe_default_pids:
        port = int(acc.get("port") or 0)
        return {
            "ok": False,
            "error": f"检测到电脑上已有未走 {port} 代理的默认 Chrome 窗口正在运行，请先关闭它再从总控台启动，防止串线",
        }
    return None
