# -*- coding: utf-8 -*-
"""macOS 浏览器窗口探测、防呆启动、前台识别与横向分屏管理实现（L2 跨平台适配层）。"""

from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import time
from typing import Callable, Optional

from ..config import (
    ACCOUNTS,
    CHROME_EXE,
    DEFAULT_CHROME_USER_DATA,
    HEALTH_CHECK_CFG,
    append_log,
    build_app_launch_args,
    build_app_proxy_env,
    clear_managed_app_record,
    evaluate_managed_app_state,
    load_managed_app_records,
    save_managed_app_record,
)
from ..core.network import is_port_listening
from .desktop_apps import _read_macos_app_bundle
from .window_common import (
    check_channel_launch_guard,
    check_chrome_unsafe_default_guard,
    sanitize_title,
)

_WIN_ACCOUNT_MAP: dict[str, str] = {}
_ACCESSIBILITY_DENIED = False

_sanitize_title = sanitize_title


def _parse_ps_output(raw: str) -> dict[int, str]:
    """解析 `ps -axo pid=,command=` 输出为 {pid: command_line}。"""
    result: dict[int, str] = {}
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        result[pid] = parts[1].strip()
    return result


def _norm_posix_lower(path_str: str) -> str:
    expanded = os.path.expanduser(os.path.expandvars(str(path_str or "")))
    return expanded.replace("\\", "/").rstrip("/").lower()


def _classify_chrome_pids_mac(
    cmdlines: dict[int, str],
    accounts: list[dict] = ACCOUNTS,
) -> dict:
    """从 macOS `ps` 命令行中区分独立目录 Chrome、共用目录安全 Chrome 与裸连 Chrome。"""
    isolated_specs = [
        (a["id"], _norm_posix_lower(str(a["user_data_dir"])))
        for a in accounts
        if a.get("kind") == "chrome" and a.get("user_data_dir")
    ]
    shared_ports = {
        int(a["port"])
        for a in accounts
        if a.get("kind") == "chrome" and not a.get("user_data_dir") and a.get("port")
    }

    isolated_pids: dict[str, set[int]] = {aid: set() for aid, _ in isolated_specs}
    shared_pids: dict[int, set[int]] = {p: set() for p in shared_ports}
    unsafe_default_pids: set[int] = set()

    for pid, cmd in (cmdlines or {}).items():
        if not cmd:
            continue
        low = cmd.replace("\\", "/").lower()
        if "google chrome" not in low:
            continue
        if "--type=" in low or "google chrome helper" in low or "/contents/frameworks/" in low:
            continue

        matched_isolated = False
        for aid, norm_dir in isolated_specs:
            if norm_dir and norm_dir in low:
                isolated_pids[aid].add(int(pid))
                matched_isolated = True
        if matched_isolated:
            continue

        if "--user-data-dir=" not in low:
            matched_port = None
            for p in shared_ports:
                if f"127.0.0.1:{p}" in low:
                    matched_port = p
                    break
            if matched_port is not None:
                shared_pids[matched_port].add(int(pid))
            elif shared_ports:
                unsafe_default_pids.add(int(pid))

    return {
        "isolated_pids": isolated_pids,
        "shared_pids": shared_pids,
        "unsafe_default_pids": unsafe_default_pids,
    }


def _detect_mac_default_browser_from_plist(plist_data: dict) -> str:
    """从 macOS LaunchServices plist 字典中解析 https/http 默认浏览器 Bundle ID。"""
    handlers = plist_data.get("LSHandlers") or []
    http_fallback = ""
    for item in handlers:
        if not isinstance(item, dict):
            continue
        scheme = str(item.get("LSHandlerURLScheme") or "").lower()
        role = str(item.get("LSHandlerRoleAll") or "").strip().lower()
        if not role:
            continue
        if scheme == "https":
            return role
        if scheme == "http" and not http_fallback:
            http_fallback = role
    return http_fallback


def _compute_tile_rects(
    bounds: tuple[int, int, int, int],
    count: int,
    gap: int = 8,
) -> list[tuple[int, int, int, int]]:
    """根据屏幕边界计算多个窗口横向平铺矩形 (x, y, width, height)，自动避开菜单栏。"""
    if count <= 0:
        return []
    left, top, right, bottom = [int(v) for v in bounds]
    safe_top = max(top, 30)
    total_w = max(320, right - left)
    total_h = max(240, bottom - safe_top)

    if count == 1:
        w = min(1440, max(320, total_w - 40))
        x = left + (total_w - w) // 2
        return [(x, safe_top + 8, w, max(200, total_h - 16))]

    col_w = max(240, (total_w - gap * (count + 1)) // count)
    rects: list[tuple[int, int, int, int]] = []
    for idx in range(count):
        x = left + gap + idx * (col_w + gap)
        rects.append((x, safe_top, col_w, total_h))
    return rects


def _run_osascript(script: str, timeout: float = 3.0) -> tuple[bool, str, str]:
    """执行 AppleScript 并识别辅助功能权限拦截错误，绝不抛异常崩溃。"""
    global _ACCESSIBILITY_DENIED
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        return False, "", str(exc)

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    err_low = err.lower()
    if any(
        kw in err_low
        for kw in ("not allowed assistive access", "1002", "-1743", "not authorized")
    ):
        _ACCESSIBILITY_DENIED = True
    return proc.returncode == 0, out, err


def _read_ps_cmdlines() -> dict[int, str]:
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,command="],
            timeout=4,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="ignore")
        return _parse_ps_output(out)
    except Exception:
        return {}


def _snapshot_app_pids(cmdlines: dict[int, str], accounts: list[dict] = ACCOUNTS) -> dict[str, set[int]]:
    """根据 executable_path / process_name / app_name 匹配受控桌面应用（如 Antigravity）PID。"""
    targets: dict[str, set[int]] = {}
    app_accs = [a for a in accounts if a.get("kind") == "app"]
    for a in app_accs:
        key = str(a.get("process_name") or a.get("id") or "").lower()
        targets[key] = set()
    for pid, cmd in cmdlines.items():
        low = cmd.lower()
        for a in app_accs:
            key = str(a.get("process_name") or a.get("id") or "").lower()
            stem = key.replace(".exe", "")
            app_name = str(a.get("name") or "").lower()
            exec_path = str(a.get("executable_path") or "").lower()
            tokens = [t for t in (stem, app_name.split()[0] if app_name else "") if len(t) >= 3]
            if exec_path and exec_path.endswith(".app"):
                tokens.append(f"{exec_path}/")
            elif exec_path:
                tokens.append(exec_path)
            if any(t in low for t in tokens):
                targets[key].add(int(pid))
    return targets


def _read_mac_proc_create_times(pids: set[int]) -> dict[int, float]:
    """读取 macOS 指定 PID 的进程启动时间戳（失败时安全返回空字典）。"""
    if not pids:
        return {}
    pid_csv = ",".join(str(p) for p in sorted(pids))
    try:
        out = subprocess.check_output(
            ["ps", "-p", pid_csv, "-o", "pid=,lstart="],
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="ignore")
    except Exception:
        return {}
    ctimes: dict[int, float] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            dt = datetime.strptime(parts[1].strip(), "%a %b %d %H:%M:%S %Y")
            ctimes[pid] = dt.timestamp()
        except Exception:
            continue
    return ctimes


def _enum_mac_windows(pids: set[int]) -> list[dict]:
    """通过 System Events 枚举指定 PID 集合的可见窗口列表（无辅助功能权限时返回空）。"""
    if not pids:
        return []
    pid_csv = ", ".join(str(p) for p in sorted(pids))
    script = f'''
tell application "System Events"
    set outText to ""
    repeat with p in (every process whose unix id is in {{{pid_csv}}})
        set pidVal to unix id of p
        set idx to 0
        try
            repeat with w in (every window of p)
                set idx to idx + 1
                set wTitle to ""
                try
                    set wTitle to name of w as string
                end try
                if wTitle is not "" and wTitle does not contain "DevTools" then
                    set outText to outText & pidVal & "\t" & idx & "\t" & wTitle & linefeed
                end if
            end repeat
        end try
    end repeat
    return outText
end tell
'''
    ok, out, _ = _run_osascript(script, timeout=3.5)
    if not ok or not out:
        return []
    windows: list[dict] = []
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0].strip())
            idx = int(parts[1].strip())
        except ValueError:
            continue
        title = parts[2].strip()
        if not title:
            continue
        windows.append({
            "hwnd": pid * 1000 + idx,
            "pid": pid,
            "win_index": idx,
            "title": title,
            "key": f"{pid}:{idx}",
        })
    return windows


def _match_windows_to_accounts(
    accounts: Optional[list[dict]] = None,
    ps_reader: Callable[[], dict[int, str]] = _read_ps_cmdlines,
    win_enum_fn: Callable[[set[int]], list[dict]] = _enum_mac_windows,
    records_file: Optional[Path] = None,
    proc_ctime_reader: Optional[Callable[[set[int]], dict[int, float]]] = None,
) -> tuple[dict[str, dict], dict]:
    if accounts is None:
        accounts = ACCOUNTS
    cmdlines = ps_reader()
    classified = _classify_chrome_pids_mac(cmdlines, accounts=accounts)
    app_pids_map = _snapshot_app_pids(cmdlines, accounts=accounts)

    managed_app_pids: set[int] = set()
    for acc in accounts:
        if acc.get("kind") == "app" and acc.get("executable_path") and acc.get("proxy_inject"):
            key = str(acc.get("process_name") or acc["id"]).lower()
            managed_app_pids |= app_pids_map.get(key, set())
    ctime_fn = proc_ctime_reader or (
        _read_mac_proc_create_times if ps_reader is _read_ps_cmdlines else (lambda _p: {})
    )
    proc_ctimes = ctime_fn(managed_app_pids) if managed_app_pids else {}

    all_pids: set[int] = set(classified["unsafe_default_pids"])
    for pset in classified["isolated_pids"].values():
        all_pids |= pset
    for pset in classified["shared_pids"].values():
        all_pids |= pset
    for pset in app_pids_map.values():
        all_pids |= pset

    visible = win_enum_fn(all_pids)
    wins_by_acc: dict[str, list[dict]] = {a["id"]: [] for a in accounts}

    for aid, pset in classified["isolated_pids"].items():
        wins = [w for w in visible if w["pid"] in pset]
        for w in wins:
            _WIN_ACCOUNT_MAP[w["key"]] = aid
        wins_by_acc[aid] = wins

    shared_by_port: dict[int, list[dict]] = {}
    for acc in accounts:
        if acc.get("kind") == "chrome" and not acc.get("user_data_dir") and acc.get("port"):
            shared_by_port.setdefault(int(acc["port"]), []).append(acc)

    for port, accs in shared_by_port.items():
        pset = classified["shared_pids"].get(port, set())
        port_wins = [w for w in visible if w["pid"] in pset]
        default_acc = next(
            (a for a in accs if str(a.get("profile_dir") or "").lower() == "default"),
            accs[0],
        )
        specific_accs = [a for a in accs if a["id"] != default_acc["id"]]
        valid_ids = {a["id"] for a in accs}

        for w in port_wins:
            low_title = w["title"].lower()
            matched_id = None
            for sa in specific_accs:
                kws = [str(k).lower() for k in (sa.get("title_keywords") or []) if k]
                if kws and any(k in low_title for k in kws):
                    matched_id = sa["id"]
                    break
            if not matched_id:
                remembered = _WIN_ACCOUNT_MAP.get(w["key"])
                if remembered in valid_ids and remembered != default_acc["id"]:
                    matched_id = remembered
                else:
                    matched_id = default_acc["id"]
            _WIN_ACCOUNT_MAP[w["key"]] = matched_id
            wins_by_acc[matched_id].append(w)

    for acc in accounts:
        if acc.get("kind") == "app":
            key = str(acc.get("process_name") or acc["id"]).lower()
            pset = app_pids_map.get(key, set())
            wins_by_acc[acc["id"]] = [w for w in visible if w["pid"] in pset]

    managed_records = load_managed_app_records(records_file)
    mapping: dict[str, dict] = {}
    for acc in accounts:
        aid = acc["id"]
        wins = wins_by_acc.get(aid, [])
        app_proxy_state = ""
        app_proxy_warning = ""
        if acc.get("kind") == "app":
            key = str(acc.get("process_name") or aid).lower()
            pset = app_pids_map.get(key, set())
            running = bool(pset)
            pids = sorted(pset)
            rec = managed_records.get(aid)
            app_proxy_state, app_proxy_warning = evaluate_managed_app_state(
                acc, pset, cmdlines, rec, proc_ctimes
            )
            if app_proxy_state == "managed_ok" and rec and pset:
                existing_pids = {int(x) for x in (rec.get("tracked_pids") or []) if str(x).isdigit()}
                if not pset.issubset(existing_pids):
                    rec_updated = dict(rec)
                    rec_updated["tracked_pids"] = sorted(existing_pids | pset)
                    save_managed_app_record(aid, rec_updated, records_file=records_file)
            elif not running and rec and (time.time() - float(rec.get("launched_at") or 0.0) > 3.0):
                clear_managed_app_record(aid, records_file=records_file)
        elif acc.get("user_data_dir"):
            pset = classified["isolated_pids"].get(aid, set())
            running = bool(pset) or bool(wins)
            pids = sorted(pset)
        else:
            port = int(acc.get("port") or 0)
            pset = classified["shared_pids"].get(port, set())
            # 共用目录在未授权辅助功能枚举窗口时，无法区分哪个具体 Profile 已打开，优先以窗口为准，回退时仅 Default 视为活跃
            if wins:
                running = True
            elif _ACCESSIBILITY_DENIED and str(acc.get("profile_dir") or "").lower() == "default":
                running = bool(pset)
            else:
                running = False
            pids = sorted({w["pid"] for w in wins} or pset)

        mapping[aid] = {
            "id": aid,
            "name": acc.get("name", aid),
            "subtitle": acc.get("subtitle", ""),
            "region": acc.get("region", ""),
            "badge": acc.get("badge", ""),
            "badge_type": acc.get("badge_type", "info"),
            "badge_color": acc.get("badge_color", "#0369a1"),
            "flag": acc.get("flag", "🌐"),
            "channel": acc.get("channel", ""),
            "port": acc.get("port", 0),
            "kind": acc.get("kind", "chrome"),
            "start_url": acc.get("start_url", ""),
            "env_mode": acc.get("env_mode")
            or ("app" if acc.get("kind") == "app" else ("isolated" if acc.get("user_data_dir") else "chrome_profile")),
            "user_data_dir": acc.get("user_data_dir") or "",
            "profile_dir": acc.get("profile_dir") or "",
            "reuse_account_id": acc.get("reuse_account_id") or "",
            "taskbar_color": acc.get("taskbar_color", ""),
            "taskbar_border": acc.get("taskbar_border", ""),
            "taskbar_num": acc.get("taskbar_num", ""),
            "taskbar_sub": acc.get("taskbar_sub", ""),
            "process_name": acc.get("process_name", ""),
            "executable_path": acc.get("executable_path") or "",
            "app_args": acc.get("app_args") or [],
            "proxy_inject": bool(acc.get("proxy_inject")),
            "app_proxy_state": app_proxy_state,
            "app_proxy_warning": app_proxy_warning,
            "running": running,
            "window_count": len(wins) if wins else (1 if running else 0),
            "hwnd": wins[0]["hwnd"] if wins else (pids[0] * 1000 + 1 if running and pids else None),
            "all_hwnds": [int(w["hwnd"]) for w in wins],
            "pids": pids,
            "windows": wins,
            "window_title": sanitize_title(wins[0]["title"]) if wins else "",
        }
    return mapping, classified


def get_accounts_status() -> list[dict]:
    mapping, _ = _match_windows_to_accounts()
    return [mapping[acc["id"]] for acc in ACCOUNTS]


def _focus_mac_window(pid: int, win_index: int = 1) -> tuple[bool, str]:
    script = f'''
tell application "System Events"
    set targetProc to first process whose unix id is {int(pid)}
    set frontmost of targetProc to true
    if (count of windows of targetProc) >= {int(win_index)} then
        perform action "AXRaise" of window {int(win_index)} of targetProc
    end if
end tell
'''
    ok, _out, err = _run_osascript(script, timeout=3.0)
    return ok, err


def _resolve_mac_launch_target(exec_str: str) -> tuple[Optional[Path], Optional[Path], str]:
    """将 macOS .app 包或直接二进制路径解析为可直接通过 Popen 注入环境变量的执行路径。"""
    p = Path(exec_str)
    if not p.exists():
        return None, None, f"未找到软件程序文件：{p}"
    if p.suffix.lower() == ".app":
        _dname, _pname, binary_path = _read_macos_app_bundle(p)
        bin_path = Path(binary_path) if binary_path else (p / "Contents" / "MacOS" / p.stem)
        if not bin_path.exists():
            macos_dir = p / "Contents" / "MacOS"
            if macos_dir.is_dir():
                cands = [x for x in sorted(macos_dir.iterdir()) if x.is_file() and os.access(x, os.X_OK)]
                if cands:
                    bin_path = cands[0]
        if not bin_path.exists():
            return None, None, f"未能从应用包中定位可执行文件：{p}"
        return bin_path, bin_path.parent, ""
    return p, p.parent, ""


def _launch_desktop_app_mac(
    acc: dict,
    cur: dict,
    channel_snapshot: Optional[dict] = None,
    port_check_fn: Callable[[int], bool] = is_port_listening,
    popen_fn: Callable = subprocess.Popen,
    records_file: Optional[Path] = None,
    ps_reader: Callable[[], dict[int, str]] = _read_ps_cmdlines,
) -> dict:
    acc_id = acc["id"]
    exec_str = str(acc.get("executable_path") or "").strip()
    proxy_inject = bool(acc.get("proxy_inject")) and bool(exec_str)
    port = int(acc.get("port") or 0)

    if proxy_inject:
        guard_err = check_channel_launch_guard(
            acc, channel_snapshot, port_check_fn, is_app=True
        )
        if guard_err:
            return guard_err
        if cur.get("running"):
            if cur.get("app_proxy_state") in ("unsafe_external", "port_mismatch"):
                return {
                    "ok": False,
                    "error": cur.get("app_proxy_warning")
                    or f"检测到「{acc['name']}」未通过当前安全通道运行，为防裸连已拦截，请先关闭旧窗口再由总控台启动",
                }
            pids = cur.get("pids") or []
            wins = cur.get("windows") or []
            win_idx = wins[0]["win_index"] if wins else 1
            if pids:
                ok, _err = _focus_mac_window(pids[0], win_idx)
                if ok:
                    return {"ok": True, "action": "focused", "message": f"已将 {acc['name']} 切到最前"}
            return {"ok": True, "action": "focused", "message": f"{acc['name']} 已在后台通过安全通道运行"}
    else:
        pids = cur.get("pids") or []
        if pids:
            wins = cur.get("windows") or []
            win_idx = wins[0]["win_index"] if wins else 1
            ok, _err = _focus_mac_window(pids[0], win_idx)
            if ok:
                return {"ok": True, "action": "focused", "message": f"已将 {acc['name']} 切到最前"}
            if _ACCESSIBILITY_DENIED:
                return {
                    "ok": False,
                    "error": "需要授权终端的「辅助功能」权限才能自动切窗（系统设置 → 隐私与安全性 → 辅助功能）",
                }
        if not exec_str:
            return {"ok": False, "error": f"{acc['name']}当前未运行，请手动启动"}

    bin_path, cwd_dir, err_msg = _resolve_mac_launch_target(exec_str)
    if err_msg or bin_path is None:
        return {"ok": False, "error": err_msg or "未找到软件程序文件"}

    app_bundle = Path(exec_str) if exec_str.lower().endswith(".app") else bin_path
    launch_args = build_app_launch_args(
        app_bundle,
        port,
        extra_args=acc.get("app_args") or [],
        proxy_inject=proxy_inject,
    )
    launch_env = build_app_proxy_env(port, acc_id) if proxy_inject else None
    try:
        proc = popen_fn(
            [str(bin_path), *launch_args],
            cwd=str(cwd_dir or bin_path.parent),
            env=launch_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:
        return {"ok": False, "error": f"启动软件失败：{exc}"}

    root_pid = int(getattr(proc, "pid", 0) or 0)
    launched_at = time.time()
    tracked: set[int] = {root_pid} if root_pid > 0 else set()
    if popen_fn is subprocess.Popen:
        time.sleep(0.8)
        key = str(acc.get("process_name") or acc_id).lower()
        tracked |= _snapshot_app_pids(ps_reader(), accounts=[acc]).get(key, set())

    if proxy_inject:
        save_managed_app_record(
            acc_id,
            {
                "port": port,
                "channel": acc.get("channel", ""),
                "process_name": acc.get("process_name", bin_path.name),
                "executable_path": exec_str,
                "root_pid": root_pid,
                "tracked_pids": sorted(tracked),
                "launched_at": launched_at,
            },
            records_file=records_file,
        )
        append_log(f"已通过安全通道 {port} 启动桌面软件 {acc['name']}")
        return {
            "ok": True,
            "action": "launched",
            "message": f"已通过 {acc.get('region', '')}（端口 {port}）安全启动 {acc['name']}",
        }
    return {"ok": True, "action": "launched", "message": f"已启动 {acc['name']}"}


def launch_or_focus(
    acc_id: str,
    channel_snapshot: Optional[dict] = None,
    port_check_fn: Callable[[int], bool] = is_port_listening,
    chrome_exe: Path = CHROME_EXE,
    popen_fn: Callable = subprocess.Popen,
    records_file: Optional[Path] = None,
    accounts: Optional[list[dict]] = None,
    ps_reader: Callable[[], dict[int, str]] = _read_ps_cmdlines,
    win_enum_fn: Callable[[set[int]], list[dict]] = _enum_mac_windows,
) -> dict:
    """macOS 安全拉起或聚焦账号窗口；严格执行防裸连与防串线门禁。"""
    accs_list = ACCOUNTS if accounts is None else accounts
    acc = next((a for a in accs_list if a["id"] == acc_id), None)
    if not acc:
        return {"ok": False, "error": "未找到该账号配置"}

    mapping, classified = _match_windows_to_accounts(
        accounts=accs_list,
        ps_reader=ps_reader,
        win_enum_fn=win_enum_fn,
        records_file=records_file,
    )
    cur = mapping.get(acc_id, {})

    if acc.get("kind") == "app":
        return _launch_desktop_app_mac(
            acc,
            cur,
            channel_snapshot=channel_snapshot,
            port_check_fn=port_check_fn,
            popen_fn=popen_fn,
            records_file=records_file,
            ps_reader=ps_reader,
        )

    guard_err = check_channel_launch_guard(
        acc, channel_snapshot, port_check_fn, is_app=False
    )
    if guard_err:
        return guard_err

    unsafe_err = check_chrome_unsafe_default_guard(acc, classified["unsafe_default_pids"])
    if unsafe_err:
        return unsafe_err

    port = int(acc.get("port") or 0)
    if cur.get("windows"):
        w0 = cur["windows"][0]
        if acc.get("start_url") and chrome_exe.exists():
            try:
                subprocess.Popen(
                    [str(chrome_exe), *(acc.get("launch_args") or [])],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                time.sleep(0.4)
            except Exception:
                pass
            _focus_mac_window(w0["pid"], w0["win_index"])
            return {"ok": True, "action": "opened_url", "message": f"已在 {acc['name']} 窗口打开目标页面"}
        ok, _err = _focus_mac_window(w0["pid"], w0["win_index"])
        if ok:
            return {"ok": True, "action": "focused", "message": f"已把 {acc['name']} 窗口拉到屏幕最前"}
        if _ACCESSIBILITY_DENIED:
            return {
                "ok": False,
                "error": "窗口已打开，但需要开启终端的「辅助功能」权限才能自动切到最前（系统设置 → 隐私与安全性 → 辅助功能）",
            }

    if not chrome_exe.exists():
        return {"ok": False, "error": f"未找到本机 Chrome 浏览器程序（{chrome_exe}）"}

    if acc.get("user_data_dir"):
        os.makedirs(str(acc["user_data_dir"]), exist_ok=True)

    try:
        subprocess.Popen(
            [str(chrome_exe), *(acc.get("launch_args") or [])],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:
        return {"ok": False, "error": f"启动窗口失败：{exc}"}

    append_log(f"已通过安全通道 {port} 启动 {acc['name']}")
    time.sleep(1.2)
    mapping_after, _ = _match_windows_to_accounts()
    wins_after = mapping_after.get(acc_id, {}).get("windows") or []
    if wins_after:
        _focus_mac_window(wins_after[0]["pid"], wins_after[0]["win_index"])
    return {"ok": True, "action": "launched", "message": f"已为你打开 {acc['name']} 独立窗口"}


def get_foreground_account() -> dict:
    """获取当前 macOS 前台应用窗口，判断是否属于托管 Chrome 账号并返回屏幕矩形。"""
    script = '''
tell application "System Events"
    set fp to first process whose frontmost is true
    set pidVal to unix id of fp
    set wTitle to ""
    set posText to "0, 30"
    set sizeText to "1200, 800"
    try
        if (count of windows of fp) > 0 then
            set fw to window 1 of fp
            set wTitle to name of fw as string
            set p to position of fw
            set s to size of fw
            set posText to (item 1 of p as string) & "," & (item 2 of p as string)
            set sizeText to (item 1 of s as string) & "," & (item 2 of s as string)
        end if
    end try
    return (pidVal as string) & "\t" & wTitle & "\t" & posText & "\t" & sizeText
end tell
'''
    ok, out, _err = _run_osascript(script, timeout=1.5)
    if not ok or not out:
        return {"active": False, "acc_id": None}

    parts = out.split("\t")
    if len(parts) < 4:
        return {"active": False, "acc_id": None}
    try:
        fg_pid = int(parts[0].strip())
        fg_title = parts[1].strip()
        px, py = [int(float(v.strip())) for v in parts[2].split(",")[:2]]
        sw, sh = [int(float(v.strip())) for v in parts[3].split(",")[:2]]
    except Exception:
        return {"active": False, "acc_id": None}

    chrome_accs = [a for a in ACCOUNTS if a.get("kind") == "chrome"]
    mapping, _ = _match_windows_to_accounts()

    # 1. 先按窗口列表中匹配的 (pid, title) 识别
    matched_id = None
    for acc in chrome_accs:
        aid = acc["id"]
        for w in mapping.get(aid, {}).get("windows") or []:
            if w["pid"] == fg_pid and (not fg_title or w["title"] == fg_title):
                matched_id = aid
                break
        if matched_id:
            break

    # 2. 若窗口标题暂不可读，仅对唯一 PID 的独立目录账号按 PID 归属
    if not matched_id:
        for acc in chrome_accs:
            if acc.get("user_data_dir") and fg_pid in (mapping.get(acc["id"], {}).get("pids") or []):
                matched_id = acc["id"]
                break

    if not matched_id:
        return {"active": False, "acc_id": None}

    return {
        "active": True,
        "acc_id": matched_id,
        "hwnd": fg_pid,
        "rect": [px, py, px + sw, py + sh],
    }


def _get_mac_screen_bounds() -> tuple[int, int, int, int]:
    ok, out, _ = _run_osascript('tell application "Finder" to get bounds of window of desktop', timeout=2.0)
    if ok and out:
        try:
            vals = [int(float(x.strip())) for x in out.split(",")]
            if len(vals) == 4:
                return vals[0], vals[1], vals[2], vals[3]
        except Exception:
            pass
    return 0, 30, 1440, 900


def separate_account_windows() -> dict:
    """将 macOS 上已打开的托管 Chrome 账号窗口横向并排铺开。"""
    mapping, _ = _match_windows_to_accounts()
    chrome_accs = [a for a in ACCOUNTS if a.get("kind") == "chrome"]
    opened: list[tuple[str, str, int, int]] = []
    seen_keys: set[tuple[int, int]] = set()
    for acc in chrome_accs:
        aid = acc["id"]
        wins = mapping.get(aid, {}).get("windows") or []
        if wins:
            w0 = wins[0]
            k = (w0["pid"], w0["win_index"])
            if k not in seen_keys:
                seen_keys.add(k)
                opened.append((aid, acc.get("name", aid), w0["pid"], w0["win_index"]))

    if not opened:
        if _ACCESSIBILITY_DENIED:
            return {
                "ok": False,
                "error": "需要开启终端的「辅助功能」权限才能读取和排列窗口（系统设置 → 隐私与安全性 → 辅助功能）",
            }
        return {"ok": False, "error": "当前没有已打开的账号窗口，请先打开对应账号窗口"}

    bounds = _get_mac_screen_bounds()
    rects = _compute_tile_rects(bounds, len(opened), gap=8)
    failed = False
    for (aid, _lbl, pid, win_idx), (x, y, w, h) in zip(opened, rects):
        script = f'''
tell application "System Events"
    set targetProc to first process whose unix id is {int(pid)}
    if (count of windows of targetProc) >= {int(win_idx)} then
        set position of window {int(win_idx)} of targetProc to {{{x}, {y}}}
        set size of window {int(win_idx)} of targetProc to {{{w}, {h}}}
    end if
end tell
'''
        ok, _out, _err = _run_osascript(script, timeout=3.0)
        if not ok:
            failed = True

    if failed and _ACCESSIBILITY_DENIED:
        return {
            "ok": False,
            "error": "排列窗口被 macOS 拦截：请到「系统设置 → 隐私与安全性 → 辅助功能」勾选当前终端或 Python 后重试",
        }

    names = "、".join(x[1] for x in opened)
    missing = [a.get("name", a["id"]) for a in chrome_accs if not any(o[0] == a["id"] for o in opened)]
    msg = f"已将 {names} 窗口横向分开摆放"
    if missing:
        msg += f"（{'、'.join(missing)} 当前未打开）"
    return {"ok": True, "separated": [o[0] for o in opened], "message": msg}


def sync_taskbar_groups(force: bool = False) -> dict:
    """macOS Dock 按独立目录自动分离，无需 Win32 任务栏强拆。"""
    return {"ok": True, "updated": 0, "skipped": True, "reason": "macOS 无需任务栏强拆分组"}


def run_health_check() -> list[dict]:
    """执行 macOS 系统防呆安全体检（只读，绝不修改任何浏览器档案）。"""
    checks: list[dict] = []

    ls_plist = Path(
        os.path.expanduser(
            "~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist"
        )
    )
    default_bundle = ""
    if ls_plist.exists():
        try:
            with ls_plist.open("rb") as f:
                plist_data = plistlib.load(f)
            default_bundle = _detect_mac_default_browser_from_plist(plist_data)
        except Exception:
            pass

    if "chrome" in default_bundle:
        checks.append({
            "id": "default_browser",
            "level": "warning",
            "title": "建议把 Mac 默认浏览器设为 Safari 或 Edge",
            "detail": "当前默认浏览器是 Google Chrome，外部链接可能误拉起未走专线的账号窗口。",
        })
    else:
        browser_label = "Safari / 非 Chrome" if not default_bundle else default_bundle
        checks.append({
            "id": "default_browser",
            "level": "ok",
            "title": "系统默认浏览器隔离安全",
            "detail": f"当前默认浏览器为 {browser_label}，外部链接不会误拉起养号 Chrome。",
        })

    legacy_rules = HEALTH_CHECK_CFG.get("legacy_profile_warnings") or []
    local_state = DEFAULT_CHROME_USER_DATA / "Local State"
    if legacy_rules and local_state.exists():
        try:
            d = json.loads(local_state.read_text(encoding="utf-8"))
            info_cache = d.get("profile", {}).get("info_cache", {})
            for rule in legacy_rules:
                pdir = str(rule.get("profile_dir") or "")
                kws = [str(k).lower() for k in (rule.get("match_keywords") or [])]
                p_info = info_cache.get(pdir)
                if p_info and any(
                    k in str(p_info.get("user_name", "")).lower()
                    or k in str(p_info.get("name", "")).lower()
                    for k in kws
                ):
                    checks.append({
                        "id": f"legacy_{pdir}",
                        "level": "warning",
                        "title": str(rule.get("title") or f"默认 Chrome 中存在跨区旧档案 {pdir}"),
                        "detail": str(rule.get("detail") or "请勿误点该旧档案，确认无用后再手动清理。"),
                    })
        except Exception:
            pass

    mapping, classified = _match_windows_to_accounts()
    chrome_count = sum(1 for a in ACCOUNTS if a.get("kind") == "chrome")
    managed_app_count = sum(
        1 for a in ACCOUNTS if a.get("kind") == "app" and a.get("executable_path") and a.get("proxy_inject")
    )
    pin_only_count = sum(
        1 for a in ACCOUNTS if a.get("kind") == "app" and not (a.get("executable_path") and a.get("proxy_inject"))
    )
    for aid, info in mapping.items():
        if info.get("app_proxy_state") in ("unsafe_external", "port_mismatch"):
            checks.append({
                "id": f"unsafe_app_{aid}",
                "level": "alert",
                "title": f"桌面软件「{info.get('name', aid)}」存在裸连或端口不一致风险",
                "detail": str(info.get("app_proxy_warning") or "请先关闭旧窗口再由总控台重新带代理启动。"),
            })

    if classified["unsafe_default_pids"]:
        checks.append({
            "id": "unsafe_chrome",
            "level": "alert",
            "title": "发现未绑定安全代理的默认 Chrome 进程",
            "detail": "当前有普通 Chrome 没走指定家宽端口，请关闭它以防共用目录账号串线。",
        })
    elif chrome_count > 0:
        parts = []
        if managed_app_count:
            parts.append(f"{managed_app_count} 个桌面软件已启用后台代理启动")
        if pin_only_count:
            parts.append(f"{pin_only_count} 个桌面软件仅作窗口归组")
        note = f"（另有 {'，'.join(parts)}）" if parts else ""
        checks.append({
            "id": "unsafe_chrome",
            "level": "ok",
            "title": "所有在跑账号浏览器窗口均走指定家宽",
            "detail": f"未发现脱轨或裸连的账号浏览器进程{note}。",
        })

    if _ACCESSIBILITY_DENIED:
        checks.append({
            "id": "macos_accessibility",
            "level": "warning",
            "title": "尚未授予「辅助功能」窗口控制权限",
            "detail": "请在「系统设置 → 隐私与安全性 → 辅助功能」中勾选当前终端/Python，以启用一键置顶切窗、并排分屏和顶部身份提示条。",
        })

    return checks


def close_channel_windows(
    ch_id: str,
    include_apps: bool = False,
    account_ids: Optional[list[str]] = None,
    accounts: Optional[list[dict]] = None,
    ps_reader: Optional[Callable[[], dict[int, str]]] = None,
    kill_fn: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """优雅关闭 macOS 上指定通道选中的账号窗口或托管桌面软件（发 SIGTERM，绝不误杀其他通道）。"""
    acc_list = list(accounts if accounts is not None else ACCOUNTS)
    wanted_ids = {str(x) for x in (account_ids or []) if str(x).strip()}
    targets: list[dict] = []
    for acc in acc_list:
        if acc.get("channel") != ch_id:
            continue
        if wanted_ids:
            if acc.get("id") not in wanted_ids:
                continue
        elif not include_apps and acc.get("kind") != "chrome":
            continue
        targets.append(acc)

    if not targets:
        return {
            "ok": True,
            "channel": ch_id,
            "closed_accounts": [],
            "closed_windows": 0,
            "message": "该通道下没有需要关闭的目标窗口",
        }

    cmdlines = ps_reader() if ps_reader is not None else _read_ps_cmdlines()
    classified = _classify_chrome_pids_mac(cmdlines, accounts=acc_list)
    app_pids_map = _snapshot_app_pids(cmdlines, accounts=acc_list)
    do_kill = kill_fn if kill_fn is not None else os.kill

    closed_accounts: list[str] = []
    closed_names: list[str] = []
    closed_windows = 0

    for acc in targets:
        aid = acc["id"]
        target_pids: set[int] = set()
        if acc.get("kind") == "app":
            exe_key = str(acc.get("process_name") or "").lower()
            target_pids = set(app_pids_map.get(exe_key, set()))
        else:
            iso = classified.get("isolated_pids", {}).get(aid) or set()
            if iso:
                target_pids = set(iso)
            else:
                prof = str(acc.get("profile_dir") or "").strip()
                shared_port_pids = classified.get("shared_pids", {}).get(int(acc.get("port") or 0)) or set()
                if prof and shared_port_pids:
                    target_pids = {
                        pid
                        for pid in shared_port_pids
                        if f"--profile-directory={prof}" in str(cmdlines.get(pid) or "")
                    }
        sent = 0
        for pid in sorted(target_pids):
            try:
                do_kill(int(pid), signal.SIGTERM)
                sent += 1
            except Exception:
                continue
        if acc.get("kind") == "app" and sent > 0:
            try:
                clear_managed_app_record(aid)
            except Exception:
                pass
        if sent > 0:
            closed_windows += sent
            closed_accounts.append(aid)
            closed_names.append(str(acc.get("name") or aid))

    if closed_accounts:
        msg = f"已发送关闭指令：{'、'.join(closed_names)}（共 {closed_windows} 个进程）"
        append_log(f"[{ch_id}] {msg}")
    else:
        msg = "所选账号当前没有打开中的进程"
    return {
        "ok": True,
        "channel": ch_id,
        "closed_accounts": closed_accounts,
        "closed_windows": closed_windows,
        "message": msg,
    }
