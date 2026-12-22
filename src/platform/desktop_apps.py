# -*- coding: utf-8 -*-
"""桌面软件扫描、快捷方式/.app 解析与默认 Chrome 分身探测（L2 跨平台适配层）。"""

import json
import os
from pathlib import Path
import plistlib
import subprocess
from typing import Callable, Optional

from .. import config
from ..core.managed_apps import _normalize_exec_path_str, normalize_app_args


def _default_win_shortcut_resolver(lnk_path: Path) -> dict:
    ps_script = (
        "$wsh = New-Object -ComObject WScript.Shell; "
        "$sc = $wsh.CreateShortcut($env:RD_LNK_PATH); "
        "@{ target = [string]$sc.TargetPath; args = [string]$sc.Arguments } | ConvertTo-Json -Compress"
    )
    env = dict(os.environ)
    env["RD_LNK_PATH"] = str(lnk_path)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    out = subprocess.check_output(
        ["powershell", "-NoProfile", "-Command", ps_script],
        env=env,
        timeout=5,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    ).decode("utf-8", errors="ignore").strip()
    if not out:
        return {}
    parsed = json.loads(out)
    return parsed if isinstance(parsed, dict) else {}


def _read_macos_app_bundle(app_path: Path) -> tuple[str, str, str]:
    """读取 macOS .app 包的 Info.plist，返回 (display_name, process_name, binary_path)。"""
    display_name = app_path.stem
    process_name = app_path.stem
    binary_path = ""
    info_plist = app_path / "Contents" / "Info.plist"
    if info_plist.is_file():
        try:
            with info_plist.open("rb") as fp:
                plist = plistlib.load(fp)
            if isinstance(plist, dict):
                display_name = str(
                    plist.get("CFBundleDisplayName")
                    or plist.get("CFBundleName")
                    or app_path.stem
                ).strip()
                exec_name = str(plist.get("CFBundleExecutable") or "").strip()
                if exec_name:
                    process_name = exec_name
                    binary_path = str(app_path / "Contents" / "MacOS" / exec_name)
        except Exception:
            pass
    return display_name, process_name, binary_path


def resolve_desktop_app_path(
    raw_path: str,
    platform_name: Optional[str] = None,
    shortcut_resolver: Optional[Callable[[Path], dict]] = None,
) -> dict:
    """解析桌面软件可执行文件、Windows 快捷方式(.lnk)或 macOS 应用包(.app)。"""
    plat = config.PLATFORM_NAME if platform_name is None else platform_name
    cleaned = _normalize_exec_path_str(raw_path)
    if not cleaned:
        return {"ok": False, "error": "请输入软件路径或快捷方式路径"}

    p = Path(cleaned)
    low = cleaned.lower()

    if plat == "windows" and low.endswith(".lnk"):
        if not p.exists():
            return {"ok": False, "error": f"未找到快捷方式文件：{cleaned}"}
        resolver = shortcut_resolver or _default_win_shortcut_resolver
        try:
            info = resolver(p) or {}
        except Exception as exc:
            return {"ok": False, "error": f"解析快捷方式失败：{exc}"}
        target = _normalize_exec_path_str(str(info.get("target") or info.get("TargetPath") or ""))
        if not target:
            return {"ok": False, "error": "该快捷方式未指向有效的本地程序路径"}
        args = normalize_app_args(info.get("args") or info.get("Arguments") or "", is_windows=True)
        tp = Path(target)
        return {
            "ok": True,
            "executable_path": target,
            "process_name": tp.name,
            "name": p.stem,
            "app_args": args,
            "exists": tp.exists(),
            "resolved_from_shortcut": True,
        }

    if plat == "macos" and low.endswith(".app"):
        display_name, process_name, binary_path = _read_macos_app_bundle(p)
        return {
            "ok": True,
            "executable_path": str(p),
            "launch_binary": binary_path,
            "process_name": process_name,
            "name": display_name,
            "app_args": [],
            "exists": p.exists(),
            "resolved_from_shortcut": False,
        }

    return {
        "ok": True,
        "executable_path": cleaned,
        "process_name": p.name,
        "name": p.stem,
        "app_args": [],
        "exists": p.exists(),
        "resolved_from_shortcut": False,
    }


def scan_desktop_apps(limit: int = 80, platform_name: Optional[str] = None) -> dict:
    """扫描本机正在运行的桌面软件与桌面/开始菜单/应用程序目录中的可用软件。"""
    plat = config.PLATFORM_NAME if platform_name is None else platform_name
    apps: list[dict] = []
    seen_paths: set[str] = set()

    if plat == "windows":
        ps_script = r"""
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $OutputEncoding
$ErrorActionPreference = 'SilentlyContinue'
$excludedExe = @('explorer.exe','chrome.exe','msedge.exe','python.exe','pythonw.exe','pwsh.exe','powershell.exe','cmd.exe','conhost.exe','applicationframehost.exe','systemsettings.exe')
$items = New-Object System.Collections.Generic.List[object]

Get-Process | Where-Object { $_.MainWindowTitle -ne '' -and $_.Path } | ForEach-Object {
  $p = [string]$_.Path
  $name = [System.IO.Path]::GetFileName($p)
  if ($p -notmatch '\\Windows\\' -and ($excludedExe -notcontains $name.ToLower())) {
    $items.Add([pscustomobject]@{
      name = [System.IO.Path]::GetFileNameWithoutExtension($name)
      process_name = $name
      executable_path = $p
      app_args = ''
      source = 'running'
      source_label = '正在运行'
    })
  }
}

$wsh = New-Object -ComObject WScript.Shell
$lnkRoots = @(
  "$env:USERPROFILE\Desktop",
  "$env:PUBLIC\Desktop",
  "$env:APPDATA\Microsoft\Windows\Start Menu\Programs",
  "$env:ProgramData\Microsoft\Windows\Start Menu\Programs"
)
foreach ($root in $lnkRoots) {
  if (-not (Test-Path $root)) { continue }
  Get-ChildItem $root -Recurse -Filter '*.lnk' -ErrorAction SilentlyContinue | ForEach-Object {
    $base = $_.BaseName
    if ($base -match 'uninstall|卸载|readme|help|更新|修复') { return }
    $sc = $wsh.CreateShortcut($_.FullName)
    $tgt = [string]$sc.TargetPath
    if (-not $tgt -or ($tgt -notmatch '\.exe$') -or -not (Test-Path $tgt)) { return }
    $exeName = [System.IO.Path]::GetFileName($tgt)
    if ($tgt -match '\\Windows\\' -or ($excludedExe -contains $exeName.ToLower())) { return }
    $items.Add([pscustomobject]@{
      name = $base
      process_name = $exeName
      executable_path = $tgt
      app_args = [string]$sc.Arguments
      source = 'shortcut'
      source_label = '快捷方式'
    })
  }
}
$items | ConvertTo-Json -Compress
"""
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_script],
                timeout=8,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            ).decode("utf-8", errors="ignore").strip()
            raw_items = json.loads(out) if out else []
            if isinstance(raw_items, dict):
                raw_items = [raw_items]
            for it in raw_items or []:
                ep = str(it.get("executable_path") or "").strip()
                if not ep:
                    continue
                key = ep.lower()
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                apps.append({
                    "name": str(it.get("name") or Path(ep).stem),
                    "process_name": str(it.get("process_name") or Path(ep).name),
                    "executable_path": ep,
                    "app_args": normalize_app_args(it.get("app_args"), is_windows=True),
                    "source": str(it.get("source") or "shortcut"),
                    "source_label": str(it.get("source_label") or "快捷方式"),
                })
        except Exception as exc:
            return {"ok": False, "error": f"扫描本机软件失败：{exc}", "apps": []}

    elif plat == "macos":
        running_tokens: set[str] = set()
        try:
            ps_out = subprocess.check_output(
                ["ps", "-axo", "comm="],
                timeout=3,
                stderr=subprocess.DEVNULL,
            ).decode("utf-8", errors="ignore")
            for line in ps_out.splitlines():
                cmd = line.strip().lower()
                if cmd:
                    running_tokens.add(cmd)
                    running_tokens.add(Path(cmd).name)
        except Exception:
            pass

        app_dirs = [Path("/Applications"), Path.home() / "Applications"]
        running_items: list[dict] = []
        installed_items: list[dict] = []
        for adir in app_dirs:
            if not adir.is_dir():
                continue
            for entry in sorted(adir.iterdir(), key=lambda x: x.name.lower()):
                if entry.suffix.lower() != ".app" or not entry.is_dir():
                    continue
                key = str(entry).lower()
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                dname, pname, bpath = _read_macos_app_bundle(entry)
                if pname.lower() in ("google chrome", "safari", "python3"):
                    continue
                is_run = (
                    (bpath.lower() in running_tokens if bpath else False)
                    or (pname.lower() in running_tokens)
                )
                item = {
                    "name": dname,
                    "process_name": pname,
                    "executable_path": str(entry),
                    "app_args": [],
                    "source": "running" if is_run else "application",
                    "source_label": "正在运行" if is_run else "应用程序",
                }
                if is_run:
                    running_items.append(item)
                else:
                    installed_items.append(item)
        apps = running_items + installed_items

    return {"ok": True, "apps": apps[:max(1, int(limit))]}


def scan_default_chrome_profiles(chrome_user_data: Optional[Path] = None) -> list[dict]:
    """扫描本机默认 Chrome 用户目录中的可用分身（用于管理台辅助选择）。"""
    root = chrome_user_data or config.DEFAULT_CHROME_USER_DATA
    if not root or not root.exists():
        return []
    info_map: dict[str, str] = {}
    local_state = root / "Local State"
    if local_state.is_file():
        try:
            ls_data = json.loads(local_state.read_text(encoding="utf-8"))
            cache = ((ls_data.get("profile") or {}).get("info_cache")) or {}
            for key, meta in cache.items():
                if isinstance(meta, dict):
                    info_map[key] = str(meta.get("name") or key)
        except Exception:
            pass

    profiles: list[dict] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        if entry.name == "Default" or entry.name.startswith("Profile "):
            profiles.append({
                "dir": entry.name,
                "label": f"{info_map.get(entry.name, entry.name)} ({entry.name})"
                if info_map.get(entry.name) and info_map.get(entry.name) != entry.name
                else entry.name,
            })
    return profiles
