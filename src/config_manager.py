# -*- coding: utf-8 -*-
"""通用页面与节点通道配置管理中心（热更新、代理解析、订阅预览与防串线校验）。"""

import copy
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional
import urllib.parse
import urllib.request
import yaml

from . import clash_client, config
from .guard_engine import default_respawn_mihomo, is_port_listening

_MGR_LOCK = threading.RLock()

RESERVED_PORTS = {5001, 7788, 8082, 8083, 8317}

COLOR_PRESETS = [
    {"name": "海蓝", "badge_color": "#0369a1", "taskbar_color": "#0284c7", "taskbar_border": "#7dd3fc"},
    {"name": "翠绿", "badge_color": "#15803d", "taskbar_color": "#16a34a", "taskbar_border": "#86efac"},
    {"name": "琥珀", "badge_color": "#c2410c", "taskbar_color": "#ea580c", "taskbar_border": "#fdba74"},
    {"name": "紫罗兰", "badge_color": "#6d28d9", "taskbar_color": "#7c3aed", "taskbar_border": "#c4b5fd"},
    {"name": "玫红", "badge_color": "#be185d", "taskbar_color": "#db2777", "taskbar_border": "#f9a8d4"},
    {"name": "青碧", "badge_color": "#0f766e", "taskbar_color": "#0d9488", "taskbar_border": "#5eead4"},
    {"name": "靛蓝", "badge_color": "#4338ca", "taskbar_color": "#4f46e5", "taskbar_border": "#a5b4fc"},
    {"name": "赤红", "badge_color": "#b91c1c", "taskbar_color": "#dc2626", "taskbar_border": "#fca5a5"},
]

_PORT_RANGE_MIN = 1
_PORT_RANGE_MAX = 65535


def _load_editable_raw_config(config_file: Optional[Path] = None) -> dict:
    """读取当前用于编辑持久化到 config.local.json 的完整原始配置字典。"""
    target = config_file or config.LOCAL_CONFIG_FILE
    if target == config.LOCAL_CONFIG_FILE and not config.USING_EXAMPLE_CONFIG and target.exists():
        return config.get_raw_config_copy()
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    raw = config.get_raw_config_copy()
    if not raw:
        raw = {
            "app_name": config.APP_NAME,
            "panel": {
                "host": config.PANEL_HOST,
                "port": config.PANEL_PORT,
                "check_interval_sec": config.CHECK_INTERVAL_SEC,
                "max_fails_before_rescue": config.MAX_FAILS_BEFORE_RESCUE,
                "delay_test_url": config.DELAY_TEST_URL,
            },
            "paths": {},
            "channels": [],
            "accounts": [],
            "subscription_sync": {},
            "health_checks": {},
        }
    return raw


def save_raw_config(raw_cfg: dict, config_file: Optional[Path] = None) -> dict:
    """原子写入本地私有配置并触发内存配置原地热重载。"""
    target = config_file or config.LOCAL_CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    if target == config.LOCAL_CONFIG_FILE:
        return config.reload_runtime_config(raw_cfg, using_example=False)
    return config.reload_runtime_config(raw_cfg, using_example=False)


def parse_proxy_uri(raw: str) -> dict:
    """解析常见 HTTP/HTTPS/SOCKS5 代理链接或 host:port[:user:pass] 简写。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("请输入代理地址或连接串")

    if "://" in s:
        parsed = urllib.parse.urlsplit(s)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https", "socks5", "socks5h", "socks"):
            raise ValueError(f"暂不支持的代理协议：{scheme}（仅支持 HTTP/HTTPS/SOCKS5）")
        ptype = "socks5" if scheme.startswith("socks") else "http"
        tls = scheme == "https"
        host = (parsed.hostname or "").strip()
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("代理端口格式无效，请检查端口号")
        username = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
    else:
        ptype = "http"
        tls = False
        if "@" in s:
            creds, addr = s.rsplit("@", 1)
            if ":" in creds:
                u, p = creds.split(":", 1)
                username, password = u, p
            else:
                username, password = creds, ""
            host, port = _split_host_port(addr)
        else:
            parts = s.split(":")
            if len(parts) == 2:
                host, port = _split_host_port(s)
                username, password = "", ""
            elif len(parts) == 4 and not s.startswith("["):
                host = parts[0].strip()
                port = _validate_port(parts[1])
                username = parts[2]
                password = parts[3]
            else:
                raise ValueError("代理格式无法识别，请使用 协议://账号:密码@地址:端口 或 地址:端口")

    if not host:
        raise ValueError("代理服务器地址不能为空")
    port = _validate_port(port)
    return {
        "type": ptype,
        "server": host,
        "port": port,
        "username": username,
        "password": password,
        "tls": tls,
    }


def _validate_port(val) -> int:
    try:
        p = int(str(val).strip())
    except (TypeError, ValueError):
        raise ValueError("端口号必须是 1~65535 之间的整数")
    if p < _PORT_RANGE_MIN or p > _PORT_RANGE_MAX:
        raise ValueError("端口号必须在 1~65535 之间")
    return p


def _split_host_port(addr: str) -> tuple[str, int]:
    a = addr.strip()
    if a.startswith("["):
        end = a.find("]")
        if end == -1:
            raise ValueError("IPv6 地址缺少闭合括号")
        host = a[1:end].strip()
        rest = a[end + 1 :].strip()
        if not rest.startswith(":"):
            raise ValueError("缺少代理端口号")
        return host, _validate_port(rest[1:])
    if ":" not in a:
        raise ValueError("缺少代理端口号（例如 1.2.3.4:8080）")
    host, port_str = a.rsplit(":", 1)
    return host.strip(), _validate_port(port_str)


def _is_port_available(port: int) -> bool:
    if port in RESERVED_PORTS or is_port_listening(port, timeout=0.15):
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def allocate_free_port(
    start: int,
    used_ports: set[int] | None = None,
    port_avail_fn: Optional[Callable[[int], bool]] = None,
) -> int:
    """从指定起始端口开始自动分配一个未被配置与系统占用的空闲端口。"""
    used = set(used_ports or set()) | RESERVED_PORTS
    check_fn = port_avail_fn or _is_port_available
    for port in range(max(1024, int(start)), 65536):
        if port in used:
            continue
        if check_fn(port):
            return port
    raise RuntimeError(f"未能从端口 {start} 起分配到空闲端口")


def _slugify_id(prefix: str, text: str, existing: set[str]) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    if ascii_part:
        base = f"{prefix}_{ascii_part[:20]}"
    else:
        base = f"{prefix}_{int(time.time() * 1000) % 1000000}"
    candidate = base
    idx = 2
    while candidate in existing:
        candidate = f"{base}_{idx}"
        idx += 1
    return candidate


def _resolve_profile_path(clash_dir: Path, profile_file: Optional[str]) -> tuple[Optional[Path], str, Optional[str]]:
    profiles_yaml = clash_dir / "profiles.yaml"
    if not profiles_yaml.exists():
        return None, "", "未找到本机 Clash Verge 订阅索引"
    meta = yaml.safe_load(profiles_yaml.read_text(encoding="utf-8")) or {}
    items = meta.get("items") or []

    target_file = ""
    if profile_file:
        safe_name = Path(str(profile_file)).name
        for it in items:
            if it.get("file") == safe_name:
                target_file = safe_name
                break
        if not target_file:
            candidate = clash_dir / "profiles" / safe_name
            if candidate.is_file():
                target_file = safe_name
    if not target_file:
        keyword = str((config.SUBSCRIPTION_SYNC or {}).get("profile_keyword") or "").strip()
        if keyword:
            for it in items:
                if keyword in str(it.get("name") or "") and it.get("file"):
                    target_file = str(it["file"])
                    break
    if not target_file:
        cur_uid = meta.get("current")
        for it in items:
            if it.get("uid") == cur_uid and it.get("file"):
                target_file = str(it["file"])
                break
    if not target_file:
        for it in items:
            if it.get("file"):
                target_file = str(it["file"])
                break
    if not target_file:
        return None, "", "未在 Clash Verge 中定位到可用订阅文件"

    sub_path = clash_dir / "profiles" / Path(target_file).name
    if not sub_path.is_file():
        return None, target_file, "订阅本地缓存文件不存在，请先在 Clash 客户端更新一次订阅"
    return sub_path, target_file, None


def list_clash_subscriptions(clash_dir: Optional[Path] = None) -> dict:
    """列出本机 Clash Verge 订阅配置清单（仅返回名称、文件名与节点数，绝不泄密）。"""
    cdir = clash_dir or config.CLASH_VERGE_DIR
    profiles_yaml = cdir / "profiles.yaml"
    if not profiles_yaml.exists():
        return {"ok": False, "error": "未找到本机 Clash Verge 订阅索引", "subscriptions": []}
    try:
        meta = yaml.safe_load(profiles_yaml.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return {"ok": False, "error": f"读取订阅索引失败：{exc}", "subscriptions": []}

    cur_uid = meta.get("current")
    subs: list[dict] = []
    for it in meta.get("items") or []:
        if not isinstance(it, dict):
            continue
        fname = str(it.get("file") or "").strip()
        if not fname:
            continue
        pfile = cdir / "profiles" / Path(fname).name
        if not pfile.is_file():
            continue
        proxy_count = 0
        try:
            pdata = yaml.safe_load(pfile.read_text(encoding="utf-8")) or {}
            proxy_count = len(pdata.get("proxies") or [])
        except Exception:
            proxy_count = 0
        subs.append({
            "uid": str(it.get("uid") or ""),
            "name": str(it.get("name") or fname),
            "file": Path(fname).name,
            "proxy_count": proxy_count,
            "is_current": it.get("uid") == cur_uid,
        })
    return {"ok": True, "subscriptions": subs}


def _subscriptions_cache_dir(runtime_dir: Optional[Path] = None) -> Path:
    return (runtime_dir or config.RUNTIME_DIR) / "subscriptions"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _validate_remote_sub_url(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        raise ValueError("请填写远程订阅链接")
    parsed = urllib.parse.urlsplit(s)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("订阅链接必须以 http:// 或 https:// 开头")
    return s


def parse_subscription_yaml_bytes(raw: bytes) -> list[dict]:
    """解析并校验标准 Clash/Mihomo 订阅 YAML 内容，返回节点列表。"""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    try:
        data = yaml.safe_load(text)
    except Exception:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("proxies"), list) or not data.get("proxies"):
        raise ValueError("当前链接返回的内容不是标准 Clash/Mihomo 订阅格式，请在机场复制 Clash 专用订阅链接")
    proxies = [p for p in data["proxies"] if isinstance(p, dict) and p.get("name")]
    if not proxies:
        raise ValueError("订阅中未找到任何有效节点")
    return proxies


def fetch_remote_subscription_bytes(
    url: str,
    fetch_mode: str = "direct",
    proxy_port: int | None = None,
    timeout: float = 15.0,
) -> bytes:
    """拉取远程订阅原始内容（可指定直连或经本机指定代理端口）。"""
    clean_url = _validate_remote_sub_url(url)
    if fetch_mode == "proxy" and proxy_port:
        p = _validate_port(proxy_port)
        proxy_url = f"http://127.0.0.1:{p}"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        clean_url,
        headers={"User-Agent": "clash-verge/v2.0.0"},
        method="GET",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _load_proxies_by_sub_ref(
    sub_ref: Optional[str],
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> tuple[list[dict], str, Optional[str]]:
    """按统一订阅引用（remote:<id> / clash:<file> / <file>）读取原始节点列表。"""
    ref = str(sub_ref or "").strip()
    if ref.startswith("remote:"):
        sub_id = Path(ref[len("remote:") :]).name
        cache_file = _subscriptions_cache_dir(runtime_dir) / f"{sub_id}.yaml"
        if not cache_file.is_file():
            return [], ref, "该远程订阅尚未缓存或文件不存在，请先点击刷新更新"
        try:
            data = yaml.safe_load(cache_file.read_text(encoding="utf-8")) or {}
            proxies = [p for p in (data.get("proxies") or []) if isinstance(p, dict) and p.get("name")]
            return proxies, ref, None
        except Exception as exc:
            return [], ref, f"读取远程订阅缓存失败：{exc}"

    fname = ref[len("clash:") :] if ref.startswith("clash:") else ref
    cdir = clash_dir or config.CLASH_VERGE_DIR
    sub_path, resolved_file, err = _resolve_profile_path(cdir, fname or None)
    if err or not sub_path:
        return [], ref or resolved_file, err or "未找到订阅文件"
    try:
        sub_data = yaml.safe_load(sub_path.read_text(encoding="utf-8")) or {}
        proxies = [p for p in (sub_data.get("proxies") or []) if isinstance(p, dict) and p.get("name")]
        resolved_ref = f"clash:{resolved_file}" if ref.startswith("clash:") else resolved_file
        return proxies, resolved_ref, None
    except Exception as exc:
        return [], ref or resolved_file, f"读取订阅缓存失败：{exc}"


def list_all_subscriptions(
    clash_dir: Optional[Path] = None,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """合并返回本机 Clash Verge 订阅与管理台添加的远程订阅清单（严格脱敏）。"""
    subs: list[dict] = []
    clash_res = list_clash_subscriptions(clash_dir=clash_dir)
    for item in clash_res.get("subscriptions") or []:
        fname = item.get("file", "")
        subs.append({
            "ref": f"clash:{fname}",
            "source": "clash_verge",
            "id": fname,
            "name": item.get("name") or fname,
            "file": fname,
            "proxy_count": int(item.get("proxy_count") or 0),
            "is_current": bool(item.get("is_current")),
        })

    raw = _load_editable_raw_config(config_file)
    cache_dir = _subscriptions_cache_dir(runtime_dir)
    for rs in raw.get("remote_subscriptions") or []:
        if not isinstance(rs, dict) or not rs.get("id"):
            continue
        sid = str(rs["id"])
        cache_file = cache_dir / f"{sid}.yaml"
        pcount = int(rs.get("proxy_count") or 0)
        if cache_file.is_file() and pcount == 0:
            try:
                cdata = yaml.safe_load(cache_file.read_text(encoding="utf-8")) or {}
                pcount = len(cdata.get("proxies") or [])
            except Exception:
                pass
        subs.append({
            "ref": f"remote:{sid}",
            "source": "remote",
            "id": sid,
            "name": str(rs.get("name") or sid),
            "file": f"remote:{sid}",
            "url": str(rs.get("url") or ""),
            "fetch_mode": str(rs.get("fetch_mode") or "direct"),
            "proxy_port": rs.get("proxy_port"),
            "proxy_count": pcount,
            "updated_at": str(rs.get("updated_at") or ""),
            "last_error": str(rs.get("last_error") or ""),
        })

    return {
        "ok": True,
        "subscriptions": subs,
        "clash_error": None if clash_res.get("ok") else clash_res.get("error"),
    }


def _save_remote_sub_cache(sub_id: str, proxies: list[dict], runtime_dir: Optional[Path] = None) -> Path:
    cache_dir = _subscriptions_cache_dir(runtime_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{sub_id}.yaml"
    cache_file.write_text(
        yaml.safe_dump({"proxies": proxies}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return cache_file


def create_remote_subscription(
    payload: dict,
    fetch_now: bool = True,
    fetch_fn: Optional[Callable[[str, str, int | None], bytes]] = None,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """添加远程订阅链接并立即拉取缓存到本地隐私目录。"""
    with _MGR_LOCK:
        name = str(payload.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "请填写订阅名称"}
        try:
            url = _validate_remote_sub_url(str(payload.get("url") or ""))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        fetch_mode = str(payload.get("fetch_mode") or "direct").strip()
        if fetch_mode not in ("direct", "proxy"):
            fetch_mode = "direct"
        proxy_port = None
        if fetch_mode == "proxy":
            try:
                proxy_port = _validate_port(payload.get("proxy_port"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

        raw = _load_editable_raw_config(config_file)
        rsubs = raw.setdefault("remote_subscriptions", [])
        existing_ids = {str(x.get("id")) for x in rsubs if x.get("id")}
        sub_id = _slugify_id("sub", name, existing_ids)

        proxy_count = 0
        updated_at = ""
        last_error = ""
        if fetch_now:
            fetcher = fetch_fn or fetch_remote_subscription_bytes
            try:
                raw_bytes = fetcher(url, fetch_mode, proxy_port)
                proxies = parse_subscription_yaml_bytes(raw_bytes)
                _save_remote_sub_cache(sub_id, proxies, runtime_dir=runtime_dir)
                proxy_count = len(proxies)
                updated_at = _now_str()
            except Exception as exc:
                return {"ok": False, "error": f"拉取或解析订阅失败：{exc}"}

        entry = {
            "id": sub_id,
            "name": name,
            "url": url,
            "fetch_mode": fetch_mode,
            "proxy_port": proxy_port,
            "proxy_count": proxy_count,
            "updated_at": updated_at,
            "last_error": last_error,
        }
        rsubs.append(entry)
        save_raw_config(raw, config_file)
        config.append_log(f"已添加远程订阅：{name}（共 {proxy_count} 条节点）")
        return {"ok": True, "subscription": {"ref": f"remote:{sub_id}", "source": "remote", **entry}}


def update_remote_subscription(
    sub_id: str,
    payload: dict,
    fetch_now: bool = False,
    fetch_fn: Optional[Callable[[str, str, int | None], bytes]] = None,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """编辑已有远程订阅的名称、链接或拉取方式，可选立即重新拉取。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        rsubs = raw.setdefault("remote_subscriptions", [])
        target = next((x for x in rsubs if x.get("id") == sub_id), None)
        if not target:
            return {"ok": False, "error": "未找到该远程订阅"}

        name = str(payload.get("name") if "name" in payload else target.get("name") or sub_id).strip()
        if not name:
            return {"ok": False, "error": "订阅名称不能为空"}
        try:
            url = _validate_remote_sub_url(
                str(payload.get("url") if "url" in payload else target.get("url") or "")
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        fetch_mode = str(payload.get("fetch_mode") or target.get("fetch_mode") or "direct").strip()
        if fetch_mode not in ("direct", "proxy"):
            fetch_mode = "direct"
        proxy_port = target.get("proxy_port")
        if fetch_mode == "proxy":
            try:
                proxy_port = _validate_port(
                    payload.get("proxy_port") if "proxy_port" in payload else proxy_port
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        else:
            proxy_port = None

        target["name"] = name
        target["url"] = url
        target["fetch_mode"] = fetch_mode
        target["proxy_port"] = proxy_port

        if fetch_now:
            fetcher = fetch_fn or fetch_remote_subscription_bytes
            try:
                raw_bytes = fetcher(url, fetch_mode, proxy_port)
                proxies = parse_subscription_yaml_bytes(raw_bytes)
                _save_remote_sub_cache(sub_id, proxies, runtime_dir=runtime_dir)
                target["proxy_count"] = len(proxies)
                target["updated_at"] = _now_str()
                target["last_error"] = ""
            except Exception as exc:
                return {"ok": False, "error": f"拉取或解析订阅失败：{exc}"}

        save_raw_config(raw, config_file)
        config.append_log(f"已更新远程订阅配置：{name}")
        return {"ok": True, "subscription": {"ref": f"remote:{sub_id}", "source": "remote", **target}}


def delete_remote_subscription(
    sub_id: str,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """删除远程订阅配置及本地缓存文件。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        rsubs = raw.setdefault("remote_subscriptions", [])
        target = next((x for x in rsubs if x.get("id") == sub_id), None)
        if not target:
            return {"ok": False, "error": "未找到该远程订阅"}

        raw["remote_subscriptions"] = [x for x in rsubs if x.get("id") != sub_id]
        cache_file = _subscriptions_cache_dir(runtime_dir) / f"{Path(sub_id).name}.yaml"
        if cache_file.is_file():
            try:
                cache_file.unlink()
            except OSError:
                pass
        save_raw_config(raw, config_file)
        config.append_log(f"已删除远程订阅：{target.get('name', sub_id)}")
        return {"ok": True, "message": f"已删除订阅「{target.get('name', sub_id)}」"}


def refresh_subscription(
    sub_ref: str,
    fetch_fn: Optional[Callable[[str, str, int | None], bytes]] = None,
    clash_dir: Optional[Path] = None,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """刷新指定远程订阅或重读本机 Clash Verge 订阅缓存。"""
    ref = str(sub_ref or "").strip()
    if ref.startswith("remote:"):
        sub_id = Path(ref[len("remote:") :]).name
        with _MGR_LOCK:
            raw = _load_editable_raw_config(config_file)
            rsubs = raw.setdefault("remote_subscriptions", [])
            target = next((x for x in rsubs if x.get("id") == sub_id), None)
            if not target:
                return {"ok": False, "error": "未找到该远程订阅"}
            fetcher = fetch_fn or fetch_remote_subscription_bytes
            try:
                raw_bytes = fetcher(
                    str(target["url"]),
                    str(target.get("fetch_mode") or "direct"),
                    target.get("proxy_port"),
                )
                proxies = parse_subscription_yaml_bytes(raw_bytes)
                _save_remote_sub_cache(sub_id, proxies, runtime_dir=runtime_dir)
                target["proxy_count"] = len(proxies)
                target["updated_at"] = _now_str()
                target["last_error"] = ""
                save_raw_config(raw, config_file)
                config.append_log(f"已刷新远程订阅：{target.get('name', sub_id)}（{len(proxies)} 条节点）")
                return {
                    "ok": True,
                    "proxy_count": len(proxies),
                    "updated_at": target["updated_at"],
                    "subscription": {"ref": ref, "source": "remote", **target},
                }
            except Exception as exc:
                target["last_error"] = str(exc)
                save_raw_config(raw, config_file)
                return {"ok": False, "error": f"刷新失败：{exc}"}

    proxies, resolved_ref, err = _load_proxies_by_sub_ref(ref, clash_dir=clash_dir, runtime_dir=runtime_dir)
    if err:
        return {"ok": False, "error": err}
    return {"ok": True, "proxy_count": len(proxies), "ref": resolved_ref}


def list_subscription_proxies(
    sub_ref: Optional[str],
    query: str = "",
    proto: str = "",
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """读取并按关键字与协议筛选订阅节点（严格脱敏，仅返回名称、协议与基础能力标记）。"""
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        sub_ref, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return {"ok": False, "error": err, "items": [], "protocols": [], "total": 0}

    protocols = sorted({str(p.get("type") or "").lower() for p in proxies if p.get("type")})
    q = str(query or "").strip().lower()
    pr = str(proto or "").strip().lower()

    items: list[dict] = []
    for p in proxies:
        name = str(p.get("name") or "")
        ptype = str(p.get("type") or "").lower()
        if q and q not in name.lower():
            continue
        if pr and ptype != pr:
            continue
        items.append({
            "name": name,
            "type": ptype,
            "udp": bool(p.get("udp", False)),
            "tls": bool(p.get("tls", False)),
        })

    return {
        "ok": True,
        "sub_ref": resolved_ref,
        "total": len(items),
        "protocols": protocols,
        "items": items[:500],
    }


def preview_subscription_nodes(
    profile_file: Optional[str],
    include_all: list[str] | None = None,
    include_any: list[str] | None = None,
    exclude_any: list[str] | None = None,
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """按关键词筛选并返回匹配到的订阅节点名称预览（不含服务器或密钥信息）。"""
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        profile_file, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return {"ok": False, "error": err, "names": [], "total": 0}

    rule = {
        "include_all": [str(x).strip() for x in (include_all or []) if str(x).strip()],
        "include_any": [str(x).strip() for x in (include_any or []) if str(x).strip()],
        "exclude_any": [str(x).strip() for x in (exclude_any or []) if str(x).strip()],
    }
    grouped = clash_client.filter_subscription_proxies(proxies, {"preview": rule})
    matched = grouped.get("preview") or []
    names = [str(p.get("name") or "") for p in matched if p.get("name")]
    return {
        "ok": True,
        "profile_file": resolved_ref,
        "total": len(names),
        "names": names[:200],
    }


def _match_subscription_proxies(
    profile_file: Optional[str],
    rule: dict,
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> tuple[list[dict], str, Optional[str]]:
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        profile_file, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return [], "", err
    grouped = clash_client.filter_subscription_proxies(proxies, {"target": rule})
    return grouped.get("target") or [], resolved_ref, None


def _pick_proxies_by_names(
    sub_ref: Optional[str],
    selected_names: list[str],
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> tuple[list[dict], str, Optional[str]]:
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        sub_ref, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return [], "", err
    wanted = {str(n) for n in selected_names if str(n)}
    picked = [p for p in proxies if str(p.get("name") or "") in wanted]
    return picked, resolved_ref, None


def write_channel_mihomo_config(
    ch_id: str,
    port: int,
    ctrl_port: int,
    group: str,
    proxies: list[dict],
    runtime_dir: Optional[Path] = None,
) -> Path:
    """为受控通道生成独立 Mihomo 运行配置 YAML。"""
    rt_root = runtime_dir or config.RUNTIME_DIR
    ch_dir = rt_root / ch_id
    ch_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ch_dir / "config.yaml"

    proxy_names = [str(p["name"]) for p in proxies if isinstance(p, dict) and p.get("name")]
    cfg_obj = {
        "mixed-port": int(port),
        "allow-lan": False,
        "mode": "rule",
        "log-level": "warning",
        "external-controller": f"127.0.0.1:{int(ctrl_port)}",
        **clash_client.DEFAULT_MIHOMO_STABILITY_OPTIONS,
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": group,
                "type": "select",
                "proxies": proxy_names,
            }
        ],
        "rules": [f"MATCH,{group}"],
    }
    cfg_path.write_text(
        yaml.safe_dump(cfg_obj, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return cfg_path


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


def _normalize_keywords(val) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        parts = re.split(r"[,，\s]+", val.strip())
        return [x for x in parts if x]
    return []


def _build_manual_proxy_entry(node_name: str, mp: dict) -> dict:
    entry = {
        "name": node_name,
        "type": mp["type"],
        "server": mp["server"],
        "port": int(mp["port"]),
    }
    if mp.get("username"):
        entry["username"] = str(mp["username"])
    if mp.get("password"):
        entry["password"] = str(mp["password"])
    if mp.get("tls"):
        entry["tls"] = True
    return entry


def _extract_manual_proxy_from_payload(payload: dict, existing_mp: Optional[dict] = None) -> dict:
    uri = str(payload.get("proxy_uri") or "").strip()
    if uri:
        return parse_proxy_uri(uri)

    mp_in = payload.get("manual_proxy") if isinstance(payload.get("manual_proxy"), dict) else payload
    ptype = str(mp_in.get("proxy_type") or mp_in.get("type") or (existing_mp or {}).get("type") or "http").lower()
    if ptype not in ("http", "socks5"):
        raise ValueError("代理类型仅支持 http 或 socks5")
    server = str(mp_in.get("server") or (existing_mp or {}).get("server") or "").strip()
    if not server:
        raise ValueError("请填写代理服务器地址")
    port = _validate_port(mp_in.get("proxy_port") or mp_in.get("port") or (existing_mp or {}).get("port"))
    username = str(
        mp_in.get("username")
        if "username" in mp_in
        else ((existing_mp or {}).get("username") or "")
    ).strip()

    keep_pw = bool(payload.get("keep_password", True))
    raw_pw = mp_in.get("password")
    if raw_pw is not None and str(raw_pw) != "":
        password = str(raw_pw)
    elif keep_pw and existing_mp:
        password = str(existing_mp.get("password") or "")
    else:
        password = ""

    tls = bool(mp_in.get("tls")) if "tls" in mp_in else bool((existing_mp or {}).get("tls", False))
    return {
        "type": ptype,
        "server": server,
        "port": port,
        "username": username,
        "password": password,
        "tls": tls,
    }


def _sanitized_channel_dict(ch: dict, sub_rules: dict) -> dict:
    cid = ch.get("id", "")
    source_type = ch.get("source_type")
    if not source_type:
        if not ch.get("managed"):
            source_type = "local_port"
        elif ch.get("manual_proxy"):
            source_type = "manual_proxy"
        else:
            source_type = "subscription"

    out = {
        "id": cid,
        "label": ch.get("label", cid),
        "region": ch.get("region", ""),
        "port": int(ch.get("port") or 0),
        "ctrl_port": int(ch.get("ctrl_port") or 0) if ch.get("managed") else None,
        "group": ch.get("group", ""),
        "managed": bool(ch.get("managed")),
        "source_type": source_type,
        "default_lock_mode": ch.get("default_lock_mode", "strict_ip"),
        "supports_residential_mode": bool(ch.get("trusted_country")),
    }
    if isinstance(ch.get("node_tags"), dict):
        out["node_tags"] = copy.deepcopy(ch["node_tags"])
    if source_type == "subscription":
        out["profile_file"] = ch.get("profile_file") or ""
        out["rule"] = copy.deepcopy(sub_rules.get(cid) or ch.get("rule") or {})
    elif source_type == "manual_proxy":
        mp = ch.get("manual_proxy") or {}
        out["manual_proxy_summary"] = {
            "type": mp.get("type", "http"),
            "server": mp.get("server", ""),
            "port": mp.get("port", 0),
            "username": mp.get("username", ""),
            "has_password": bool(mp.get("password")),
            "tls": bool(mp.get("tls", False)),
        }
    return out


def get_sanitized_channel_config(ch_id: str) -> Optional[dict]:
    """获取指定通道的脱敏配置（绝不返回代理密码明文）。"""
    raw = _load_editable_raw_config()
    sub_rules = (raw.get("subscription_sync") or {}).get("channel_rules") or {}
    for ch in raw.get("channels") or []:
        if ch.get("id") == ch_id:
            return _sanitized_channel_dict(ch, sub_rules)
    return None


_VALID_NODE_TAG_LEVELS = ("ok", "info", "warn", "bad")


def set_channel_node_tag(
    ch_id: str,
    node_name: str,
    text: str = "",
    level: str = "info",
    engine=None,
    config_file: Optional[Path] = None,
) -> dict:
    """为指定托管通道下的节点新增、更新或清除展示标注（text 留空即清除）。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target:
            return {"ok": False, "error": "未找到该节点通道"}
        if not target.get("managed"):
            return {"ok": False, "error": "仅托管代理通道支持节点标注"}

        clean_node = str(node_name or "").strip()
        if not clean_node:
            return {"ok": False, "error": "缺少节点名称"}

        clean_text = str(text or "").strip()[:32]
        clean_level = str(level or "info").strip().lower()
        if clean_level not in _VALID_NODE_TAG_LEVELS:
            clean_level = "info"

        tags = target.get("node_tags")
        tags = dict(tags) if isinstance(tags, dict) else {}
        if not clean_text:
            tags.pop(clean_node, None)
            if tags:
                target["node_tags"] = tags
            else:
                target.pop("node_tags", None)
        else:
            tags[clean_node] = {"text": clean_text, "level": clean_level}
            target["node_tags"] = tags

        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        return {
            "ok": True,
            "channel_id": ch_id,
            "node_name": clean_node,
            "tag": (target.get("node_tags") or {}).get(clean_node),
            "node_tags": copy.deepcopy(target.get("node_tags") or {}),
        }


def _used_ports_from_raw(raw: dict) -> set[int]:
    ports: set[int] = set()
    for ch in raw.get("channels") or []:
        if ch.get("port"):
            ports.add(int(ch["port"]))
        if ch.get("ctrl_port"):
            ports.add(int(ch["ctrl_port"]))
    return ports


def create_channel(
    payload: dict,
    engine=None,
    start_process: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    clash_dir: Optional[Path] = None,
    port_avail_fn: Optional[Callable[[int], bool]] = None,
    respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
) -> dict:
    """新增代理节点通道（支持从订阅筛选、手动独享代理、绑定本机现成端口）。"""
    with _MGR_LOCK:
        label = str(payload.get("label") or "").strip()
        if not label:
            return {"ok": False, "error": "请填写节点通道名称"}
        region = str(payload.get("region") or label).strip()
        source_type = str(payload.get("source_type") or "subscription").strip()
        if source_type not in ("subscription", "manual_proxy", "local_port"):
            return {"ok": False, "error": "不支持的节点来源类型"}

        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        existing_ids = {str(c.get("id")) for c in channels_list if c.get("id")}
        req_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(payload.get("id") or "").strip()).lower()
        ch_id = req_id if (req_id and req_id not in existing_ids) else _slugify_id("ch", label, existing_ids)

        used_ports = _used_ports_from_raw(raw)
        rt_dir = runtime_dir or config.RUNTIME_DIR

        if source_type == "local_port":
            try:
                port = _validate_port(payload.get("port"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if any(int(c.get("port") or 0) == port for c in channels_list):
                return {"ok": False, "error": f"端口 {port} 已被其他通道占用，请直接绑定该通道"}
            new_ch = {
                "id": ch_id,
                "label": label,
                "region": region,
                "port": port,
                "managed": False,
                "source_type": "local_port",
            }
            channels_list.append(new_ch)
            save_raw_config(raw, config_file)
            if engine is not None:
                engine.reload_from_config()
            config.append_log(f"已新增本机端口通道：{label}（端口 {port}）")
            return {"ok": True, "channel": _sanitized_channel_dict(new_ch, {})}

        # 托管通道（subscription / manual_proxy）
        avail_checker = port_avail_fn or (lambda p: not is_port_listening(p))
        raw_port = payload.get("port")
        if raw_port is not None and str(raw_port).strip() != "":
            try:
                port = _validate_port(raw_port)
            except ValueError as exc:
                return {"ok": False, "error": f"本地代理端口无效：{exc}"}
            if port in RESERVED_PORTS:
                return {"ok": False, "error": f"端口 {port} 为系统保留端口，请更换"}
            if port in used_ports:
                return {"ok": False, "error": f"端口 {port} 已被已有通道占用，请更换"}
            if not avail_checker(port):
                return {"ok": False, "error": f"本地端口 {port} 已被其他程序占用，请换一个端口"}
        else:
            port = allocate_free_port(7893, used_ports, port_avail_fn=port_avail_fn)
        used_ports.add(port)

        raw_ctrl = payload.get("ctrl_port")
        if raw_ctrl is not None and str(raw_ctrl).strip() != "":
            try:
                ctrl_port = _validate_port(raw_ctrl)
            except ValueError as exc:
                return {"ok": False, "error": f"控制端口无效：{exc}"}
            if ctrl_port == port:
                return {"ok": False, "error": "控制端口与本地代理端口不能相同"}
            if ctrl_port in RESERVED_PORTS:
                return {"ok": False, "error": f"控制端口 {ctrl_port} 为系统保留端口，请更换"}
            if ctrl_port in used_ports:
                return {"ok": False, "error": f"控制端口 {ctrl_port} 已被已有通道占用，请更换"}
            if not avail_checker(ctrl_port):
                return {"ok": False, "error": f"控制端口 {ctrl_port} 已被其他程序占用，请换一个端口"}
        else:
            ctrl_port = allocate_free_port(9093, used_ports, port_avail_fn=port_avail_fn)
        used_ports.add(ctrl_port)
        group = ch_id.upper()
        rel_cfg_path = f"runtime/{ch_id}/config.yaml"
        lock_mode = str(payload.get("default_lock_mode") or "strict_ip")
        if lock_mode not in ("strict_ip", "jp_residential"):
            lock_mode = "strict_ip"

        if source_type == "subscription":
            selected_names = [str(n) for n in (payload.get("selected_names") or []) if str(n)]
            sub_ref = str(payload.get("sub_ref") or payload.get("profile_file") or "").strip() or None
            if selected_names:
                matched, resolved_file, err = _pick_proxies_by_names(
                    sub_ref, selected_names, clash_dir=clash_dir, runtime_dir=rt_dir
                )
                if err:
                    return {"ok": False, "error": err}
                if not matched:
                    return {"ok": False, "error": "所选节点在订阅中未找到，请先刷新订阅后再试"}
                rule = {}
            else:
                rule_in = payload.get("rule") if isinstance(payload.get("rule"), dict) else payload
                rule = {
                    "include_all": _normalize_keywords(rule_in.get("include_all")),
                    "include_any": _normalize_keywords(rule_in.get("include_any")),
                    "exclude_any": _normalize_keywords(rule_in.get("exclude_any")),
                }
                if not rule["include_all"] and not rule["include_any"]:
                    return {"ok": False, "error": "请至少填写一个包含关键词，或直接勾选具体节点"}
                matched, resolved_file, err = _match_subscription_proxies(
                    sub_ref, rule, clash_dir=clash_dir, runtime_dir=rt_dir
                )
                if err:
                    return {"ok": False, "error": err}
                if not matched:
                    return {"ok": False, "error": "按当前关键词未在订阅中匹配到任何节点，请调整关键词后预览重试"}

            write_channel_mihomo_config(ch_id, port, ctrl_port, group, matched, runtime_dir=rt_dir)
            new_ch = {
                "id": ch_id,
                "label": label,
                "region": region,
                "port": port,
                "ctrl_port": ctrl_port,
                "group": group,
                "managed": True,
                "source_type": "subscription",
                "profile_file": resolved_file,
                "config_path": rel_cfg_path,
                "default_lock_mode": lock_mode,
            }
            channels_list.append(new_ch)
            if rule:
                sub_sync = raw.setdefault("subscription_sync", {})
                sub_sync.setdefault("channel_rules", {})[ch_id] = rule
        else:
            try:
                mp = _extract_manual_proxy_from_payload(payload)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            node_entry = _build_manual_proxy_entry(label, mp)
            write_channel_mihomo_config(ch_id, port, ctrl_port, group, [node_entry], runtime_dir=rt_dir)
            new_ch = {
                "id": ch_id,
                "label": label,
                "region": region,
                "port": port,
                "ctrl_port": ctrl_port,
                "group": group,
                "managed": True,
                "source_type": "manual_proxy",
                "manual_proxy": mp,
                "config_path": rel_cfg_path,
                "default_lock_mode": "strict_ip",
            }
            channels_list.append(new_ch)

        save_raw_config(raw, config_file)
        if start_process:
            ok_spawn = respawn_fn(ch_id, None)
            if not ok_spawn:
                config.append_log(f"警告：通道 {label} 已保存但后台代理引擎未能成功拉起")
        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已新增托管代理通道：{label}（端口 {port}）")
        sub_rules = (raw.get("subscription_sync") or {}).get("channel_rules") or {}
        return {"ok": True, "channel": _sanitized_channel_dict(new_ch, sub_rules)}


def update_channel(
    ch_id: str,
    payload: dict,
    engine=None,
    reload_running: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    clash_dir: Optional[Path] = None,
    reload_fn: Callable[[int, Path], bool] = clash_client.reload_config,
    respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
) -> dict:
    """编辑已有节点通道并同步更新绑定页面参数与运行配置。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target:
            return {"ok": False, "error": "未找到该节点通道"}

        label = str(payload.get("label") or target.get("label") or ch_id).strip()
        if not label:
            return {"ok": False, "error": "通道名称不能为空"}
        region = str(payload.get("region") or target.get("region") or label).strip()
        target["label"] = label
        target["region"] = region

        rt_dir = runtime_dir or config.RUNTIME_DIR
        port_changed = False

        if not target.get("managed"):
            if "port" in payload and payload["port"] is not None:
                try:
                    new_port = _validate_port(payload["port"])
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                if any(c.get("id") != ch_id and int(c.get("port") or 0) == new_port for c in channels_list):
                    return {"ok": False, "error": f"端口 {new_port} 已被其他通道占用"}
                if int(target.get("port") or 0) != new_port:
                    target["port"] = new_port
                    port_changed = True
        else:
            src_type = str(payload.get("source_type") or target.get("source_type") or ("manual_proxy" if target.get("manual_proxy") else "subscription"))
            if src_type not in ("subscription", "manual_proxy"):
                return {"ok": False, "error": "托管通道不支持直接改为非托管端口类型"}
            target["source_type"] = src_type
            port = int(target.get("port"))
            ctrl_port = int(target.get("ctrl_port"))
            group = str(target.get("group") or ch_id.upper())
            need_rewrite_yaml = False

            if "default_lock_mode" in payload and payload["default_lock_mode"] in ("strict_ip", "jp_residential"):
                if payload["default_lock_mode"] == "jp_residential" and not target.get("trusted_country"):
                    return {"ok": False, "error": "该通道暂未配置可信家宽校验规则，仅支持严锁单 IP"}
                target["default_lock_mode"] = payload["default_lock_mode"]

            if src_type == "subscription":
                target.pop("manual_proxy", None)
                sub_sync = raw.setdefault("subscription_sync", {})
                rules_map = sub_sync.setdefault("channel_rules", {})
                old_rule = rules_map.get(ch_id) or {}
                has_rule_input = any(k in payload for k in ("rule", "include_all", "include_any", "exclude_any", "profile_file"))
                if has_rule_input:
                    rule_in = payload.get("rule") if isinstance(payload.get("rule"), dict) else payload
                    new_rule = {
                        "include_all": _normalize_keywords(rule_in.get("include_all") if "include_all" in rule_in else old_rule.get("include_all")),
                        "include_any": _normalize_keywords(rule_in.get("include_any") if "include_any" in rule_in else old_rule.get("include_any")),
                        "exclude_any": _normalize_keywords(rule_in.get("exclude_any") if "exclude_any" in rule_in else old_rule.get("exclude_any")),
                    }
                    if not new_rule["include_all"] and not new_rule["include_any"]:
                        return {"ok": False, "error": "请至少保留一个包含关键词"}
                    profile_file = str(payload.get("profile_file") if "profile_file" in payload else (target.get("profile_file") or "")).strip() or None
                    matched, resolved_file, err = _match_subscription_proxies(profile_file, new_rule, clash_dir=clash_dir)
                    if err:
                        return {"ok": False, "error": err}
                    if not matched:
                        return {"ok": False, "error": "按修改后的关键词未匹配到任何节点，已取消保存"}
                    target["profile_file"] = resolved_file
                    rules_map[ch_id] = new_rule
                    write_channel_mihomo_config(ch_id, port, ctrl_port, group, matched, runtime_dir=rt_dir)
                    need_rewrite_yaml = True
            else:
                # manual_proxy
                has_mp_input = any(
                    k in payload
                    for k in ("proxy_uri", "manual_proxy", "proxy_type", "type", "server", "proxy_port", "port", "username", "password", "tls")
                )
                if has_mp_input:
                    try:
                        mp = _extract_manual_proxy_from_payload(payload, existing_mp=target.get("manual_proxy"))
                    except ValueError as exc:
                        return {"ok": False, "error": str(exc)}
                    target["manual_proxy"] = mp
                    node_entry = _build_manual_proxy_entry(label, mp)
                    write_channel_mihomo_config(ch_id, port, ctrl_port, group, [node_entry], runtime_dir=rt_dir)
                    need_rewrite_yaml = True

            if need_rewrite_yaml and reload_running:
                cfg_path = rt_dir / ch_id / "config.yaml"
                if is_port_listening(ctrl_port):
                    try:
                        reload_fn(ctrl_port, cfg_path)
                    except Exception:
                        pass
                else:
                    respawn_fn(ch_id, None)

        # 同步绑定该通道的所有页面 port 与 region
        cur_port = int(target.get("port") or 0)
        for acc in raw.get("accounts") or []:
            if acc.get("channel") == ch_id:
                if acc.get("kind", "chrome") == "chrome":
                    acc["port"] = cur_port
                acc["region"] = region
                if port_changed:
                    acc.pop("launch_args", None)

        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已更新节点通道配置：{label}")
        sub_rules = (raw.get("subscription_sync") or {}).get("channel_rules") or {}
        return {"ok": True, "channel": _sanitized_channel_dict(target, sub_rules)}


def delete_channel(
    ch_id: str,
    engine=None,
    stop_process: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    stop_fn: Callable[[str, Path], bool] = stop_channel_mihomo,
) -> dict:
    """删除节点通道（若仍有页面绑定该通道则拦截并提示）。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target:
            return {"ok": False, "error": "未找到该节点通道"}

        bound_names = [
            str(a.get("name") or a.get("id"))
            for a in (raw.get("accounts") or [])
            if a.get("channel") == ch_id
        ]
        if bound_names:
            return {
                "ok": False,
                "error": f"当前仍有页面绑定了「{target.get('label', ch_id)}」（{', '.join(bound_names)}），请先改绑或移除这些页面后再删节点",
            }

        if target.get("managed") and stop_process:
            rt_dir = runtime_dir or config.RUNTIME_DIR
            cfg_rel = str(target.get("config_path") or f"runtime/{ch_id}/config.yaml")
            cfg_p = Path(cfg_rel) if Path(cfg_rel).is_absolute() else (rt_dir.parent / cfg_rel)
            stop_fn(ch_id, cfg_p)

        raw["channels"] = [c for c in channels_list if c.get("id") != ch_id]
        rules_map = (raw.get("subscription_sync") or {}).get("channel_rules")
        if isinstance(rules_map, dict):
            rules_map.pop(ch_id, None)

        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已删除节点通道：{target.get('label', ch_id)}")
    return {"ok": True, "message": f"已删除通道「{target.get('label', ch_id)}」"}


def _resolve_channel_yaml_path(ch: dict, runtime_dir: Optional[Path] = None) -> Path:
    rt_dir = runtime_dir or config.RUNTIME_DIR
    ch_id = str(ch.get("id") or "")
    cfg_rel = str(ch.get("config_path") or f"runtime/{ch_id}/config.yaml")
    p = Path(os.path.expandvars(cfg_rel))
    if p.is_absolute():
        return p
    return rt_dir.parent / p


def _sync_channel_port_to_accounts(raw: dict, ch_id: str, new_port: int, region: Optional[str] = None) -> None:
    for acc in raw.get("accounts") or []:
        if acc.get("channel") == ch_id:
            if acc.get("kind", "chrome") == "chrome":
                acc["port"] = int(new_port)
                acc.pop("launch_args", None)
            if region is not None:
                acc["region"] = region


def apply_subscription_proxies_to_channel(
    ch_id: str,
    sub_ref: str,
    selected_names: list[str],
    replace: bool = False,
    engine=None,
    reload_running: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    clash_dir: Optional[Path] = None,
    reload_fn: Callable[[int, Path], bool] = clash_client.reload_config,
    respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
) -> dict:
    """将指定订阅中勾选的节点追加或覆盖写入目标托管通道并热重载。"""
    with _MGR_LOCK:
        if not selected_names:
            return {"ok": False, "error": "请先勾选至少一条节点"}
        raw = _load_editable_raw_config(config_file)
        target = next((c for c in (raw.get("channels") or []) if c.get("id") == ch_id), None)
        if not target or not target.get("managed"):
            return {"ok": False, "error": "仅托管代理通道支持从订阅写入节点"}

        rt_dir = runtime_dir or config.RUNTIME_DIR
        picked, resolved_ref, err = _pick_proxies_by_names(
            sub_ref, selected_names, clash_dir=clash_dir, runtime_dir=rt_dir
        )
        if err:
            return {"ok": False, "error": err}
        if not picked:
            return {"ok": False, "error": "在所选订阅中未找到勾选的节点"}

        cfg_path = _resolve_channel_yaml_path(target, rt_dir)
        if not cfg_path.is_file():
            return {"ok": False, "error": "通道配置文件不存在"}

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if replace:
            final_proxies = picked
            added = [p["name"] for p in picked]
        else:
            final_proxies, added = clash_client._merge_proxies(cfg.get("proxies") or [], picked)

        group = str(target.get("group") or ch_id.upper())
        cfg["proxies"] = final_proxies
        groups = cfg.get("proxy-groups") or []
        if groups and isinstance(groups[0], dict):
            groups[0]["proxies"] = [p["name"] for p in final_proxies]
            group = str(groups[0].get("name") or group)
        else:
            cfg["proxy-groups"] = [{"name": group, "type": "select", "proxies": [p["name"] for p in final_proxies]}]

        clash_client.ensure_mihomo_stability_options(cfg)
        shutil.copy2(cfg_path, cfg_path.with_suffix(".yaml.bak"))
        cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

        target["profile_file"] = resolved_ref
        save_raw_config(raw, config_file)

        ctrl_port = int(target.get("ctrl_port") or 0)
        if reload_running and ctrl_port:
            if is_port_listening(ctrl_port):
                try:
                    reload_fn(ctrl_port, cfg_path)
                except Exception:
                    pass
            else:
                respawn_fn(ch_id, None)
        if engine is not None:
            engine.reload_from_config()
        mode_txt = "覆盖替换" if replace else "追加合并"
        config.append_log(f"已向通道「{target.get('label', ch_id)}」{mode_txt}节点（共 {len(final_proxies)} 条）")
        return {
            "ok": True,
            "total": len(final_proxies),
            "added_count": len(added),
            "message": f"已{mode_txt}到「{target.get('label', ch_id)}」（现有 {len(final_proxies)} 条节点）",
        }


def _parse_ctrl_port(val, fallback: int) -> int:
    s = str(val or "").strip()
    if ":" in s:
        try:
            return int(s.rsplit(":", 1)[1])
        except ValueError:
            pass
    return int(fallback)


def get_channel_clash_settings(
    ch_id: str,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """读取受控通道的 Clash 核心专业参数（不返回任何节点密码/密钥）。"""
    raw = _load_editable_raw_config(config_file)
    ch = next((c for c in (raw.get("channels") or []) if c.get("id") == ch_id), None)
    if not ch:
        return {"ok": False, "error": "未找到该节点通道"}
    if not ch.get("managed"):
        return {
            "ok": True,
            "managed": False,
            "id": ch_id,
            "label": ch.get("label", ch_id),
            "mixed_port": int(ch.get("port") or 0),
        }

    rt_dir = runtime_dir or config.RUNTIME_DIR
    cfg_path = _resolve_channel_yaml_path(ch, rt_dir)
    if not cfg_path.is_file():
        return {"ok": False, "error": "该通道底层配置文件尚未生成"}
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    dns_raw = cfg.get("dns") if isinstance(cfg.get("dns"), dict) else {}
    nameservers = dns_raw.get("nameserver") if isinstance(dns_raw.get("nameserver"), list) else ["223.5.5.5", "1.1.1.1"]

    return {
        "ok": True,
        "managed": True,
        "id": ch_id,
        "label": ch.get("label", ch_id),
        "mixed_port": int(cfg.get("mixed-port") or ch.get("port") or 0),
        "ctrl_port": _parse_ctrl_port(cfg.get("external-controller"), int(ch.get("ctrl_port") or 9093)),
        "mode": str(cfg.get("mode") or "rule").lower(),
        "allow_lan": bool(cfg.get("allow-lan", False)),
        "ipv6": bool(cfg.get("ipv6", False)),
        "log_level": str(cfg.get("log-level") or "warning").lower(),
        "group": str(ch.get("group") or ch_id.upper()),
        "proxy_count": len(cfg.get("proxies") or []),
        "delay_test_url": str(ch.get("delay_test_url") or config.DELAY_TEST_URL),
        "dns": {
            "enable": bool(dns_raw.get("enable", False)),
            "enhanced_mode": str(dns_raw.get("enhanced-mode") or "fake-ip"),
            "nameserver": [str(x) for x in nameservers if str(x).strip()],
        },
    }


def update_channel_clash_settings(
    ch_id: str,
    payload: dict,
    engine=None,
    reload_running: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    reload_fn: Callable[[int, Path], bool] = clash_client.reload_config,
    stop_fn: Callable[[str, Path], bool] = stop_channel_mihomo,
    respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
    port_check_fn: Callable[[int], bool] = is_port_listening,
) -> dict:
    """更新受控通道的 Clash 专业代理参数，并在端口变化时自动同步绑定页面与平滑重启内核。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target or not target.get("managed"):
            return {"ok": False, "error": "未找到对应的托管通道"}

        rt_dir = runtime_dir or config.RUNTIME_DIR
        cfg_path = _resolve_channel_yaml_path(target, rt_dir)
        if not cfg_path.is_file():
            return {"ok": False, "error": "该通道底层配置文件不存在"}
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

        old_port = int(target.get("port") or cfg.get("mixed-port") or 0)
        old_ctrl_port = int(target.get("ctrl_port") or _parse_ctrl_port(cfg.get("external-controller"), 9093))

        try:
            new_port = _validate_port(payload.get("mixed_port") if "mixed_port" in payload else old_port)
            new_ctrl_port = _validate_port(payload.get("ctrl_port") if "ctrl_port" in payload else old_ctrl_port)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if new_port == new_ctrl_port:
            return {"ok": False, "error": "本地代理端口与控制端口不能相同"}
        if new_port in RESERVED_PORTS or new_ctrl_port in RESERVED_PORTS:
            return {"ok": False, "error": "所选端口属于系统保留端口，请换一个端口号"}

        for other in channels_list:
            if other.get("id") == ch_id:
                continue
            used = {int(other["port"])} if other.get("port") else set()
            if other.get("ctrl_port"):
                used.add(int(other["ctrl_port"]))
            if new_port in used or new_ctrl_port in used:
                return {"ok": False, "error": f"端口与通道「{other.get('label', other.get('id'))}」冲突，请换一个端口"}

        if new_port != old_port and port_check_fn(new_port):
            return {"ok": False, "error": f"目标本地代理端口 {new_port} 已被本机其他程序占用，请更换端口"}
        if new_ctrl_port != old_ctrl_port and port_check_fn(new_ctrl_port):
            return {"ok": False, "error": f"目标控制端口 {new_ctrl_port} 已被本机其他程序占用，请更换端口"}

        mode = str(payload.get("mode") or cfg.get("mode") or "rule").strip().lower()
        if mode not in ("rule", "global", "direct"):
            return {"ok": False, "error": "路由模式仅支持 rule / global / direct"}
        log_level = str(payload.get("log_level") or cfg.get("log-level") or "warning").strip().lower()
        if log_level not in ("silent", "error", "warning", "info", "debug"):
            return {"ok": False, "error": "日志级别无效"}

        allow_lan = bool(payload.get("allow_lan")) if "allow_lan" in payload else bool(cfg.get("allow-lan", False))
        ipv6 = bool(payload.get("ipv6")) if "ipv6" in payload else bool(cfg.get("ipv6", False))

        cfg["mixed-port"] = new_port
        cfg["external-controller"] = f"127.0.0.1:{new_ctrl_port}"
        cfg["mode"] = mode
        cfg["allow-lan"] = allow_lan
        cfg["ipv6"] = ipv6
        cfg["log-level"] = log_level

        if isinstance(payload.get("dns"), dict):
            dns_in = payload["dns"]
            existing_dns = dict(cfg.get("dns")) if isinstance(cfg.get("dns"), dict) else {}
            if dns_in.get("enable"):
                enh = str(dns_in.get("enhanced_mode") or existing_dns.get("enhanced-mode") or "fake-ip").strip()
                if enh not in ("fake-ip", "redir-host"):
                    enh = "fake-ip"
                ns = dns_in.get("nameserver")
                if isinstance(ns, str):
                    ns_list = [x.strip() for x in re.split(r"[,，\s]+", ns) if x.strip()]
                elif isinstance(ns, list):
                    ns_list = [str(x).strip() for x in ns if str(x).strip()]
                else:
                    ns_list = existing_dns.get("nameserver") or ["223.5.5.5", "1.1.1.1"]
                if not ns_list:
                    ns_list = ["223.5.5.5", "1.1.1.1"]
                existing_dns["enable"] = True
                existing_dns["enhanced-mode"] = enh
                existing_dns["nameserver"] = ns_list
                cfg["dns"] = existing_dns
            else:
                existing_dns["enable"] = False
                cfg["dns"] = existing_dns

        clash_client.ensure_mihomo_stability_options(cfg)
        raw_snapshot = copy.deepcopy(raw)
        bak_path = cfg_path.with_suffix(".yaml.bak")
        shutil.copy2(cfg_path, bak_path)
        cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

        target["port"] = new_port
        target["ctrl_port"] = new_ctrl_port
        if "delay_test_url" in payload:
            d_url = str(payload.get("delay_test_url") or "").strip()
            if d_url:
                target["delay_test_url"] = d_url
            else:
                target.pop("delay_test_url", None)

        ports_changed = (new_port != old_port) or (new_ctrl_port != old_ctrl_port)
        if new_port != old_port:
            _sync_channel_port_to_accounts(raw, ch_id, new_port)

        save_raw_config(raw, config_file)

        if reload_running:
            apply_ok = True
            apply_err = ""
            try:
                if ports_changed:
                    stop_fn(ch_id, cfg_path)
                    time.sleep(0.3)
                    apply_ok = bool(respawn_fn(ch_id, None))
                    if not apply_ok:
                        apply_err = "新端口拉起内核失败"
                elif port_check_fn(new_ctrl_port):
                    apply_ok = bool(reload_fn(new_ctrl_port, cfg_path))
                    if not apply_ok:
                        apply_err = "控制接口拒绝重载该配置"
                else:
                    apply_ok = bool(respawn_fn(ch_id, None))
                    if not apply_ok:
                        apply_err = "代理内核启动失败"
            except Exception as exc:
                apply_ok = False
                apply_err = str(exc)

            if not apply_ok:
                if bak_path.is_file():
                    shutil.copy2(bak_path, cfg_path)
                save_raw_config(raw_snapshot, config_file)
                if ports_changed:
                    respawn_fn(ch_id, None)
                if engine is not None:
                    engine.reload_from_config()
                return {
                    "ok": False,
                    "error": f"底层代理重载失败，已自动回滚到修改前配置：{apply_err}",
                }

        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已更新通道「{target.get('label', ch_id)}」专业代理参数（端口 {new_port}，模式 {mode}）")
        return {"ok": True, "settings": get_channel_clash_settings(ch_id, config_file=config_file, runtime_dir=rt_dir)}


def get_channel_raw_yaml(
    ch_id: str,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
) -> dict:
    """读取受控通道底层 YAML 文本内容。"""
    raw = _load_editable_raw_config(config_file)
    ch = next((c for c in (raw.get("channels") or []) if c.get("id") == ch_id), None)
    if not ch or not ch.get("managed"):
        return {"ok": False, "error": "仅托管通道支持直接查看与编辑底层配置文件"}
    cfg_path = _resolve_channel_yaml_path(ch, runtime_dir)
    if not cfg_path.is_file():
        return {"ok": False, "error": "底层配置文件不存在"}
    return {"ok": True, "yaml_text": cfg_path.read_text(encoding="utf-8")}


def save_channel_raw_yaml(
    ch_id: str,
    yaml_text: str,
    engine=None,
    reload_running: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    reload_fn: Callable[[int, Path], bool] = clash_client.reload_config,
    stop_fn: Callable[[str, Path], bool] = stop_channel_mihomo,
    respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
    port_check_fn: Callable[[int], bool] = is_port_listening,
) -> dict:
    """严格校验用户编辑的 YAML 配置，自动留备份并热重载生效。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target or not target.get("managed"):
            return {"ok": False, "error": "仅托管通道支持编辑底层配置文件"}

        try:
            parsed = yaml.safe_load(yaml_text)
        except Exception as exc:
            return {"ok": False, "error": f"YAML 语法有误，请检查缩进与冒号：{exc}"}

        if not isinstance(parsed, dict):
            return {"ok": False, "error": "配置文件根节点必须是键值结构"}
        try:
            new_port = _validate_port(parsed.get("mixed-port"))
        except ValueError as exc:
            return {"ok": False, "error": f"mixed-port 无效：{exc}"}

        ext_ctrl = str(parsed.get("external-controller") or "").strip()
        if not ext_ctrl or ":" not in ext_ctrl:
            return {"ok": False, "error": "配置文件缺少有效的 external-controller（例如 127.0.0.1:9093）"}
        try:
            new_ctrl_port = _validate_port(ext_ctrl.rsplit(":", 1)[1])
        except ValueError as exc:
            return {"ok": False, "error": f"external-controller 端口无效：{exc}"}

        if new_port == new_ctrl_port:
            return {"ok": False, "error": "mixed-port 与 external-controller 端口不能相同"}
        if new_port in RESERVED_PORTS or new_ctrl_port in RESERVED_PORTS:
            return {"ok": False, "error": "端口属于系统保留端口，请换一个端口号"}

        for other in channels_list:
            if other.get("id") == ch_id:
                continue
            used = {int(other["port"])} if other.get("port") else set()
            if other.get("ctrl_port"):
                used.add(int(other["ctrl_port"]))
            if new_port in used or new_ctrl_port in used:
                return {"ok": False, "error": f"端口与通道「{other.get('label', other.get('id'))}」冲突"}

        proxies = parsed.get("proxies")
        groups = parsed.get("proxy-groups")
        if not isinstance(proxies, list) or not proxies:
            return {"ok": False, "error": "配置文件必须包含非空的 proxies 节点列表"}
        if not isinstance(groups, list) or not groups or not isinstance(groups[0], dict) or not groups[0].get("name"):
            return {"ok": False, "error": "配置文件必须包含有效的 proxy-groups 策略组"}

        old_port = int(target.get("port") or 0)
        old_ctrl_port = int(target.get("ctrl_port") or 0)
        if new_port != old_port and port_check_fn(new_port):
            return {"ok": False, "error": f"目标 mixed-port {new_port} 已被本机其他程序占用，请更换端口"}
        if new_ctrl_port != old_ctrl_port and port_check_fn(new_ctrl_port):
            return {"ok": False, "error": f"目标 external-controller 端口 {new_ctrl_port} 已被本机其他程序占用，请更换端口"}

        raw_snapshot = copy.deepcopy(raw)
        rt_dir = runtime_dir or config.RUNTIME_DIR
        cfg_path = _resolve_channel_yaml_path(target, rt_dir)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        bak_path = cfg_path.with_suffix(".yaml.bak")
        if cfg_path.is_file():
            shutil.copy2(cfg_path, bak_path)
        cfg_path.write_text(yaml_text, encoding="utf-8")

        target["port"] = new_port
        target["ctrl_port"] = new_ctrl_port
        target["group"] = str(groups[0]["name"])
        ports_changed = (new_port != old_port) or (new_ctrl_port != old_ctrl_port)
        if new_port != old_port:
            _sync_channel_port_to_accounts(raw, ch_id, new_port)

        save_raw_config(raw, config_file)

        if reload_running:
            apply_ok = True
            apply_err = ""
            try:
                if ports_changed:
                    stop_fn(ch_id, cfg_path)
                    time.sleep(0.3)
                    apply_ok = bool(respawn_fn(ch_id, None))
                    if not apply_ok:
                        apply_err = "新端口拉起内核失败"
                elif port_check_fn(new_ctrl_port):
                    apply_ok = bool(reload_fn(new_ctrl_port, cfg_path))
                    if not apply_ok:
                        apply_err = "控制接口拒绝重载该配置"
                else:
                    apply_ok = bool(respawn_fn(ch_id, None))
                    if not apply_ok:
                        apply_err = "代理内核启动失败"
            except Exception as exc:
                apply_ok = False
                apply_err = str(exc)

            if not apply_ok:
                if bak_path.is_file():
                    shutil.copy2(bak_path, cfg_path)
                save_raw_config(raw_snapshot, config_file)
                if ports_changed:
                    respawn_fn(ch_id, None)
                if engine is not None:
                    engine.reload_from_config()
                return {
                    "ok": False,
                    "error": f"底层代理重载失败，已自动回滚到修改前配置：{apply_err}",
                }

        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已校验并热重载通道「{target.get('label', ch_id)}」的底层配置文件")
        return {"ok": True, "message": "配置校验通过，已留备份并热生效"}


def _env_isolation_key(acc: dict) -> tuple[str, str]:
    udir = str(acc.get("user_data_dir") or "").strip()
    if udir:
        expanded = os.path.expanduser(os.path.expandvars(udir))
        return ("dir", os.path.normpath(expanded).lower())
    return ("default_chrome", "default")


def _check_cross_proxy_conflict(
    candidate: dict,
    accounts_list: list[dict],
    exclude_id: Optional[str] = None,
) -> Optional[str]:
    if candidate.get("kind", "chrome") != "chrome":
        return None
    cand_key = _env_isolation_key(candidate)
    cand_port = int(candidate.get("port") or 0)
    for other in accounts_list:
        if other.get("id") == exclude_id or other.get("kind", "chrome") != "chrome":
            continue
        if _env_isolation_key(other) == cand_key:
            other_port = int(other.get("port") or 0)
            if other_port != cand_port:
                return (
                    f"防串线拦截：所选环境与页面「{other.get('name', other.get('id'))}」"
                    f"（端口 {other_port}）共享同一浏览器资料目录，不能同时走不同节点（端口 {cand_port}）。"
                    "请改选相同节点，或切换为「全新隔离环境」。"
                )
    return None


def _resolve_account_env(
    payload: dict,
    acc_id: str,
    accounts_list: list[dict],
    profiles_base_dir: Optional[Path] = None,
    existing_acc: Optional[dict] = None,
) -> tuple[dict, Optional[str]]:
    env_mode = str(
        payload.get("env_mode")
        or (existing_acc or {}).get("env_mode")
        or ("app" if payload.get("kind") == "app" or (existing_acc or {}).get("kind") == "app" else "isolated")
    ).strip()

    if env_mode == "app":
        has_exec_field = "executable_path" in payload
        raw_exec = str(
            payload.get("executable_path")
            if has_exec_field
            else ((existing_acc or {}).get("executable_path") or "")
        ).strip()
        exec_path = ""
        resolved_pname = ""
        resolved_args: list[str] = []

        if raw_exec:
            low_exec = raw_exec.strip().strip('"').strip("'").lower()
            if low_exec.endswith(".lnk") or low_exec.endswith(".app"):
                res = resolve_desktop_app_path(raw_exec)
                if not res.get("ok"):
                    return {}, str(res.get("error") or "无法解析所填软件路径")
                exec_path = str(res.get("executable_path") or "").strip()
                resolved_pname = str(res.get("process_name") or "").strip()
                resolved_args = list(res.get("app_args") or [])
            else:
                exec_path = config._normalize_exec_path_str(raw_exec)
                resolved_pname = Path(exec_path).name if exec_path else ""

        explicit_pname = str(payload.get("process_name") or "").strip()
        if explicit_pname:
            pname = explicit_pname
        elif resolved_pname and (has_exec_field or not (existing_acc or {}).get("process_name")):
            pname = resolved_pname
        else:
            pname = str((existing_acc or {}).get("process_name") or "").strip()

        if not pname:
            return {}, "绑定桌面软件时请填写进程名或程序路径（例如 Antigravity.exe）"

        if "app_args" in payload:
            app_args = config.normalize_app_args(payload.get("app_args"))
        elif resolved_args:
            app_args = resolved_args
        else:
            app_args = config.normalize_app_args((existing_acc or {}).get("app_args"))

        if "proxy_inject" in payload:
            proxy_inject = bool(payload.get("proxy_inject")) and bool(exec_path)
        elif has_exec_field:
            proxy_inject = bool(exec_path)
        elif existing_acc and "proxy_inject" in existing_acc:
            proxy_inject = bool(existing_acc.get("proxy_inject")) and bool(exec_path)
        else:
            proxy_inject = bool(exec_path)

        out = {
            "kind": "app",
            "env_mode": "app",
            "process_name": pname,
        }
        if exec_path:
            out["executable_path"] = exec_path
            out["proxy_inject"] = proxy_inject
        if app_args:
            out["app_args"] = app_args
        return out, None

    base_profiles = profiles_base_dir or (Path.home() / "ChromeProfiles")
    if env_mode == "isolated":
        existing_dir = (existing_acc or {}).get("user_data_dir") if (existing_acc or {}).get("env_mode") == "isolated" else None
        udir = str(existing_dir or (base_profiles / acc_id))
        Path(os.path.expanduser(os.path.expandvars(udir))).mkdir(parents=True, exist_ok=True)
        return {
            "kind": "chrome",
            "env_mode": "isolated",
            "user_data_dir": udir,
            "profile_dir": None,
        }, None

    if env_mode == "reuse_account":
        target_id = str(payload.get("reuse_account_id") or (existing_acc or {}).get("reuse_account_id") or "").strip()
        ref = next((a for a in accounts_list if a.get("id") == target_id and a.get("kind", "chrome") == "chrome"), None)
        if not ref:
            return {}, "请选择要复用的已有页面环境"
        return {
            "kind": "chrome",
            "env_mode": "reuse_account",
            "reuse_account_id": target_id,
            "user_data_dir": ref.get("user_data_dir"),
            "profile_dir": ref.get("profile_dir"),
            "title_keywords": copy.deepcopy(ref.get("title_keywords") or []),
        }, None

    if env_mode == "custom_dir":
        udir = str(payload.get("user_data_dir") or (existing_acc or {}).get("user_data_dir") or "").strip()
        if not udir:
            return {}, "请填写独立的浏览器数据目录路径"
        Path(os.path.expanduser(os.path.expandvars(udir))).mkdir(parents=True, exist_ok=True)
        return {
            "kind": "chrome",
            "env_mode": "custom_dir",
            "user_data_dir": udir,
            "profile_dir": None,
        }, None

    if env_mode == "chrome_profile":
        pdir = str(payload.get("profile_dir") or (existing_acc or {}).get("profile_dir") or "").strip()
        if not pdir:
            return {}, "请选择或填写默认 Chrome 分身目录名（如 Default、Profile 1）"
        kws = _normalize_keywords(payload.get("title_keywords")) if "title_keywords" in payload else (existing_acc or {}).get("title_keywords") or []
        out = {
            "kind": "chrome",
            "env_mode": "chrome_profile",
            "user_data_dir": None,
            "profile_dir": pdir,
        }
        if kws:
            out["title_keywords"] = kws
        return out, None

    return {}, f"不支持的环境模式：{env_mode}"


def create_account(
    payload: dict,
    engine=None,
    config_file: Optional[Path] = None,
    profiles_base_dir: Optional[Path] = None,
    refresh_icons: bool = True,
) -> dict:
    """新增页面/账号并热生效，自带隔离目录创建与防串线校验。"""
    with _MGR_LOCK:
        name = str(payload.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "请填写页面名称"}
        channel_id = str(payload.get("channel") or "").strip()
        if not channel_id:
            return {"ok": False, "error": "请选择绑定的节点通道"}

        raw = _load_editable_raw_config(config_file)
        channels_map = {c.get("id"): c for c in (raw.get("channels") or []) if c.get("id")}
        ch = channels_map.get(channel_id)
        if not ch:
            return {"ok": False, "error": "所选节点通道不存在"}

        accounts_list = raw.setdefault("accounts", [])
        existing_ids = {str(a.get("id")) for a in accounts_list if a.get("id")}
        req_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(payload.get("id") or "").strip()).lower()
        acc_id = req_id if (req_id and req_id not in existing_ids) else _slugify_id("page", name, existing_ids)

        env_fields, err = _resolve_account_env(
            payload,
            acc_id,
            accounts_list,
            profiles_base_dir=profiles_base_dir,
        )
        if err:
            return {"ok": False, "error": err}

        preset = COLOR_PRESETS[len(accounts_list) % len(COLOR_PRESETS)]
        badge_color = str(payload.get("badge_color") or preset["badge_color"]).strip()
        matched_preset = next((p for p in COLOR_PRESETS if p["badge_color"] == badge_color), preset)
        taskbar_color = str(payload.get("taskbar_color") or matched_preset["taskbar_color"])
        taskbar_border = str(payload.get("taskbar_border") or matched_preset["taskbar_border"])

        start_url = config.normalize_start_url(payload.get("start_url"))
        default_sub = (
            (f"已托管代理 · 走 {ch.get('label', channel_id)}" if env_fields.get("proxy_inject") else f"仅窗口置顶 · {env_fields.get('process_name', '')}")
            if env_fields["kind"] == "app"
            else (f"默认打开：{start_url}" if start_url else f"{ch.get('label', channel_id)}独立页面")
        )
        subtitle = str(payload.get("subtitle") or default_sub).strip()
        badge = str(
            payload.get("badge")
            or (("代理托管" if env_fields.get("proxy_inject") else "桌面应用") if env_fields["kind"] == "app" else "独立页面")
        ).strip()
        badge_type = str(payload.get("badge_type") or "info")
        if badge_type not in ("info", "ok", "warn"):
            badge_type = "info"
        flag = str(payload.get("flag") or "🌐").strip()
        short_num = re.sub(r"\s+", "", name)[:4] or acc_id[:4]
        taskbar_num = str(payload.get("taskbar_num") or short_num).strip()
        taskbar_sub = str(payload.get("taskbar_sub") or str(ch.get("region") or channel_id)[:4]).strip()

        new_acc = {
            "id": acc_id,
            "name": name,
            "subtitle": subtitle,
            "region": ch.get("region") or ch.get("label") or channel_id,
            "badge": badge,
            "badge_type": badge_type,
            "badge_color": badge_color,
            "flag": flag,
            "channel": channel_id,
            "port": int(ch.get("port") or 0),
            **env_fields,
        }
        if start_url and env_fields["kind"] == "chrome":
            new_acc["start_url"] = start_url
        if env_fields["kind"] == "chrome":
            new_acc["taskbar_color"] = taskbar_color
            new_acc["taskbar_border"] = taskbar_border
            new_acc["taskbar_num"] = taskbar_num
            new_acc["taskbar_sub"] = taskbar_sub

        conflict = _check_cross_proxy_conflict(new_acc, accounts_list)
        if conflict:
            return {"ok": False, "error": conflict}

        accounts_list.append(new_acc)
        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        if refresh_icons and config.IS_WINDOWS:
            try:
                from . import taskbar_helper

                taskbar_helper.ensure_account_icons()
            except Exception:
                pass
        config.append_log(f"已新增页面「{name}」，绑定通道：{ch.get('label', channel_id)}")
        return {"ok": True, "account": copy.deepcopy(new_acc)}


def update_account(
    acc_id: str,
    payload: dict,
    engine=None,
    config_file: Optional[Path] = None,
    profiles_base_dir: Optional[Path] = None,
    refresh_icons: bool = True,
) -> dict:
    """编辑已有页面配置并执行防串线与热重载。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        accounts_list = raw.setdefault("accounts", [])
        idx = next((i for i, a in enumerate(accounts_list) if a.get("id") == acc_id), -1)
        if idx < 0:
            return {"ok": False, "error": "未找到该页面配置"}

        cur = copy.deepcopy(accounts_list[idx])
        name = str(payload.get("name") or cur.get("name") or acc_id).strip()
        if not name:
            return {"ok": False, "error": "页面名称不能为空"}

        channel_id = str(payload.get("channel") or cur.get("channel") or "").strip()
        channels_map = {c.get("id"): c for c in (raw.get("channels") or []) if c.get("id")}
        ch = channels_map.get(channel_id)
        if not ch:
            return {"ok": False, "error": "所选节点通道不存在"}

        merged_payload = copy.deepcopy(payload)
        env_fields, err = _resolve_account_env(
            merged_payload,
            acc_id,
            accounts_list,
            profiles_base_dir=profiles_base_dir,
            existing_acc=cur,
        )
        if err:
            return {"ok": False, "error": err}

        start_url = (
            config.normalize_start_url(payload.get("start_url"))
            if "start_url" in payload
            else str(cur.get("start_url") or "")
        )

        badge_color = str(payload.get("badge_color") or cur.get("badge_color") or "#0369a1").strip()
        matched_preset = next((p for p in COLOR_PRESETS if p["badge_color"] == badge_color), None)

        updated = {
            "id": acc_id,
            "name": name,
            "subtitle": str(payload.get("subtitle") if "subtitle" in payload else cur.get("subtitle", "")).strip(),
            "region": ch.get("region") or ch.get("label") or channel_id,
            "badge": str(payload.get("badge") if "badge" in payload else cur.get("badge", "独立页面")).strip(),
            "badge_type": str(payload.get("badge_type") or cur.get("badge_type") or "info"),
            "badge_color": badge_color,
            "flag": str(payload.get("flag") if "flag" in payload else cur.get("flag", "🌐")).strip(),
            "channel": channel_id,
            "port": int(ch.get("port") or 0),
            **env_fields,
        }
        if updated["badge_type"] not in ("info", "ok", "warn"):
            updated["badge_type"] = "info"
        if start_url and env_fields["kind"] == "chrome":
            updated["start_url"] = start_url
        if env_fields["kind"] == "chrome":
            updated["taskbar_color"] = str(
                payload.get("taskbar_color")
                or (matched_preset["taskbar_color"] if matched_preset else None)
                or cur.get("taskbar_color")
                or "#0284c7"
            )
            updated["taskbar_border"] = str(
                payload.get("taskbar_border")
                or (matched_preset["taskbar_border"] if matched_preset else None)
                or cur.get("taskbar_border")
                or "#7dd3fc"
            )
            updated["taskbar_num"] = str(
                payload.get("taskbar_num")
                if "taskbar_num" in payload
                else (cur.get("taskbar_num") or re.sub(r"\s+", "", name)[:4])
            ).strip()
            updated["taskbar_sub"] = str(
                payload.get("taskbar_sub")
                if "taskbar_sub" in payload
                else (cur.get("taskbar_sub") or str(ch.get("region") or channel_id)[:4])
            ).strip()

        conflict = _check_cross_proxy_conflict(updated, accounts_list, exclude_id=acc_id)
        if conflict:
            return {"ok": False, "error": conflict}

        accounts_list[idx] = updated
        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        if refresh_icons and config.IS_WINDOWS:
            try:
                from . import taskbar_helper

                taskbar_helper.ensure_account_icons()
            except Exception:
                pass
        config.append_log(f"已更新页面「{name}」配置（绑定通道：{ch.get('label', channel_id)}）")
        return {"ok": True, "account": copy.deepcopy(updated)}


def delete_account(
    acc_id: str,
    engine=None,
    config_file: Optional[Path] = None,
) -> dict:
    """从面板移除指定页面配置，绝不删除硬盘上的浏览器资料目录。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        accounts_list = raw.setdefault("accounts", [])
        target = next((a for a in accounts_list if a.get("id") == acc_id), None)
        if not target:
            return {"ok": False, "error": "未找到该页面配置"}

        raw["accounts"] = [a for a in accounts_list if a.get("id") != acc_id]
        save_raw_config(raw, config_file)
        if config_file is None:
            config.clear_managed_app_record(acc_id)
        if engine is not None:
            engine.reload_from_config()
        config.append_log(f"已从面板移除页面「{target.get('name', acc_id)}」（浏览器资料已安全保留）")
        return {
            "ok": True,
            "message": f"已移除页面「{target.get('name', acc_id)}」（本地浏览器资料已安全保留在硬盘上）",
        }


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
    platform_name: str = config.PLATFORM_NAME,
    shortcut_resolver: Optional[Callable[[Path], dict]] = None,
) -> dict:
    """解析桌面软件可执行文件、Windows 快捷方式(.lnk)或 macOS 应用包(.app)。"""
    cleaned = config._normalize_exec_path_str(raw_path)
    if not cleaned:
        return {"ok": False, "error": "请输入软件路径或快捷方式路径"}

    p = Path(cleaned)
    low = cleaned.lower()

    if platform_name == "windows" and low.endswith(".lnk"):
        if not p.exists():
            return {"ok": False, "error": f"未找到快捷方式文件：{cleaned}"}
        resolver = shortcut_resolver or _default_win_shortcut_resolver
        try:
            info = resolver(p) or {}
        except Exception as exc:
            return {"ok": False, "error": f"解析快捷方式失败：{exc}"}
        target = config._normalize_exec_path_str(str(info.get("target") or info.get("TargetPath") or ""))
        if not target:
            return {"ok": False, "error": "该快捷方式未指向有效的本地程序路径"}
        args = config.normalize_app_args(info.get("args") or info.get("Arguments") or "", is_windows=True)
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

    if platform_name == "macos" and low.endswith(".app"):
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


def scan_desktop_apps(limit: int = 80, platform_name: str = config.PLATFORM_NAME) -> dict:
    """扫描本机正在运行的桌面软件与桌面/开始菜单/应用程序目录中的可用软件。"""
    apps: list[dict] = []
    seen_paths: set[str] = set()

    if platform_name == "windows":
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
                    "app_args": config.normalize_app_args(it.get("app_args"), is_windows=True),
                    "source": str(it.get("source") or "shortcut"),
                    "source_label": str(it.get("source_label") or "快捷方式"),
                })
        except Exception as exc:
            return {"ok": False, "error": f"扫描本机软件失败：{exc}", "apps": []}

    elif platform_name == "macos":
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


def get_config_options(clash_dir: Optional[Path] = None) -> dict:
    """汇总前端与悬浮窗下拉选择所需的安全配置选项。"""
    raw = _load_editable_raw_config()
    sub_rules = (raw.get("subscription_sync") or {}).get("channel_rules") or {}
    channels = [_sanitized_channel_dict(c, sub_rules) for c in (raw.get("channels") or []) if c.get("id")]
    ch_label_map = {c["id"]: c["label"] for c in channels}

    reusable_envs: list[dict] = []
    for acc in raw.get("accounts") or []:
        if acc.get("kind", "chrome") != "chrome":
            continue
        cid = acc.get("channel", "")
        reusable_envs.append({
            "id": acc.get("id"),
            "name": acc.get("name", acc.get("id")),
            "channel": cid,
            "channel_label": ch_label_map.get(cid, cid),
            "port": int(acc.get("port") or 0),
            "env_mode": acc.get("env_mode") or ("isolated" if acc.get("user_data_dir") else "chrome_profile"),
        })

    subs_res = list_all_subscriptions(clash_dir=clash_dir)
    return {
        "ok": True,
        "channels": channels,
        "reusable_environments": reusable_envs,
        "color_presets": COLOR_PRESETS,
        "chrome_profiles": scan_default_chrome_profiles(),
        "subscriptions": subs_res.get("subscriptions") or [],
        "subscription_error": subs_res.get("clash_error"),
    }
