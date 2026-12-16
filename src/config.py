# -*- coding: utf-8 -*-
"""通用配置加载器（优先读取本地私有 config.local.json，缺失时回退 config.example.json）。"""

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import threading

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
PLATFORM_NAME = "windows" if IS_WINDOWS else ("macos" if IS_MACOS else sys.platform)

BASE_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = BASE_DIR / "runtime"
SRC_DIR = BASE_DIR / "src"
STATIC_DIR = SRC_DIR / "static"
LOGS_DIR = BASE_DIR / "logs"

LOCAL_CONFIG_FILE = BASE_DIR / "config.local.json"
EXAMPLE_CONFIG_FILE = BASE_DIR / "config.example.json"
STATE_FILE = BASE_DIR / "state.json"
LOG_FILE = LOGS_DIR / "guard.log"


def _expand_path(raw: str) -> Path | None:
    if not raw:
        return None
    return Path(os.path.expanduser(os.path.expandvars(str(raw))))


def _candidate_paths(items: list[str]) -> list[Path]:
    return [Path(os.path.expanduser(os.path.expandvars(x))) for x in items]


def _detect_mihomo_exe(configured: str = "", platform_name: str = PLATFORM_NAME) -> Path:
    p = _expand_path(configured)
    if p and p.exists():
        return p
    if platform_name == "macos":
        candidates = _candidate_paths([
            "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo",
            "/Applications/Clash Verge.app/Contents/MacOS/clash-verge-mihomo",
            "/Applications/Clash Verge.app/Contents/MacOS/mihomo",
            "/Applications/Clash Party.app/Contents/Resources/sidecar/mihomo",
            "/Applications/Mihomo Party.app/Contents/Resources/sidecar/mihomo",
            "/Applications/ClashX Meta.app/Contents/Resources/mihomo",
            "~/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo",
            "/opt/homebrew/bin/mihomo",
            "/usr/local/bin/mihomo",
        ])
        if platform_name == PLATFORM_NAME:
            for bin_name in ("mihomo", "verge-mihomo"):
                found = shutil.which(bin_name)
                if found:
                    candidates.append(Path(found))
    else:
        candidates = [
            Path(r"C:\Program Files\Clash Verge\verge-mihomo.exe"),
            Path(r"C:\Program Files\Clash Verge\clash-verge-mihomo.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Clash Verge\verge-mihomo.exe")),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\mihomo\mihomo.exe")),
        ]
    for c in candidates:
        if c.exists():
            return c
    return p or candidates[0]


def _detect_chrome_exe(configured: str = "", platform_name: str = PLATFORM_NAME) -> Path:
    p = _expand_path(configured)
    if p and p.exists():
        return p
    if platform_name == "macos":
        candidates = _candidate_paths([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ])
    else:
        candidates = [
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
        ]
    for c in candidates:
        if c.exists():
            return c
    return p or candidates[0]


def _detect_clash_verge_dir(configured: str = "", platform_name: str = PLATFORM_NAME) -> Path:
    p = _expand_path(configured)
    if p and p.exists():
        return p
    if platform_name == "macos":
        candidates = _candidate_paths([
            "~/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev",
            "~/Library/Application Support/clash-verge",
            "~/.config/clash-verge",
            "~/.config/mihomo-party",
            "~/.config/clash",
        ])
        for c in candidates:
            if c.exists():
                return c
        return p or candidates[0]
    default_dir = Path(
        os.path.expandvars(r"%APPDATA%\io.github.clash-verge-rev.clash-verge-rev")
    )
    return p or default_dir


def _detect_chrome_user_data(configured: str = "", platform_name: str = PLATFORM_NAME) -> Path:
    p = _expand_path(configured)
    if p and p.exists():
        return p
    if platform_name == "macos":
        default_dir = Path(os.path.expanduser("~/Library/Application Support/Google/Chrome"))
    else:
        default_dir = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"))
    return p or default_dir


def _load_raw_config() -> tuple[dict, bool]:
    if LOCAL_CONFIG_FILE.exists():
        try:
            return json.loads(LOCAL_CONFIG_FILE.read_text(encoding="utf-8")), False
        except Exception:
            pass
    if EXAMPLE_CONFIG_FILE.exists():
        try:
            return json.loads(EXAMPLE_CONFIG_FILE.read_text(encoding="utf-8")), True
        except Exception:
            pass
    return {}, True


_RAW_CFG, USING_EXAMPLE_CONFIG = _load_raw_config()
APP_NAME = str(_RAW_CFG.get("app_name") or "ary-ProxyMax")

_panel = _RAW_CFG.get("panel") or {}
PANEL_HOST = str(_panel.get("host") or "127.0.0.1")
PANEL_PORT = int(_panel.get("port") or 7788)
CHECK_INTERVAL_SEC = int(_panel.get("check_interval_sec") or 30)
MAX_FAILS_BEFORE_RESCUE = int(_panel.get("max_fails_before_rescue") or 3)
DELAY_TEST_URL = str(_panel.get("delay_test_url") or "http://www.gstatic.com/generate_204")

_paths = _RAW_CFG.get("paths") or {}
MIHOMO_EXE = _detect_mihomo_exe(str(_paths.get("mihomo_exe") or ""))
CHROME_EXE = _detect_chrome_exe(str(_paths.get("chrome_exe") or ""))
CLASH_VERGE_DIR = _detect_clash_verge_dir(str(_paths.get("clash_verge_dir") or ""))
DEFAULT_CHROME_USER_DATA = _detect_chrome_user_data(
    str(_paths.get("default_chrome_user_data") or "")
)

CHANNELS: dict[str, dict] = {}
for item in _RAW_CFG.get("channels") or []:
    cid = str(item.get("id") or "").strip()
    if not cid:
        continue
    ch = dict(item)
    if ch.get("managed"):
        cfg_rel = str(ch.get("config_path") or f"runtime/{cid}/config.yaml")
        cfg_p = Path(os.path.expandvars(cfg_rel))
        if not cfg_p.is_absolute():
            cfg_p = BASE_DIR / cfg_p
        ch["config_path"] = cfg_p
        ch["runtime_dir"] = cfg_p.parent
    CHANNELS[cid] = ch

ACCOUNTS: list[dict] = []
for raw_acc in _RAW_CFG.get("accounts") or []:
    acc = dict(raw_acc)
    if acc.get("user_data_dir"):
        acc["user_data_dir"] = os.path.expanduser(os.path.expandvars(str(acc["user_data_dir"])))
    if acc.get("kind") == "chrome" and not acc.get("launch_args"):
        args: list[str] = []
        if acc.get("user_data_dir"):
            args.append(f"--user-data-dir={acc['user_data_dir']}")
        elif acc.get("profile_dir"):
            args.append(f"--profile-directory={acc['profile_dir']}")
        if acc.get("port"):
            args.append(f"--proxy-server=http://127.0.0.1:{acc['port']}")
        args.extend(["--no-first-run", "--no-default-browser-check"])
        acc["launch_args"] = args
    ACCOUNTS.append(acc)

SUBSCRIPTION_SYNC: dict = _RAW_CFG.get("subscription_sync") or {}
HEALTH_CHECK_CFG: dict = _RAW_CFG.get("health_checks") or {}

_LOG_LOCK = threading.Lock()


def append_log(message: str) -> None:
    """线程安全地追加一条脱敏运维日志。"""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}\n"
    with _LOG_LOCK:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
                lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
                LOG_FILE.write_text("\n".join(lines[-2000:]) + "\n", encoding="utf-8")
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
