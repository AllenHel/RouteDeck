# -*- coding: utf-8 -*-
"""Windows 浏览器窗口探测、一键置顶聚焦、防呆启动与系统体检实现（L2 跨平台适配层）。"""

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes
    import json
    import os
    from pathlib import Path
    import subprocess
    import time
    from typing import Callable, Optional
    import winreg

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
    from . import desktop_apps, taskbar
    from .window_common import (
        check_channel_launch_guard,
        check_chrome_unsafe_default_guard,
        sanitize_title,
    )

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32

    _CMDLINE_CACHE: dict[int, str] = {}
    _PROC_CTIME_CACHE: dict[int, float] = {}
    _HWND_ACCOUNT_MAP: dict[int, str] = {}

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]


    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]


    _sanitize_title = sanitize_title


    def _snapshot_target_pids() -> dict[str, set[int]]:
        """使用 Win32 Toolhelp 快照毫秒级获取目标进程 PID。"""
        app_names = {
            str(a.get("process_name") or "").lower()
            for a in ACCOUNTS
            if a.get("kind") == "app" and a.get("process_name")
        }
        targets: dict[str, set[int]] = {"chrome.exe": set()}
        for name in app_names:
            targets[name] = set()

        snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return targets
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    exe_lower = entry.szExeFile.lower()
                    if exe_lower in targets:
                        targets[exe_lower].add(int(entry.th32ProcessID))
                    if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            _kernel32.CloseHandle(snap)
        return targets


    def _refresh_cmdline_cache(target_pids: set[int]) -> dict[int, str]:
        """仅对新出现的目标 PID 批量查询一次命令行与创建时间，避免高频轮询开销。"""
        for pid in [p for p in _CMDLINE_CACHE if p not in target_pids]:
            _CMDLINE_CACHE.pop(pid, None)
            _PROC_CTIME_CACHE.pop(pid, None)

        missing = sorted(pid for pid in target_pids if pid not in _CMDLINE_CACHE)
        if missing:
            pid_list = ",".join(str(p) for p in missing)
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.ProcessId -in @({pid_list}) }} | "
                "Select-Object ProcessId, CommandLine, "
                "@{n='CreateTs';e={ if ($_.CreationDate) { ([DateTimeOffset]$_.CreationDate).ToUnixTimeMilliseconds() / 1000.0 } else { 0 } }} | "
                "ConvertTo-Json -Compress"
            )
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                out = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    timeout=6,
                    creationflags=creationflags,
                    stderr=subprocess.DEVNULL,
                ).decode("utf-8", errors="ignore").strip()
                if out:
                    parsed = json.loads(out)
                    if isinstance(parsed, dict):
                        parsed = [parsed]
                    for item in parsed or []:
                        pid = int(item.get("ProcessId", 0))
                        _CMDLINE_CACHE[pid] = str(item.get("CommandLine") or "")
                        try:
                            _PROC_CTIME_CACHE[pid] = float(item.get("CreateTs") or 0.0)
                        except (TypeError, ValueError):
                            _PROC_CTIME_CACHE[pid] = 0.0
            except Exception:
                pass
            for pid in missing:
                _CMDLINE_CACHE.setdefault(pid, "")
                _PROC_CTIME_CACHE.setdefault(pid, 0.0)
        return {pid: _CMDLINE_CACHE.get(pid, "") for pid in target_pids}


    def _enum_visible_windows(filter_pids: set[int]) -> list[dict]:
        """使用 user32 枚举指定 PID 集合下的可见顶层窗口。"""
        results: list[dict] = []
        if not filter_pids:
            return results

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            if not _user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid_int = int(pid.value)
            if pid_int not in filter_pids:
                return True
            length = _user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or "DevTools" in title:
                return True
            results.append({"hwnd": int(hwnd), "pid": pid_int, "title": title})
            return True

        _user32.EnumWindows(WNDENUMPROC(callback), 0)
        return results


    def _focus_hwnd(hwnd: int) -> bool:
        """将指定窗口恢复并拉到前台最上方（支持绕过窗口折叠）。"""
        SW_RESTORE = 9
        try:
            if _user32.IsIconic(hwnd):
                _user32.ShowWindow(hwnd, SW_RESTORE)
            fg = _user32.GetForegroundWindow()
            cur_tid = _kernel32.GetCurrentThreadId()
            fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
            if fg_tid and fg_tid != cur_tid:
                _user32.AttachThreadInput(cur_tid, fg_tid, True)
                _user32.BringWindowToTop(hwnd)
                _user32.SetForegroundWindow(hwnd)
                _user32.AttachThreadInput(cur_tid, fg_tid, False)
            else:
                _user32.BringWindowToTop(hwnd)
                _user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False


    def _classify_chrome_pids(cmdlines: dict[int, str]) -> dict:
        isolated_specs = [
            (a["id"], os.path.normpath(str(a["user_data_dir"])).lower())
            for a in ACCOUNTS
            if a.get("kind") == "chrome" and a.get("user_data_dir")
        ]
        shared_ports = {
            int(a["port"])
            for a in ACCOUNTS
            if a.get("kind") == "chrome" and not a.get("user_data_dir") and a.get("port")
        }

        isolated_pids: dict[str, set[int]] = {aid: set() for aid, _ in isolated_specs}
        shared_pids: dict[int, set[int]] = {p: set() for p in shared_ports}
        unsafe_default_pids: set[int] = set()

        for pid, cmd in cmdlines.items():
            if not cmd:
                continue
            low = cmd.lower()
            if "--type=" in low:
                continue
            matched_isolated = False
            for aid, norm_dir in isolated_specs:
                if norm_dir and norm_dir in low.replace("/", "\\"):
                    isolated_pids[aid].add(pid)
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
                    shared_pids[matched_port].add(pid)
                elif shared_ports:
                    unsafe_default_pids.add(pid)

        return {
            "isolated_pids": isolated_pids,
            "shared_pids": shared_pids,
            "unsafe_default_pids": unsafe_default_pids,
        }


    def _match_windows_to_accounts() -> tuple[dict[str, dict], dict]:
        pids_map = _snapshot_target_pids()
        chrome_pids = pids_map.get("chrome.exe", set())
        managed_app_pids: set[int] = set()
        for acc in ACCOUNTS:
            if acc.get("kind") == "app" and acc.get("executable_path") and acc.get("proxy_inject"):
                exe_key = str(acc.get("process_name") or "").lower()
                managed_app_pids |= pids_map.get(exe_key, set())
        cmdlines = _refresh_cmdline_cache(chrome_pids | managed_app_pids)
        classified = _classify_chrome_pids({pid: cmdlines.get(pid, "") for pid in chrome_pids})

        all_main_pids = set(classified["unsafe_default_pids"])
        for pset in classified["isolated_pids"].values():
            all_main_pids |= pset
        for pset in classified["shared_pids"].values():
            all_main_pids |= pset
        for exe_key, pset in pids_map.items():
            if exe_key != "chrome.exe":
                all_main_pids |= pset

        visible = _enum_visible_windows(all_main_pids)

        for old_hwnd in [h for h in _HWND_ACCOUNT_MAP if not _user32.IsWindow(h)]:
            _HWND_ACCOUNT_MAP.pop(old_hwnd, None)

        wins_by_acc: dict[str, list[dict]] = {a["id"]: [] for a in ACCOUNTS}

        # 1. 独立目录账号窗口
        for aid, pset in classified["isolated_pids"].items():
            wins = [w for w in visible if w["pid"] in pset]
            for w in wins:
                _HWND_ACCOUNT_MAP[w["hwnd"]] = aid
            wins_by_acc[aid] = wins

        # 2. 共用默认 Chrome 目录但不同 Profile 的账号窗口
        shared_by_port: dict[int, list[dict]] = {}
        for acc in ACCOUNTS:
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
                hwnd = w["hwnd"]
                low_title = w["title"].lower()
                matched_id = None
                for sa in specific_accs:
                    kws = [str(k).lower() for k in (sa.get("title_keywords") or []) if k]
                    if kws and any(k in low_title for k in kws):
                        matched_id = sa["id"]
                        break
                if not matched_id:
                    remembered = _HWND_ACCOUNT_MAP.get(hwnd)
                    if remembered in valid_ids and remembered != default_acc["id"]:
                        matched_id = remembered
                    else:
                        matched_id = default_acc["id"]
                _HWND_ACCOUNT_MAP[hwnd] = matched_id
                wins_by_acc[matched_id].append(w)

        # 3. 桌面应用窗口
        for acc in ACCOUNTS:
            if acc.get("kind") == "app":
                exe_key = str(acc.get("process_name") or "").lower()
                pset = pids_map.get(exe_key, set())
                wins_by_acc[acc["id"]] = [w for w in visible if w["pid"] in pset]

        managed_records = load_managed_app_records()
        mapping: dict[str, dict] = {}
        for acc in ACCOUNTS:
            aid = acc["id"]
            wins = wins_by_acc.get(aid, [])
            app_proxy_state = ""
            app_proxy_warning = ""
            if acc.get("kind") == "app":
                exe_key = str(acc.get("process_name") or "").lower()
                pset = pids_map.get(exe_key, set())
                running = bool(pset)
                rec = managed_records.get(aid)
                app_proxy_state, app_proxy_warning = evaluate_managed_app_state(
                    acc, pset, cmdlines, rec, _PROC_CTIME_CACHE
                )
                if app_proxy_state == "managed_ok" and rec and pset:
                    existing_pids = {int(x) for x in (rec.get("tracked_pids") or []) if str(x).isdigit()}
                    if not pset.issubset(existing_pids):
                        rec_updated = dict(rec)
                        rec_updated["tracked_pids"] = sorted(existing_pids | pset)
                        save_managed_app_record(aid, rec_updated)
                elif not running and rec and (time.time() - float(rec.get("launched_at") or 0.0) > 3.0):
                    clear_managed_app_record(aid)
            elif acc.get("user_data_dir"):
                running = bool(classified["isolated_pids"].get(aid)) or bool(wins)
            else:
                running = bool(wins)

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
                "window_count": len(wins),
                "hwnd": wins[0]["hwnd"] if wins else None,
                "all_hwnds": [int(w["hwnd"]) for w in wins],
                "window_title": sanitize_title(wins[0]["title"]) if wins else "",
            }
        return mapping, classified


    def get_accounts_status() -> list[dict]:
        mapping, _ = _match_windows_to_accounts()
        return [mapping[acc["id"]] for acc in ACCOUNTS]


    def _launch_desktop_app(
        acc: dict,
        cur: dict,
        channel_snapshot: Optional[dict] = None,
        port_check_fn: Callable[[int], bool] = is_port_listening,
        popen_fn: Callable = subprocess.Popen,
        records_file: Optional[Path] = None,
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
                if cur.get("hwnd"):
                    _focus_hwnd(cur["hwnd"])
                    return {"ok": True, "action": "focused", "message": f"已将 {acc['name']} 切到最前"}
                return {"ok": True, "action": "focused", "message": f"{acc['name']} 已在后台通过安全通道运行"}
        else:
            if cur.get("hwnd"):
                _focus_hwnd(cur["hwnd"])
                return {"ok": True, "action": "focused", "message": f"已将 {acc['name']} 切到最前"}
            if not exec_str:
                return {"ok": False, "error": f"{acc['name']}当前未运行，请手动启动"}

        if exec_str.lower().endswith(".lnk"):
            res = desktop_apps.resolve_desktop_app_path(exec_str, platform_name="windows")
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "无法解析快捷方式")}
            exec_str = str(res.get("executable_path") or "")

        exec_path = Path(exec_str)
        if not exec_path.exists():
            return {"ok": False, "error": f"未找到软件程序文件：{exec_path}"}

        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        launch_args = build_app_launch_args(
            exec_path,
            port,
            extra_args=acc.get("app_args") or [],
            proxy_inject=proxy_inject,
        )
        launch_env = build_app_proxy_env(port, acc_id) if proxy_inject else None
        try:
            proc = popen_fn(
                [str(exec_path), *launch_args],
                cwd=str(exec_path.parent),
                env=launch_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            return {"ok": False, "error": f"启动软件失败：{exc}"}

        root_pid = int(getattr(proc, "pid", 0) or 0)
        launched_at = time.time()
        tracked: set[int] = {root_pid} if root_pid > 0 else set()
        if popen_fn is subprocess.Popen:
            time.sleep(0.6)
            exe_key = str(acc.get("process_name") or exec_path.name).lower()
            tracked |= _snapshot_target_pids().get(exe_key, set())
            mapping_after, _ = _match_windows_to_accounts()
            hwnd_after = mapping_after.get(acc_id, {}).get("hwnd")
            if hwnd_after:
                _focus_hwnd(hwnd_after)

        if proxy_inject:
            save_managed_app_record(
                acc_id,
                {
                    "port": port,
                    "channel": acc.get("channel", ""),
                    "process_name": acc.get("process_name", exec_path.name),
                    "executable_path": str(exec_path),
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
        popen_fn: Callable = subprocess.Popen,
        records_file: Optional[Path] = None,
    ) -> dict:
        """安全拉起或聚焦指定账号窗口；绝不允许在通道离线或串线风险下启动。"""
        acc = next((a for a in ACCOUNTS if a["id"] == acc_id), None)
        if not acc:
            return {"ok": False, "error": "未找到该账号配置"}

        mapping, classified = _match_windows_to_accounts()
        cur = mapping.get(acc_id, {})

        if acc.get("kind") == "app":
            return _launch_desktop_app(
                acc,
                cur,
                channel_snapshot=channel_snapshot,
                port_check_fn=port_check_fn,
                popen_fn=popen_fn,
                records_file=records_file,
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
        if cur.get("hwnd"):
            if acc.get("start_url") and CHROME_EXE.exists():
                creationflags = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                )
                try:
                    subprocess.Popen(
                        [str(CHROME_EXE), *(acc.get("launch_args") or [])],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=creationflags,
                    )
                    time.sleep(0.4)
                except Exception:
                    pass
                _focus_hwnd(cur["hwnd"])
                sync_taskbar_groups()
                return {"ok": True, "action": "opened_url", "message": f"已在 {acc['name']} 窗口打开目标页面"}
            _focus_hwnd(cur["hwnd"])
            sync_taskbar_groups()
            return {"ok": True, "action": "focused", "message": f"已把 {acc['name']} 窗口拉到屏幕最前"}

        if not CHROME_EXE.exists():
            return {"ok": False, "error": "未找到本机 Chrome 浏览器程序"}

        if acc.get("user_data_dir"):
            os.makedirs(str(acc["user_data_dir"]), exist_ok=True)

        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        try:
            subprocess.Popen(
                [str(CHROME_EXE), *(acc.get("launch_args") or [])],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            return {"ok": False, "error": f"启动窗口失败：{exc}"}

        append_log(f"已通过安全通道 {port} 启动 {acc['name']}")
        time.sleep(1.2)
        mapping_after, _ = _match_windows_to_accounts()
        hwnd_after = mapping_after.get(acc_id, {}).get("hwnd")
        if hwnd_after:
            _HWND_ACCOUNT_MAP[hwnd_after] = acc_id
            _focus_hwnd(hwnd_after)
        sync_taskbar_groups()
        return {"ok": True, "action": "launched", "message": f"已为你打开 {acc['name']} 独立窗口"}


    def get_foreground_account() -> dict:
        """识别当前正在前台使用的窗口是否属于托管 Chrome 账号，并返回其屏幕矩形。"""
        fg = int(_user32.GetForegroundWindow() or 0)
        if not fg:
            return {"active": False, "acc_id": None}
        chrome_accs = [a["id"] for a in ACCOUNTS if a.get("kind") == "chrome"]
        mapping, _ = _match_windows_to_accounts()

        matched_id = None
        for aid in chrome_accs:
            if fg in (mapping.get(aid, {}).get("all_hwnds") or []):
                matched_id = aid
                break
        if not matched_id and fg in _HWND_ACCOUNT_MAP:
            cand = _HWND_ACCOUNT_MAP[fg]
            if cand in chrome_accs:
                matched_id = cand
        if not matched_id:
            return {"active": False, "acc_id": None}

        rect = RECT()
        if not _user32.GetWindowRect(fg, ctypes.byref(rect)):
            return {"active": False, "acc_id": None}
        return {
            "active": True,
            "acc_id": matched_id,
            "hwnd": fg,
            "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
        }


    def separate_account_windows() -> dict:
        """将当前已打开的各托管账号窗口横向平铺分开，互不重叠。"""
        mapping, _ = _match_windows_to_accounts()
        chrome_accs = [a for a in ACCOUNTS if a.get("kind") == "chrome"]
        opened: list[tuple[str, str, int]] = []
        seen_hwnds: set[int] = set()
        for acc in chrome_accs:
            aid = acc["id"]
            hwnd = mapping.get(aid, {}).get("hwnd")
            if hwnd and hwnd not in seen_hwnds:
                seen_hwnds.add(hwnd)
                opened.append((aid, acc.get("name", aid), int(hwnd)))

        if not opened:
            return {"ok": False, "error": "当前没有已打开的账号窗口，请先打开对应账号窗口"}

        work = RECT()
        SPI_GETWORKAREA = 0x0030
        if not _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(work), 0):
            work.left, work.top = 0, 0
            work.right = _user32.GetSystemMetrics(0)
            work.bottom = _user32.GetSystemMetrics(1)

        total_w = work.right - work.left
        total_h = work.bottom - work.top
        gap = 6
        n = len(opened)
        SW_RESTORE = 9
        SWP_NOACTIVATE = 0x0010

        if n == 1:
            w = min(1440, total_w - 40)
            x = work.left + (total_w - w) // 2
            hwnd = opened[0][2]
            _user32.ShowWindow(hwnd, SW_RESTORE)
            _user32.SetWindowPos(hwnd, 0, x, work.top + 8, w, total_h - 16, SWP_NOACTIVATE)
        else:
            col_w = (total_w - gap * (n + 1)) // n
            for idx, (_aid, _lbl, hwnd) in enumerate(opened):
                x = work.left + gap + idx * (col_w + gap)
                _user32.ShowWindow(hwnd, SW_RESTORE)
                _user32.SetWindowPos(hwnd, 0, x, work.top, col_w, total_h, SWP_NOACTIVATE)

        names = "、".join(x[1] for x in opened)
        missing = [a.get("name", a["id"]) for a in chrome_accs if not any(o[0] == a["id"] for o in opened)]
        msg = f"已将 {names} 窗口横向分开摆放"
        if missing:
            msg += f"（{'、'.join(missing)} 当前未打开）"
        return {"ok": True, "separated": [o[0] for o in opened], "message": msg}


    def sync_taskbar_groups(force: bool = False) -> dict:
        """将各在跑账号窗口拆成独立任务栏图标并挂专属彩色角标。"""
        mapping, _ = _match_windows_to_accounts()
        updated = 0
        for acc in ACCOUNTS:
            if acc.get("kind") != "chrome":
                continue
            aid = acc["id"]
            for hwnd in mapping.get(aid, {}).get("all_hwnds") or []:
                if taskbar.apply_window_identity(int(hwnd), aid, force=force):
                    updated += 1
        return {"ok": True, "updated": updated}


    def run_health_check() -> list[dict]:
        """执行系统防呆安全体检（只读，绝不修改任何浏览器档案）。"""
        checks: list[dict] = []

        prog_id = ""
        try:
            key_path = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                prog_id, _ = winreg.QueryValueEx(k, "ProgId")
        except Exception:
            pass

        if "edge" in prog_id.lower():
            checks.append({
                "id": "default_browser",
                "level": "ok",
                "title": "系统默认浏览器隔离安全",
                "detail": "当前默认浏览器为 Edge，外部链接不会误拉起 Chrome 账号窗口。",
            })
        else:
            checks.append({
                "id": "default_browser",
                "level": "warning",
                "title": "建议把系统默认浏览器设为 Edge",
                "detail": f"当前默认浏览器不是 Edge（{prog_id or '未知'}），其他软件点链接可能误打开默认 Chrome。",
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

        return checks

    def close_channel_windows(
        ch_id: str,
        include_apps: bool = False,
        account_ids: Optional[list[str]] = None,
    ) -> dict:
        """优雅关闭指定通道下选中的浏览器窗口或托管软件（发 WM_CLOSE，不强杀无关进程）。"""
        wanted_ids = {str(x) for x in (account_ids or []) if str(x).strip()}
        targets = []
        for acc in ACCOUNTS:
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

        WM_CLOSE = 0x0010
        mapping, _classified = _match_windows_to_accounts()
        closed_accounts: list[str] = []
        closed_names: list[str] = []
        closed_windows = 0

        for acc in targets:
            aid = acc["id"]
            info = mapping.get(aid) or {}
            hwnds = [int(h) for h in (info.get("all_hwnds") or []) if h]
            if not hwnds and info.get("hwnd"):
                hwnds = [int(info["hwnd"])]
            sent = 0
            for hwnd in hwnds:
                try:
                    if _user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0):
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
            msg = f"已发送关闭指令：{'、'.join(closed_names)}（共 {closed_windows} 个窗口）"
            append_log(f"[{ch_id}] {msg}")
        else:
            msg = "所选账号当前没有打开中的可见窗口"
        return {
            "ok": True,
            "channel": ch_id,
            "closed_accounts": closed_accounts,
            "closed_windows": closed_windows,
            "message": msg,
        }
