# -*- coding: utf-8 -*-
"""Mihomo 代理核心进程启停控制（L1：消除配置管理与守卫引擎双向循环依赖）。"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional
import yaml

from .. import clash_client, config
from . import ai_probe
from .network import allocate_free_port, is_port_listening

_PROBE_LOCK = threading.Lock()
_ACTIVE_PROBE_PORTS: set[int] = set()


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


def probe_proxy_def_isolated(
    proxy_def: dict,
    delay_url: Optional[str] = None,
    timeout: float = 8.0,
    include_ai: bool = False,
) -> dict:
    """在独立临时端口拉起极轻量单节点探测实例（支持可选 AI 解锁与稳态检测），测完立即销毁。"""
    if not isinstance(proxy_def, dict) or not proxy_def.get("name"):
        return {"ok": False, "error": "节点定义无效"}
    target_node = str(proxy_def.get("name") or "").strip()
    mihomo_exe: Path = config.MIHOMO_EXE
    if not mihomo_exe.exists():
        return {"ok": False, "error": "未找到代理核心程序，无法执行隔离探测"}

    probe_port = 0
    probe_ctrl_port = 0
    tmp_dir: Optional[Path] = None
    proc: Optional[subprocess.Popen] = None
    try:
        with _PROBE_LOCK:
            used_ports: set[int] = set(_ACTIVE_PROBE_PORTS)
            for c in config.CHANNELS.values():
                if isinstance(c, dict):
                    if c.get("port"):
                        used_ports.add(int(c["port"]))
                    if c.get("ctrl_port"):
                        used_ports.add(int(c["ctrl_port"]))
            probe_port = allocate_free_port(19100, used_ports)
            used_ports.add(probe_port)
            probe_ctrl_port = allocate_free_port(probe_port + 1, used_ports)
            _ACTIVE_PROBE_PORTS.add(probe_port)
            _ACTIVE_PROBE_PORTS.add(probe_ctrl_port)

        probe_cfg = {
            "mixed-port": probe_port,
            "allow-lan": False,
            "mode": "rule",
            "log-level": "silent",
            "ipv6": False,
            "external-controller": f"127.0.0.1:{probe_ctrl_port}",
            "unified-delay": True,
            "proxies": [dict(proxy_def)],
            "proxy-groups": [{"name": "PROBE", "type": "select", "proxies": [target_node]}],
            "rules": [*clash_client.ANTHROPIC_BLOCK_RULES, "MATCH,PROBE"],
        }
        tmp_dir = Path(tempfile.mkdtemp(prefix="routedock_probe_"))
        probe_cfg_path = tmp_dir / "config.yaml"
        probe_cfg_path.write_text(
            yaml.safe_dump(probe_cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        popen_kwargs: dict = {
            "cwd": str(tmp_dir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            # 仅隐藏控制台窗口，不使用 DETACHED_PROCESS，确保 terminate() 可精准收口
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [str(mihomo_exe), "-d", str(tmp_dir), "-f", str(probe_cfg_path)],
            **popen_kwargs,
        )

        ready = False
        deadline = time.monotonic() + 4.5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return {"ok": False, "error": "隔离探测引擎启动失败，请检查节点配置"}
            if is_port_listening(probe_port, timeout=0.2) and is_port_listening(probe_ctrl_port, timeout=0.2):
                ready = True
                break
            time.sleep(0.15)
        if not ready:
            return {"ok": False, "error": "隔离探测引擎启动超时"}

        delay_ms = clash_client.test_node_delay(
            probe_ctrl_port,
            target_node,
            timeout_ms=5000,
            delay_url=delay_url,
        )
        ip_info = clash_client.get_exit_ip_info(probe_port, timeout=timeout)
        ai_res = None
        if include_ai:
            if ip_info.get("ip") or delay_ms > 0:
                ai_res = ai_probe.run_ai_probe_via_port(
                    probe_port,
                    ip_info=ip_info,
                    timeout=timeout,
                )
            else:
                ai_res = ai_probe.make_unreachable_ai_probe(ip_info=ip_info)

        with clash_client._GEO_CACHE_LOCK:
            clash_client._PORT_LAST_IP.pop(probe_port, None)
        out = {
            "ok": True,
            "node": target_node,
            "delay_ms": delay_ms,
            "ip_info": ip_info,
            "isolated": True,
        }
        if include_ai:
            out["ai_probe"] = ai_res
        return out
    except Exception as exc:
        return {"ok": False, "error": f"隔离探测失败：{exc}"}
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
        if probe_port:
            with clash_client._GEO_CACHE_LOCK:
                clash_client._PORT_LAST_IP.pop(probe_port, None)
        with _PROBE_LOCK:
            if probe_port:
                _ACTIVE_PROBE_PORTS.discard(probe_port)
            if probe_ctrl_port:
                _ACTIVE_PROBE_PORTS.discard(probe_ctrl_port)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def probe_single_node_isolated(
    ch_id: str,
    node_name: str,
    timeout: float = 8.0,
    include_ai: bool = False,
) -> dict:
    """在独立临时端口拉起极轻量单节点探测实例，测完立即销毁，绝不影响主通道。"""
    ch = config.CHANNELS.get(ch_id)
    if not ch or not ch.get("managed"):
        return {"ok": False, "error": "未知或不可控通道"}
    target_node = str(node_name or "").strip()
    if not target_node:
        return {"ok": False, "error": "缺少节点名称"}

    cfg_path: Path = ch["config_path"]
    proxy_def = clash_client.find_proxy_in_config(cfg_path, target_node)
    if not proxy_def:
        return {"ok": False, "error": f"未在通道配置中找到节点：{target_node}"}

    return probe_proxy_def_isolated(
        proxy_def,
        delay_url=ch.get("delay_test_url"),
        timeout=timeout,
        include_ai=include_ai,
    )


def test_proxy_defs_delay_isolated(
    proxy_defs: list[dict],
    delay_url: Optional[str] = None,
    timeout_ms: int = 5000,
) -> dict:
    """在独立临时端口启动单次轻量 Mihomo 内核，并发测完一批候选节点延迟后立即销毁。"""
    cleaned: list[dict] = []
    seen_names: set[str] = set()
    for p in proxy_defs or []:
        if not isinstance(p, dict):
            continue
        nm = str(p.get("name") or "").strip()
        if not nm or nm in seen_names:
            continue
        seen_names.add(nm)
        cleaned.append(dict(p))
    if not cleaned:
        return {"ok": False, "error": "没有可测速的节点"}

    mihomo_exe: Path = config.MIHOMO_EXE
    if not mihomo_exe.exists():
        return {"ok": False, "error": "未找到代理核心程序，无法执行隔离测速"}

    probe_port = 0
    probe_ctrl_port = 0
    tmp_dir: Optional[Path] = None
    proc: Optional[subprocess.Popen] = None
    try:
        with _PROBE_LOCK:
            used_ports: set[int] = set(_ACTIVE_PROBE_PORTS)
            for c in config.CHANNELS.values():
                if isinstance(c, dict):
                    if c.get("port"):
                        used_ports.add(int(c["port"]))
                    if c.get("ctrl_port"):
                        used_ports.add(int(c["ctrl_port"]))
            probe_port = allocate_free_port(19200, used_ports)
            used_ports.add(probe_port)
            probe_ctrl_port = allocate_free_port(probe_port + 1, used_ports)
            _ACTIVE_PROBE_PORTS.add(probe_port)
            _ACTIVE_PROBE_PORTS.add(probe_ctrl_port)

        probe_cfg = {
            "mixed-port": probe_port,
            "allow-lan": False,
            "mode": "rule",
            "log-level": "silent",
            "ipv6": False,
            "external-controller": f"127.0.0.1:{probe_ctrl_port}",
            "unified-delay": True,
            "proxies": cleaned,
            "proxy-groups": [
                {"name": "PROBE", "type": "select", "proxies": [str(p["name"]) for p in cleaned]}
            ],
            "rules": [*clash_client.ANTHROPIC_BLOCK_RULES, "MATCH,PROBE"],
        }
        tmp_dir = Path(tempfile.mkdtemp(prefix="routedock_delay_"))
        probe_cfg_path = tmp_dir / "config.yaml"
        probe_cfg_path.write_text(
            yaml.safe_dump(probe_cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        popen_kwargs: dict = {
            "cwd": str(tmp_dir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [str(mihomo_exe), "-d", str(tmp_dir), "-f", str(probe_cfg_path)],
            **popen_kwargs,
        )

        ready = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return {"ok": False, "error": "隔离测速引擎启动失败，请检查订阅节点配置"}
            if is_port_listening(probe_port, timeout=0.2) and is_port_listening(probe_ctrl_port, timeout=0.2):
                ready = True
                break
            time.sleep(0.15)
        if not ready:
            return {"ok": False, "error": "隔离测速引擎启动超时"}

        delays = clash_client.test_all_delays(
            probe_ctrl_port,
            "PROBE",
            timeout_ms=timeout_ms,
            delay_url=delay_url,
        )
        return {"ok": True, "delays": delays}
    except Exception as exc:
        return {"ok": False, "error": f"隔离测速失败：{exc}"}
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
        with _PROBE_LOCK:
            if probe_port:
                _ACTIVE_PROBE_PORTS.discard(probe_port)
            if probe_ctrl_port:
                _ACTIVE_PROBE_PORTS.discard(probe_ctrl_port)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
