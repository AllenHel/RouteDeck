# -*- coding: utf-8 -*-
"""跨平台只读环境侦测脚本（Windows / macOS，供人类配置或 AI Agent 自动配置读取，输出脱敏 JSON）。"""

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import subprocess
import sys

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
PLATFORM_NAME = "windows" if IS_WINDOWS else ("macos" if IS_MACOS else sys.platform)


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


def _detect_mac_system_proxy() -> dict:
    info = {"http_enabled": False, "https_enabled": False, "socks_enabled": False, "ports": []}
    try:
        out = subprocess.check_output(
            ["scutil", "--proxy"],
            timeout=2,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="ignore")
        info["http_enabled"] = bool(re.search(r"HTTPEnable\s*:\s*1", out))
        info["https_enabled"] = bool(re.search(r"HTTPSEnable\s*:\s*1", out))
        info["socks_enabled"] = bool(re.search(r"SOCKSEnable\s*:\s*1", out))
        ports = sorted({int(m) for m in re.findall(r"(?:HTTPPort|HTTPSPort|SOCKSPort)\s*:\s*(\d+)", out)})
        info["ports"] = ports
    except Exception:
        pass
    return info


def _detect_mac_default_browser() -> str:
    ls_plist = Path(
        os.path.expanduser(
            "~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist"
        )
    )
    if not ls_plist.exists():
        return ""
    try:
        with ls_plist.open("rb") as f:
            data = plistlib.load(f)
        for item in data.get("LSHandlers") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("LSHandlerURLScheme") or "").lower() == "https":
                return str(item.get("LSHandlerRoleAll") or "")
    except Exception:
        pass
    return ""


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if IS_MACOS:
        chrome_exe = _find_first([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path(os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")),
        ])
        mihomo_candidates = [
            Path("/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo"),
            Path("/Applications/Clash Verge.app/Contents/MacOS/clash-verge-mihomo"),
            Path("/Applications/Clash Verge.app/Contents/MacOS/mihomo"),
            Path("/Applications/Clash Party.app/Contents/Resources/sidecar/mihomo"),
            Path("/Applications/Mihomo Party.app/Contents/Resources/sidecar/mihomo"),
            Path("/Applications/ClashX Meta.app/Contents/Resources/mihomo"),
            Path(os.path.expanduser("~/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo")),
            Path("/opt/homebrew/bin/mihomo"),
            Path("/usr/local/bin/mihomo"),
        ]
        for bname in ("mihomo", "verge-mihomo"):
            found = shutil.which(bname)
            if found:
                mihomo_candidates.append(Path(found))
        mihomo_exe = _find_first(mihomo_candidates)
        clash_dir_str = _find_first([
            Path(os.path.expanduser("~/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev")),
            Path(os.path.expanduser("~/Library/Application Support/clash-verge")),
            Path(os.path.expanduser("~/.config/clash-verge")),
            Path(os.path.expanduser("~/.config/mihomo-party")),
            Path(os.path.expanduser("~/.config/clash")),
        ])
        clash_dir = Path(clash_dir_str) if clash_dir_str else None
        chrome_user_data = Path(os.path.expanduser("~/Library/Application Support/Google/Chrome"))
        profile_bases = (Path(os.path.expanduser("~/ChromeProfiles")),)
    else:
        chrome_exe = _find_first([
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
        ])
        mihomo_exe = _find_first([
            Path(r"C:\Program Files\Clash Verge\verge-mihomo.exe"),
            Path(r"C:\Program Files\Clash Verge\clash-verge-mihomo.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Clash Verge\verge-mihomo.exe")),
            Path(r"C:\Program Files\Clash Party\resources\sidecar\mihomo.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Clash Party\resources\sidecar\mihomo.exe")),
            Path(r"C:\Program Files\Mihomo Party\resources\sidecar\mihomo.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Mihomo Party\resources\sidecar\mihomo.exe")),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\mihomo\mihomo.exe")),
        ])
        clash_dir_str = _find_first([
            Path(os.path.expandvars(r"%APPDATA%\io.github.clash-verge-rev.clash-verge-rev")),
            Path(os.path.expandvars(r"%APPDATA%\clash-verge")),
            Path(os.path.expandvars(r"%APPDATA%\mihomo-party")),
            Path(os.path.expandvars(r"%APPDATA%\clash-party")),
        ])
        clash_dir = Path(clash_dir_str) if clash_dir_str else None
        chrome_user_data = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"))
        profile_bases = (Path(os.path.expandvars(r"%USERPROFILE%\ChromeProfiles")),)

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
    for base in profile_bases:
        if base.exists():
            for sub in base.iterdir():
                if sub.is_dir():
                    isolated_dirs.append({"path": str(sub), "name": sub.name})

    # 3. 扫描 Clash 本地订阅名称（延迟导入 PyYAML，未装依赖时不崩溃，绝不输出订阅 URL、密码或服务器）
    pyyaml_installed = importlib.util.find_spec("yaml") is not None
    clash_profiles: list[dict] = []
    if clash_dir and pyyaml_installed:
        profiles_yaml = clash_dir / "profiles.yaml"
        if profiles_yaml.exists():
            try:
                import yaml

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

    # 5. 系统代理与默认浏览器
    sys_proxy = {"enabled": False, "server": ""}
    default_browser = ""
    mac_proxy = {}
    mac_browser = ""

    if IS_WINDOWS:
        import winreg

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

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            ) as k:
                default_browser, _ = winreg.QueryValueEx(k, "ProgId")
        except Exception:
            pass
    elif IS_MACOS:
        mac_proxy = _detect_mac_system_proxy()
        mac_browser = _detect_mac_default_browser()

    report = {
        "platform": PLATFORM_NAME,
        "python_exe": sys.executable,
        "python_version": sys.version.split()[0],
        "pyyaml_installed": pyyaml_installed,
        "chrome_exe": chrome_exe,
        "mihomo_exe": mihomo_exe,
        "clash_verge_dir": str(clash_dir) if clash_dir and clash_dir.exists() else "",
        "default_chrome_user_data": str(chrome_user_data) if chrome_user_data.exists() else "",
        "default_chrome_profiles": default_profiles,
        "isolated_chrome_dirs": isolated_dirs,
        "clash_subscriptions": clash_profiles,
        "listening_proxy_ports": open_ports,
        "windows_system_proxy": sys_proxy,
        "default_browser_progid": default_browser,
        "macos_system_proxy": mac_proxy,
        "macos_default_browser": mac_browser,
        "rumps_installed": importlib.util.find_spec("rumps") is not None,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
