# -*- coding: utf-8 -*-
"""通用配置加载器（优先读取本地私有 config.local.json，缺失时回退 config.example.json）。"""

import copy
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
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
MANAGED_APPS_FILE = RUNTIME_DIR / "managed_apps.json"
LOG_FILE = LOGS_DIR / "guard.log"

APP_VERSION = "1.3.3"
GITHUB_REPO = "AllenHel/RouteDeck"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
UPDATE_CHECK_TTL_SEC = 6 * 3600
CONFIG_ERROR: str = ""
_MANAGED_APPS_LOCK = threading.RLock()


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


def _load_raw_config() -> tuple[dict, bool, str]:
    if LOCAL_CONFIG_FILE.exists():
        try:
            return json.loads(LOCAL_CONFIG_FILE.read_text(encoding="utf-8")), False, ""
        except Exception as exc:
            err_msg = f"本地配置文件 config.local.json 解析失败（{exc}），已暂停使用该配置。"
            try:
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                with LOG_FILE.open("a", encoding="utf-8") as f:
                    f.write(f"[{ts}] {err_msg}\n")
            except OSError:
                pass
            return {}, False, err_msg
    if EXAMPLE_CONFIG_FILE.exists():
        try:
            return json.loads(EXAMPLE_CONFIG_FILE.read_text(encoding="utf-8")), True, ""
        except Exception as exc:
            return {}, True, f"示例配置文件读取失败（{exc}）"
    return {}, True, ""


_CFG_LOCK = threading.RLock()
_LOG_LOCK = threading.Lock()


def normalize_app_args(raw_args, is_windows: bool = IS_WINDOWS) -> list[str]:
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


def load_managed_app_records(records_file: Path | None = None) -> dict[str, dict]:
    """读取由 RouteDeck 托管启动的桌面软件运行记录。"""
    fpath = records_file or MANAGED_APPS_FILE
    with _MANAGED_APPS_LOCK:
        if not fpath.exists():
            return {}
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def save_managed_app_record(acc_id: str, record: dict, records_file: Path | None = None) -> None:
    """原子更新单条托管桌面软件运行记录。"""
    fpath = records_file or MANAGED_APPS_FILE
    with _MANAGED_APPS_LOCK:
        data = load_managed_app_records(fpath)
        data[str(acc_id)] = copy.deepcopy(record)
        fpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = fpath.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(fpath)


def clear_managed_app_record(acc_id: str, records_file: Path | None = None) -> None:
    """清理指定桌面软件的托管启动记录。"""
    fpath = records_file or MANAGED_APPS_FILE
    with _MANAGED_APPS_LOCK:
        data = load_managed_app_records(fpath)
        if str(acc_id) in data:
            data.pop(str(acc_id), None)
            fpath.parent.mkdir(parents=True, exist_ok=True)
            tmp = fpath.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(fpath)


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


def normalize_start_url(raw: str | None) -> str:
    """规范化页面默认启动网址：自动补齐 https:// 协议头。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        return f"https://{s}"
    return s


def _build_runtime_structures(raw_cfg: dict) -> tuple[dict[str, dict], list[dict], dict, dict]:
    """将原始配置字典转换为运行时所需的通道、页面及规则结构。"""
    channels_out: dict[str, dict] = {}
    for item in raw_cfg.get("channels") or []:
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        ch = dict(item)
        if not ch.get("source_type"):
            if not ch.get("managed"):
                ch["source_type"] = "local_port"
            elif ch.get("manual_proxy"):
                ch["source_type"] = "manual_proxy"
            else:
                ch["source_type"] = "subscription"
        if ch.get("managed"):
            cfg_rel = str(ch.get("config_path") or f"runtime/{cid}/config.yaml")
            cfg_p = Path(os.path.expandvars(cfg_rel))
            if not cfg_p.is_absolute():
                cfg_p = BASE_DIR / cfg_p
            ch["config_path"] = cfg_p
            ch["runtime_dir"] = cfg_p.parent
        channels_out[cid] = ch

    accounts_out: list[dict] = []
    for raw_acc in raw_cfg.get("accounts") or []:
        acc = dict(raw_acc)
        if acc.get("user_data_dir"):
            acc["user_data_dir"] = os.path.expanduser(os.path.expandvars(str(acc["user_data_dir"])))
        start_url = normalize_start_url(acc.get("start_url"))
        if start_url:
            acc["start_url"] = start_url
        else:
            acc.pop("start_url", None)

        if acc.get("kind") == "app":
            exec_str = _normalize_exec_path_str(acc.get("executable_path") or "")
            if exec_str:
                acc["executable_path"] = exec_str
            else:
                acc.pop("executable_path", None)
            app_args = normalize_app_args(acc.get("app_args"))
            if app_args:
                acc["app_args"] = app_args
            else:
                acc.pop("app_args", None)
            if "proxy_inject" in acc:
                acc["proxy_inject"] = bool(acc.get("proxy_inject")) and bool(exec_str)
            else:
                acc["proxy_inject"] = bool(exec_str)

        if acc.get("kind") == "chrome" and not acc.get("launch_args"):
            args: list[str] = []
            if acc.get("user_data_dir"):
                args.append(f"--user-data-dir={acc['user_data_dir']}")
            elif acc.get("profile_dir"):
                args.append(f"--profile-directory={acc['profile_dir']}")
            if acc.get("port"):
                args.append(f"--proxy-server=http://127.0.0.1:{acc['port']}")
                args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
            args.extend(["--no-first-run", "--no-default-browser-check"])
            if start_url:
                args.append(start_url)
            acc["launch_args"] = args
        accounts_out.append(acc)

    sub_sync = copy.deepcopy(raw_cfg.get("subscription_sync") or {})
    health_cfg = copy.deepcopy(raw_cfg.get("health_checks") or {})
    return channels_out, accounts_out, sub_sync, health_cfg


_RAW_CFG, USING_EXAMPLE_CONFIG, CONFIG_ERROR = _load_raw_config()
APP_NAME = str(_RAW_CFG.get("app_name") or "RouteDeck")

_panel = _RAW_CFG.get("panel") or {}
PANEL_HOST = str(_panel.get("host") or "127.0.0.1")
PANEL_PORT = int(_panel.get("port") or 7788)
CHECK_INTERVAL_SEC = int(_panel.get("check_interval_sec") or 20)
MAX_FAILS_BEFORE_RESCUE = int(_panel.get("max_fails_before_rescue") or 2)
DELAY_TEST_URL = str(_panel.get("delay_test_url") or "http://www.gstatic.com/generate_204")

_paths = _RAW_CFG.get("paths") or {}
MIHOMO_EXE = _detect_mihomo_exe(str(_paths.get("mihomo_exe") or ""))
CHROME_EXE = _detect_chrome_exe(str(_paths.get("chrome_exe") or ""))
CLASH_VERGE_DIR = _detect_clash_verge_dir(str(_paths.get("clash_verge_dir") or ""))
DEFAULT_CHROME_USER_DATA = _detect_chrome_user_data(
    str(_paths.get("default_chrome_user_data") or "")
)

CHANNELS, ACCOUNTS, SUBSCRIPTION_SYNC, HEALTH_CHECK_CFG = _build_runtime_structures(_RAW_CFG)


def get_raw_config_copy() -> dict:
    """线程安全地返回当前原始配置字典的深拷贝。"""
    with _CFG_LOCK:
        return copy.deepcopy(_RAW_CFG)


def reload_runtime_config(
    raw_cfg: dict | None = None,
    using_example: bool | None = None,
) -> dict:
    """原地热重载模块级 CHANNELS / ACCOUNTS / SUBSCRIPTION_SYNC / HEALTH_CHECK_CFG。"""
    global _RAW_CFG, USING_EXAMPLE_CONFIG, CONFIG_ERROR
    with _CFG_LOCK:
        if raw_cfg is None:
            loaded_cfg, loaded_example, load_err = _load_raw_config()
        else:
            loaded_cfg = copy.deepcopy(raw_cfg)
            loaded_example = bool(using_example) if using_example is not None else False
            load_err = ""

        channels_new, accounts_new, sub_new, health_new = _build_runtime_structures(loaded_cfg)

        CHANNELS.clear()
        CHANNELS.update(channels_new)

        ACCOUNTS[:] = accounts_new

        SUBSCRIPTION_SYNC.clear()
        SUBSCRIPTION_SYNC.update(sub_new)

        HEALTH_CHECK_CFG.clear()
        HEALTH_CHECK_CFG.update(health_new)

        _RAW_CFG = loaded_cfg
        USING_EXAMPLE_CONFIG = loaded_example
        CONFIG_ERROR = load_err
        return copy.deepcopy(_RAW_CFG)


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


def compute_drawer_badge_rect(
    win_rect: list[int] | tuple[int, int, int, int],
    expanded: bool,
    expanded_w: int,
    platform_name: str = PLATFORM_NAME,
    right_reserve: int | None = None,
    collapsed_w: int = 14,
    height: int = 28,
) -> tuple[int, int, int, int]:
    """计算贴合 Chrome「问问 Gemini」左侧的伸缩隐藏竖条屏幕坐标 (x, y, w, h)。"""
    left, top, right, _bottom = [int(v) for v in win_rect[:4]]
    reserve = int(right_reserve) if right_reserve is not None else (132 if platform_name == "macos" else 280)
    cw = max(10, int(collapsed_w))
    h = max(20, int(height))

    anchor_right = max(left + cw + 20, min(right - 16, right - reserve))
    if expanded:
        max_avail = max(cw, anchor_right - left - 16)
        w = min(max(cw, int(expanded_w)), max_avail)
    else:
        w = cw

    x = anchor_right - w
    # Windows 最大化窗口 top 通常为 -8px 隐形边框，向下 14px 正好与 Gemini 药丸按钮垂直齐平
    y = max(6, top + 14) if (platform_name != "macos" and top < 0) else max(4, top + 7)
    return int(x), int(y), int(w), int(h)


def compute_dock_rect(
    anchor_x: int,
    anchor_y: int,
    expanded: bool,
    screen_w: int,
    screen_h: int,
    collapsed_w: int = 32,
    collapsed_h: int = 138,
    expanded_w: int = 314,
    expanded_h: int = 320,
    margin: int = 4,
) -> tuple[int, int, int, int]:
    """计算可自由拖动悬浮窗在收起/展开态的屏幕坐标 (x, y, w, h)，自动防越界并向屏幕内侧展开。"""
    sw = max(320, int(screen_w))
    sh = max(240, int(screen_h))
    cw = max(24, int(collapsed_w))
    ch = max(60, int(collapsed_h))
    ew = min(max(200, int(expanded_w)), sw - 12)
    eh = min(max(180, int(expanded_h)), sh - 12)
    m = max(0, int(margin))

    cx = max(m, min(int(anchor_x), max(m, sw - cw - m)))
    cy = max(m, min(int(anchor_y), max(m, sh - ch - m)))
    if not expanded:
        return cx, cy, cw, ch

    is_right = (cx + cw / 2.0) >= (sw / 2.0)
    raw_ex = (cx + cw - ew) if is_right else cx
    ex = max(6, min(raw_ex, max(6, sw - ew - 6)))
    ey = max(6, min(cy, max(6, sh - eh - 6)))
    return int(ex), int(ey), int(ew), int(eh)
