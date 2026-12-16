# -*- coding: utf-8 -*-
"""只读环境侦测脚本（供人类用户配置或 AI Agent 自动配置读取，输出脱敏 JSON）。"""

import json
import os
from pathlib import Path
import socket
import sys
import winreg
import yaml


def _mask_email(s: str) -> str:
    if not s or "@" not in s:
        return s
    u, d = s.split("@", 1)
    prefix = u[:2] if len(u) > 2 else u[:1]
    return f"{prefix}***@{d}"


def _find_first(paths: list[Path]) -> str:
    for p in paths:
        if p.exists():
            return str(p)
    return ""


def _scan_port(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def main() -> None:
    chrome_exe = _find_first([
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
    ])
    mihomo_exe = _find_first([
        Path(r"C:\Program Files\Clash Verge\verge-mihomo.exe"),
        Path(r"C:\Program Files\Clash Verge\clash-verge-mihomo.exe"),
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Clash Verge\verge-mihomo.exe")),
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\mihomo\mihomo.exe")),
    ])
    clash_dir = Path(os.path.expandvars(r"%APPDATA%\io.github.clash-verge-rev.clash-verge-rev"))
    chrome_user_data = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"))

    # 1. 扫描默认 Chrome 下已有的 Profile（邮箱严格打码，绝不读 Cookie/密码）
    default_profiles: list[dict] = []
    local_state = chrome_user_data / "Local State"
    if local_state.exists():
        try:
            d = json.loads(local_state.read_text(encoding="utf-8"))
            for pdir, info in (d.get("profile", {}).get("info_cache") or {}).items():
                default_profiles.append({
                    "profile_dir": pdir,
                    "display_name": info.get("name") or "",
                    "user_masked": _mask_email(str(info.get("user_name") or "")),
                })
        except Exception:
            pass

    # 2. 扫描常见独立浏览器数据目录
    isolated_dirs: list[dict] = []
    for base in (Path(os.path.expandvars(r"%USERPROFILE%\ChromeProfiles")),):
        if base.exists():
            for sub in base.iterdir():
                if sub.is_dir():
                    isolated_dirs.append({"path": str(sub), "name": sub.name})

    # 3. 扫描 Clash Verge 本地订阅名称（绝不输出订阅链接、密码或服务器）
    clash_profiles: list[dict] = []
    profiles_yaml = clash_dir / "profiles.yaml"
    if profiles_yaml.exists():
        try:
            meta = yaml.safe_load(profiles_yaml.read_text(encoding="utf-8")) or {}
            cur = meta.get("current")
            for it in meta.get("items") or []:
                if it.get("type") in ("remote", "local"):
                    clash_profiles.append({
                        "name": it.get("name") or it.get("uid"),
                        "file": it.get("file") or "",
                        "is_current": it.get("uid") == cur,
                    })
        except Exception:
            pass

    # 4. 检查常见代理端口监听状态
    open_ports = [p for p in range(7890, 7911) if _scan_port(p)]

    # 5. 检查 Windows 系统代理与默认浏览器
    sys_proxy = {"enabled": False, "server": ""}
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as k:
            en, _ = winreg.QueryValueEx(k, "ProxyEnable")
            sv, _ = winreg.QueryValueEx(k, "ProxyServer")
            sys_proxy = {"enabled": bool(en), "server": str(sv or "")}
    except Exception:
        pass

    default_browser = ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as k:
            default_browser, _ = winreg.QueryValueEx(k, "ProgId")
    except Exception:
        pass

    report = {
        "python_exe": sys.executable,
        "python_version": sys.version.split()[0],
        "chrome_exe": chrome_exe,
        "mihomo_exe": mihomo_exe,
        "clash_verge_dir": str(clash_dir) if clash_dir.exists() else "",
        "default_chrome_user_data": str(chrome_user_data) if chrome_user_data.exists() else "",
        "default_chrome_profiles": default_profiles,
        "isolated_chrome_dirs": isolated_dirs,
        "clash_subscriptions": clash_profiles,
        "listening_proxy_ports": open_ports,
        "windows_system_proxy": sys_proxy,
        "default_browser_progid": default_browser,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
