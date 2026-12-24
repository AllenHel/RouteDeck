# -*- coding: utf-8 -*-
"""本机 Clash 订阅与远程订阅管理、缓存、筛选与预览服务（L3 核心业务层）。"""

from pathlib import Path
from typing import Callable, Optional
import urllib.parse
import urllib.request
import yaml

from .. import clash_client, config
from ..core import ai_probe
from ..core.network import _validate_port
from ..core.process_control import probe_proxy_def_isolated, test_proxy_defs_delay_isolated
from .config_store import (
    _MGR_LOCK,
    _load_editable_raw_config,
    _now_str,
    _slugify_id,
    save_raw_config,
)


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


_NON_SUBSCRIPTION_TYPES = frozenset({"merge", "script", "rules", "proxies", "groups"})


def list_clash_subscriptions(clash_dir: Optional[Path] = None) -> dict:
    """列出本机 Clash Verge 订阅配置清单（过滤内部 merge/script/rules/proxies/groups/.js 辅助文件）。"""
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
        item_type = str(it.get("type") or "").strip().lower()
        if item_type in _NON_SUBSCRIPTION_TYPES:
            continue
        fname = str(it.get("file") or "").strip()
        if not fname or Path(fname).suffix.lower() == ".js":
            continue
        pfile = cdir / "profiles" / Path(fname).name
        if not pfile.is_file():
            continue
        proxy_count = 0
        try:
            pdata = yaml.safe_load(pfile.read_text(encoding="utf-8")) or {}
            if isinstance(pdata, dict):
                proxy_count = len(pdata.get("proxies") or [])
        except Exception:
            proxy_count = 0
        item_name = str(it.get("name") or "").strip()
        if proxy_count == 0 and not item_name:
            continue
        subs.append({
            "uid": str(it.get("uid") or ""),
            "name": item_name or fname,
            "file": Path(fname).name,
            "proxy_count": proxy_count,
            "is_current": it.get("uid") == cur_uid,
        })
    return {"ok": True, "subscriptions": subs}


def _subscriptions_cache_dir(runtime_dir: Optional[Path] = None) -> Path:
    return (runtime_dir or config.RUNTIME_DIR) / "subscriptions"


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


def probe_subscription_proxy(
    sub_ref: str,
    node_name: str,
    include_ai: bool = True,
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    probe_fn: Optional[Callable[..., dict]] = None,
) -> dict:
    """在独立临时端口体检订阅库中的指定候选节点（先测纯净度与 AI 解锁再决定是否加入通道）。"""
    target_node = str(node_name or "").strip()
    if not target_node:
        return {"ok": False, "error": "缺少节点名称"}
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        sub_ref, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return {"ok": False, "error": err}
    proxy_def = next((p for p in proxies if str(p.get("name") or "").strip() == target_node), None)
    if not proxy_def:
        return {"ok": False, "error": f"在订阅中未找到节点：{target_node}"}

    runner = probe_fn or probe_proxy_def_isolated
    try:
        raw = runner(proxy_def, delay_url=config.DELAY_TEST_URL, include_ai=include_ai) or {}
    except TypeError:
        raw = runner(proxy_def) or {}
    if not raw.get("ok"):
        return {"ok": False, "error": raw.get("error") or "候选节点隔离体检失败"}

    ip_info = raw.get("ip_info") or {}
    delay_ms = int(raw.get("delay_ms", -1))
    ai_res = raw.get("ai_probe")
    if include_ai and not ai_res:
        ai_res = ai_probe.make_unreachable_ai_probe(ip_info=ip_info)

    return {
        "ok": True,
        "sub_ref": resolved_ref,
        "node": target_node,
        "delay_ms": delay_ms,
        "ip_info": ip_info,
        "ip": str(ip_info.get("ip") or ""),
        "location": ", ".join(
            x for x in (ip_info.get("city"), ip_info.get("region"), ip_info.get("country")) if x
        ),
        "org": str(ip_info.get("org") or ip_info.get("isp") or ""),
        "isolated": True,
        "ai_probe": ai_res,
        "probed_at": _now_str().split(" ")[-1],
    }


def test_subscription_proxies_delay(
    sub_ref: str,
    node_names: Optional[list[str]] = None,
    limit: int = 80,
    clash_dir: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    delay_fn: Optional[Callable[..., dict]] = None,
) -> dict:
    """使用单次独立临时内核批量并发测试订阅候选节点的延迟与连通性。"""
    proxies, resolved_ref, err = _load_proxies_by_sub_ref(
        sub_ref, clash_dir=clash_dir, runtime_dir=runtime_dir
    )
    if err:
        return {"ok": False, "error": err}

    max_n = max(1, int(limit))
    if node_names:
        by_name = {str(p.get("name") or "").strip(): p for p in proxies if p.get("name")}
        picked: list[dict] = []
        seen: set[str] = set()
        for nm in node_names:
            s = str(nm or "").strip()
            if s and s not in seen and s in by_name:
                seen.add(s)
                picked.append(by_name[s])
                if len(picked) >= max_n:
                    break
    else:
        picked = [p for p in proxies if p.get("name")][:max_n]

    if not picked:
        return {"ok": False, "error": "没有可测速的候选节点"}

    runner = delay_fn or test_proxy_defs_delay_isolated
    try:
        raw = runner(picked, delay_url=config.DELAY_TEST_URL) or {}
    except TypeError:
        raw = runner(picked) or {}
    if not raw.get("ok"):
        return {"ok": False, "error": raw.get("error") or "批量测速失败"}

    return {
        "ok": True,
        "sub_ref": resolved_ref,
        "delays": dict(raw.get("delays") or {}),
        "tested": len(picked),
    }
