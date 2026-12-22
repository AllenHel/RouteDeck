# -*- coding: utf-8 -*-
"""托管桌面软件参数规范化、代理环境变量注入与运行态防裸连判定（L0 纯底座）。"""

import copy
import json
import os
from pathlib import Path
import shlex
import sys
import threading

_MANAGED_APPS_LOCK = threading.RLock()


def normalize_app_args(raw_args, is_windows: bool = (sys.platform == "win32")) -> list[str]:
    """将桌面软件附加启动参数统一规范化为字符串列表。"""
    if not raw_args:
        return []
    if isinstance(raw_args, list):
        return [str(x).strip() for x in raw_args if str(x).strip()]
    s = str(raw_args).strip()
    if not s:
        return []
    try:
        tokens = shlex.split(s, posix=not is_windows)
    except ValueError:
        tokens = s.split()
    cleaned: list[str] = []
    for tok in tokens:
        t = tok.strip()
        if is_windows and len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
            t = t[1:-1]
        if t:
            cleaned.append(t)
    return cleaned


def _normalize_exec_path_str(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    if not s:
        return ""
    return os.path.expanduser(os.path.expandvars(s))


def build_app_proxy_env(port: int, acc_id: str = "", base_env: dict | None = None) -> dict[str, str]:
    """构造注入给桌面软件的标准代理环境变量字典。"""
    env = {str(k): str(v) for k, v in (base_env if base_env is not None else os.environ).items()}
    p = int(port or 0)
    if p > 0:
        proxy_url = f"http://127.0.0.1:{p}"
        for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[key] = proxy_url
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
        env["no_proxy"] = "localhost,127.0.0.1,::1"
        env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--proxy-server={proxy_url}"
        env["ROUTEDECK_PROXY_PORT"] = str(p)
    if acc_id:
        env["ROUTEDECK_MANAGED_ACCOUNT"] = str(acc_id)
    return env


def is_chromium_like_executable(exec_path: Path) -> bool:
    """探测桌面程序是否为 Electron / Chromium / CEF 内核，以便自动注入 --proxy-server 参数。"""
    try:
        p = Path(exec_path)
    except Exception:
        return False
    check_dirs: list[Path] = []
    if p.suffix.lower() == ".app":
        check_dirs.extend([p / "Contents" / "Frameworks", p / "Contents" / "Resources"])
    else:
        parent = p.parent
        check_dirs.append(parent)
        check_dirs.append(parent / "resources")
        if parent.name == "MacOS" and parent.parent.name == "Contents":
            check_dirs.extend([parent.parent / "Frameworks", parent.parent / "Resources"])

    markers = (
        "resources.pak",
        "chrome_100_percent.pak",
        "icudtl.dat",
        "electron.asar",
        "app.asar",
        "Electron Framework.framework",
        "Chromium Embedded Framework.framework",
    )
    for d in check_dirs:
        for m in markers:
            if (d / m).exists():
                return True
    return False


def build_app_launch_args(
    exec_path: Path,
    port: int,
    extra_args: list[str] | None = None,
    proxy_inject: bool = True,
) -> list[str]:
    """构建托管桌面软件的启动命令行参数列表。"""
    args = [str(x) for x in (extra_args or []) if str(x).strip()]
    p = int(port or 0)
    if proxy_inject and p > 0 and is_chromium_like_executable(exec_path):
        has_proxy_flag = any(a.lower().startswith("--proxy-server") for a in args)
        if not has_proxy_flag:
            args.insert(0, f"--proxy-server=http://127.0.0.1:{p}")
    return args


def load_managed_app_records(records_file: Path) -> dict[str, dict]:
    """读取由 RouteDeck 托管启动的桌面软件运行记录。"""
    with _MANAGED_APPS_LOCK:
        if not records_file.exists():
            return {}
        try:
            data = json.loads(records_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def save_managed_app_record(acc_id: str, record: dict, records_file: Path) -> None:
    """原子更新单条托管桌面软件运行记录。"""
    with _MANAGED_APPS_LOCK:
        data = load_managed_app_records(records_file)
        data[str(acc_id)] = copy.deepcopy(record)
        records_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = records_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(records_file)


def clear_managed_app_record(acc_id: str, records_file: Path) -> None:
    """清理指定桌面软件的托管启动记录。"""
    with _MANAGED_APPS_LOCK:
        data = load_managed_app_records(records_file)
        if str(acc_id) in data:
            data.pop(str(acc_id), None)
            records_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = records_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(records_file)


def evaluate_managed_app_state(
    acc: dict,
    running_pids: set[int],
    cmdline_map: dict[int, str],
    record: dict | None,
    proc_create_times: dict[int, float] | None = None,
) -> tuple[str, str]:
    """评估托管桌面软件运行态与防裸连风险：(state, warning_msg)。"""
    exec_path = str(acc.get("executable_path") or "").strip()
    if not exec_path or not acc.get("proxy_inject"):
        return "unmanaged", ""
    if not running_pids:
        return "stopped", ""

    port = int(acc.get("port") or 0)
    name = str(acc.get("name") or acc.get("id") or "该软件")
    if record:
        rec_port = int(record.get("port") or 0)
        if rec_port != port:
            return (
                "port_mismatch",
                f"「{name}」当前运行在旧端口 {rec_port}，与当前绑定端口 {port} 不一致，请先关闭旧窗口再从总控台重启",
            )
        tracked = {int(x) for x in (record.get("tracked_pids") or []) if str(x).isdigit()}
        if running_pids & tracked:
            return "managed_ok", ""
        if port > 0 and any(f"127.0.0.1:{port}" in str(cmdline_map.get(pid) or "") for pid in running_pids):
            return "managed_ok", ""
        launched_at = float(record.get("launched_at") or 0.0)
        if launched_at > 0 and proc_create_times:
            if any(float(proc_create_times.get(pid) or 0.0) >= launched_at - 2.0 for pid in running_pids):
                return "managed_ok", ""
        return (
            "unsafe_external",
            f"检测到「{name}」是在外部手动启动的，未确认走当前通道（端口 {port}），为防裸连已拦截，请先关闭旧窗口再由总控台启动",
        )

    if port > 0 and any(f"127.0.0.1:{port}" in str(cmdline_map.get(pid) or "") for pid in running_pids):
        return "managed_ok", ""
    return (
        "unsafe_external",
        f"检测到「{name}」是在外部手动启动的，未确认走当前通道（端口 {port}），为防裸连已拦截，请先关闭旧窗口再由总控台启动",
    )
