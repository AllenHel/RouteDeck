# -*- coding: utf-8 -*-
"""跨平台桌面悬浮组件（Windows 悬浮条 / macOS 菜单栏）唤醒与拉起适配（L2）。"""

import importlib.util
import subprocess
import sys

from ..config import BASE_DIR, IS_MACOS, IS_WINDOWS


def show_or_launch_dock() -> dict:
    """Windows 唤醒或拉起右侧悬浮条；macOS 检查或拉起顶部菜单栏常驻图标。"""
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        found_hwnds: list[int] = []

        def _cb(hwnd, _):
            length = u32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == "代理总控悬浮条":
                    found_hwnds.append(int(hwnd))
            return True

        u32.EnumWindows(WNDENUMPROC(_cb), 0)
        if found_hwnds:
            hwnd = found_hwnds[0]
            u32.ShowWindow(hwnd, 8)
            u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            return {"ok": True, "action": "focused", "message": "已将右侧悬浮条置顶显示"}

        pyw = sys.executable.replace("python.exe", "pythonw.exe")
        if not pyw.lower().endswith("pythonw.exe"):
            pyw = sys.executable
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        subprocess.Popen(
            [pyw, "-m", "src.floating_dock"],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        return {"ok": True, "action": "launched", "message": "已重新拉起屏幕右侧悬浮条"}

    if IS_MACOS:
        try:
            chk = subprocess.run(
                ["pgrep", "-f", r"src\.mac_menubar"],
                capture_output=True,
                timeout=2,
            )
            if chk.returncode == 0:
                return {"ok": True, "action": "running", "message": "顶部菜单栏状态图标已在运行（屏幕右上角）"}
        except Exception:
            pass

        if importlib.util.find_spec("rumps") is None:
            return {
                "ok": False,
                "error": "尚未安装 rumps 组件（可运行 pip3 install rumps），网页总控台可正常使用",
            }
        subprocess.Popen(
            [sys.executable, "-m", "src.mac_menubar"],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return {"ok": True, "action": "launched", "message": "已在屏幕右上角启动顶部菜单栏状态图标"}

    return {"ok": False, "error": "当前操作系统暂不支持桌面悬浮组件"}
