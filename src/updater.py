# -*- coding: utf-8 -*-
"""GitHub 版本更新检测（支持本机代理优选、6 小时缓存与 Release/Tag 双兜底）。"""

from datetime import datetime
import json
import re
import socket
import threading
import time
from typing import Callable, Optional
import urllib.error
import urllib.request

from . import config

_UPDATE_LOCK = threading.RLock()
_CACHED_TS: float = 0.0
_CACHED_RESULT: Optional[dict] = None
_BG_STARTED = False


def parse_semver(tag: str) -> tuple[int, int, int]:
    """解析语义化版本号（如 v1.2.0、1.3.1、v2.0.0-rc1），非法返回 (0, 0, 0)。"""
    s = str(tag or "").strip()
    if s.lower().startswith("v"):
        s = s[1:]
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", s)
    if not m:
        return (0, 0, 0)
    return (
        int(m.group(1) or 0),
        int(m.group(2) or 0),
        int(m.group(3) or 0),
    )


def _is_port_open(port: int, timeout: float = 0.25) -> bool:
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _candidate_proxy_ports(channels: dict) -> list[int]:
    """优先挑选非托管日常端口，其次选择托管端口。"""
    unmanaged: list[int] = []
    managed: list[int] = []
    for ch in (channels or {}).values():
        p = int(ch.get("port") or 0)
        if not p:
            continue
        if ch.get("managed"):
            managed.append(p)
        else:
            unmanaged.append(p)
    ports: list[int] = []
    for p in unmanaged + managed:
        if p not in ports and _is_port_open(p):
            ports.append(p)
    return ports


def _build_opener(channels: dict | None = None) -> urllib.request.OpenerDirector:
    chs = channels if channels is not None else config.CHANNELS
    ports = _candidate_proxy_ports(chs)
    if ports:
        proxy_url = f"http://127.0.0.1:{ports[0]}"
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    # 无可用本地通道端口时，遵循系统默认代理设置
    return urllib.request.build_opener()


def _default_fetch_json(url: str, current_version: str) -> object:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"ary-ProxyMax/{current_version}",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_opener()
    try:
        with opener.open(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise
    except Exception:
        # 代理通道失败时回退直连再试一次
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct_opener.open(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _default_update_payload(current_version: str = config.APP_VERSION, repo: str = config.GITHUB_REPO) -> dict:
    return {
        "checked": False,
        "current_version": current_version,
        "latest_version": current_version,
        "has_update": False,
        "release_url": f"https://github.com/{repo}/releases",
        "release_notes": "",
        "checked_at": "",
        "error": "",
    }


def get_cached_update_info() -> dict:
    """非阻塞读取当前缓存的更新检查结果。"""
    with _UPDATE_LOCK:
        if _CACHED_RESULT is not None:
            return dict(_CACHED_RESULT)
        return _default_update_payload()


def check_for_updates(
    force: bool = False,
    current_version: str = config.APP_VERSION,
    repo: str = config.GITHUB_REPO,
    fetch_json_fn: Optional[Callable[[str], object]] = None,
) -> dict:
    """向 GitHub Releases / Tags 检查是否存在更高版本，带 6 小时内存缓存。"""
    global _CACHED_TS, _CACHED_RESULT
    now = time.monotonic()
    with _UPDATE_LOCK:
        if (
            not force
            and _CACHED_RESULT is not None
            and (now - _CACHED_TS) < config.UPDATE_CHECK_TTL_SEC
            and _CACHED_RESULT.get("current_version") == current_version
        ):
            return dict(_CACHED_RESULT)

    fetcher = fetch_json_fn or (lambda u: _default_fetch_json(u, current_version))
    latest_url = f"https://api.github.com/repos/{repo}/releases/latest"
    tags_url = f"https://api.github.com/repos/{repo}/tags?per_page=20"
    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    latest_tag = ""
    release_url = f"https://github.com/{repo}/releases"
    release_notes = ""
    err_msg = ""

    try:
        try:
            rel_data = fetcher(latest_url)
            if isinstance(rel_data, dict) and rel_data.get("tag_name"):
                latest_tag = str(rel_data["tag_name"]).strip()
                release_url = str(rel_data.get("html_url") or release_url)
                release_notes = str(rel_data.get("body") or "").strip()[:1200]
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code != 404:
                raise
            # 尚未发布 Release 时自动兜底检查最新 Tag（链接仍指向 releases 列表避免跳 404）
            tags_data = fetcher(tags_url)
            if isinstance(tags_data, list) and tags_data:
                valid_tags = [
                    str(it.get("name") or "").strip()
                    for it in tags_data
                    if isinstance(it, dict) and it.get("name")
                ]
                if valid_tags:
                    best = max(valid_tags, key=parse_semver)
                    latest_tag = best
                    release_url = f"https://github.com/{repo}/releases"
    except Exception as exc:
        err_msg = f"检查更新失败：{exc}"

    if err_msg:
        res = {
            "checked": True,
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_url": release_url,
            "release_notes": "",
            "checked_at": checked_at,
            "error": err_msg,
        }
    else:
        latest_ver = latest_tag.lstrip("vV") if latest_tag else current_version
        has_update = bool(latest_tag) and (parse_semver(latest_tag) > parse_semver(current_version))
        res = {
            "checked": True,
            "current_version": current_version,
            "latest_version": latest_ver,
            "has_update": has_update,
            "release_url": release_url,
            "release_notes": release_notes,
            "checked_at": checked_at,
            "error": "",
        }

    with _UPDATE_LOCK:
        _CACHED_RESULT = dict(res)
        _CACHED_TS = time.monotonic()
        return dict(res)


def start_background_update_checker() -> None:
    """启动后台守护线程定期巡检新版本（不阻塞服务启动）。"""
    global _BG_STARTED
    with _UPDATE_LOCK:
        if _BG_STARTED:
            return
        _BG_STARTED = True

    def _worker() -> None:
        time.sleep(3.0)
        while True:
            try:
                check_for_updates(force=False)
            except Exception:
                pass
            time.sleep(config.UPDATE_CHECK_TTL_SEC)

    threading.Thread(target=_worker, name="UpdateChecker", daemon=True).start()
