# -*- coding: utf-8 -*-
"""Mihomo 代理核心进程启停控制（L1：消除配置管理与守卫引擎双向循环依赖）。"""

import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional

from .. import clash_client, config
from .network import is_port_listening


def default_respawn_mihomo(ch_id: str, last_node: Optional[str] = None) -> bool:
    """脱离父进程静默拉起指定区域的 Mihomo 代理引擎，并尽量恢复原节点。"""
    ch = config.CHANNELS[ch_id]
    cfg_path: Path = ch["config_path"]
    runtime_dir: Path = ch["runtime_dir"]
    mihomo_exe: Path = config.MIHOMO_EXE
    if not mihomo_exe.exists() or not cfg_path.exists():
        config.append_log(f"{ch['label']}拉起失败：缺少引擎或配置文件")
        return False
    clash_client.ensure_mihomo_config_file_stability(cfg_path)
    popen_kwargs: dict = {
        "cwd": str(runtime_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(
            [str(mihomo_exe), "-d", str(runtime_dir), "-f", str(cfg_path)],
            **popen_kwargs,
        )
    except Exception as exc:
        config.append_log(f"{ch['label']}进程启动失败：{exc}")
        return False

    for _ in range(10):
        if is_port_listening(ch["port"]) and is_port_listening(ch["ctrl_port"]):
            break
        time.sleep(0.3)

    if last_node and is_port_listening(ch["ctrl_port"]):
        try:
            clash_client.switch_node(ch["ctrl_port"], ch["group"], last_node)
        except Exception:
            pass
    return is_port_listening(ch["port"])


def stop_channel_mihomo(ch_id: str, config_path: Path) -> bool:
    """仅精准终止命令行匹配该通道配置目录的 Mihomo 核心进程。"""
    marker = str(config_path.parent)
    if sys.platform == "win32":
        try:
            env = os.environ.copy()
            env["ARY_STOP_MARKER"] = marker
            ps_cmd = (
                "$m = [Regex]::Escape($env:ARY_STOP_MARKER); "
                "Get-CimInstance Win32_Process -Filter \"Name='verge-mihomo.exe' OR Name='mihomo.exe'\" | "
                "Where-Object { $_.CommandLine -match $m } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            return True
        except Exception:
            return False
    try:
        subprocess.run(
            ["pkill", "-f", marker],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return True
    except Exception:
        return False
