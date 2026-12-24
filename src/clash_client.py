# -*- coding: utf-8 -*-
"""Mihomo REST API 客户端、出口 IP 探测与本地 Clash 订阅安全同步。"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import yaml

DEFAULT_MIHOMO_STABILITY_OPTIONS: dict[str, object] = {
    "keep-alive-idle": 15,
    "keep-alive-interval": 15,
    "disable-keep-alive": False,
    "unified-delay": True,
}

ANTHROPIC_BLOCK_DOMAINS: tuple[str, ...] = (
    "anthropic.com",
    "claude.ai",
    "claude.com",
    "claudeusercontent.com",
    "clau.de",
)

ANTHROPIC_BLOCK_RULES: tuple[str, ...] = tuple(
    f"DOMAIN-SUFFIX,{domain},REJECT" for domain in ANTHROPIC_BLOCK_DOMAINS
)


def ensure_anthropic_block_rules(cfg: dict) -> tuple[dict, bool]:
    """确保 Mihomo 路由规则顶部前置 Anthropic/Claude 域名 REJECT 规则（幂等、防重复、防置于 MATCH 之后）。"""
    target = cfg if isinstance(cfg, dict) else {}
    raw_rules = target.get("rules")
    if raw_rules is None:
        groups = target.get("proxy-groups")
        if isinstance(groups, list) and groups and isinstance(groups[0], dict) and groups[0].get("name"):
            target["rules"] = [*ANTHROPIC_BLOCK_RULES, f"MATCH,{groups[0]['name']}"]
            return target, True
        return target, False
    if not isinstance(raw_rules, list):
        return target, False

    normalized = [str(r).strip() for r in raw_rules if str(r).strip()]
    block_lower = {r.lower() for r in ANTHROPIC_BLOCK_RULES}
    existing_lower = {r.lower() for r in normalized}
    missing = [r for r in ANTHROPIC_BLOCK_RULES if r.lower() not in existing_lower]

    first_match_idx = next(
        (i for i, r in enumerate(normalized) if r.upper().startswith("MATCH,")),
        len(normalized),
    )
    misplaced = any(
        i > first_match_idx and r.lower() in block_lower
        for i, r in enumerate(normalized)
    )
    if not missing and not misplaced:
        return target, False

    kept = [r for r in normalized if r.lower() not in block_lower]
    target["rules"] = [*ANTHROPIC_BLOCK_RULES, *kept]
    return target, True


def ensure_mihomo_stability_options(cfg: dict) -> tuple[dict, bool]:
    """补齐 Mihomo 长连接保活与测速优化参数；保留已显式设置的非零保活值。"""
    target = cfg if isinstance(cfg, dict) else {}
    changed = False
    for key, default_val in DEFAULT_MIHOMO_STABILITY_OPTIONS.items():
        cur = target.get(key)
        if key in ("keep-alive-idle", "keep-alive-interval"):
            if cur is None or isinstance(cur, bool) or not isinstance(cur, int) or cur <= 0:
                if cur != default_val:
                    target[key] = default_val
                    changed = True
        elif key == "disable-keep-alive":
            if cur is None or cur is True:
                if cur != default_val:
                    target[key] = default_val
                    changed = True
        elif key == "unified-delay":
            if key not in target or cur is None:
                target[key] = default_val
                changed = True
    return target, changed


def ensure_mihomo_config_file_stability(cfg_path: Path) -> bool:
    """若 Mihomo 配置文件存在且缺少保活/测速稳定参数，则原子补写并保留顶层顺序。"""
    path = Path(cfg_path)
    if not path.exists():
        return False
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    _, stab_changed = ensure_mihomo_stability_options(raw)
    _, block_changed = ensure_anthropic_block_rules(raw)
    if not stab_changed and not block_changed:
        return False
    ordered: dict = {}
    inserted = False
    for k, v in raw.items():
        if not inserted and k == "proxies":
            for sk in DEFAULT_MIHOMO_STABILITY_OPTIONS:
                ordered[sk] = raw[sk]
            inserted = True
        if k in DEFAULT_MIHOMO_STABILITY_OPTIONS:
            continue
        ordered[k] = v
    if not inserted:
        for sk in DEFAULT_MIHOMO_STABILITY_OPTIONS:
            ordered[sk] = raw[sk]
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(
        yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return True

from .config import (
    CHANNELS,
    CLASH_VERGE_DIR,
    DELAY_TEST_URL,
    SUBSCRIPTION_SYNC,
    append_log,
)

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_GEO_CACHE_LOCK = threading.Lock()
_GEO_CACHE_TTL_SEC = 1800.0
_SOURCE_COOLDOWN_SEC = 600.0
_EXIT_GEO_CACHE: dict[str, tuple[float, dict]] = {}
_PORT_LAST_IP: dict[int, str] = {}
_SOURCE_COOLDOWN_UNTIL: dict[str, float] = {}
_REGISTRY_ORG_HINTS = ("japan network information center", "apnic", "arin", "ripe ncc", "lacnic", "afrinic")


def clear_exit_ip_geo_cache() -> None:
    """清空出口 IP 归属地缓存、端口最近 IP 记录与源限流冷却表。"""
    with _GEO_CACHE_LOCK:
        _EXIT_GEO_CACHE.clear()
        _PORT_LAST_IP.clear()
        _SOURCE_COOLDOWN_UNTIL.clear()


def _extract_asn(value: object) -> str:
    """从整数或运营商文本中提取标准化 ASN（如 AS2518）。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"AS{value}" if value > 0 else ""
    s = str(value).strip()
    if not s:
        return ""
    if s.isdigit():
        return f"AS{s}" if int(s) > 0 else ""
    m = re.search(r"\bAS(\d+)\b", s, flags=re.IGNORECASE)
    return f"AS{m.group(1)}" if m else ""


def _strip_asn_prefix(text: str) -> str:
    return re.sub(r"^\s*AS\d+\s+", "", str(text or "").strip(), flags=re.IGNORECASE).strip()


def _is_registry_name(text: str) -> bool:
    low = str(text or "").strip().lower()
    return bool(low) and any(h in low for h in _REGISTRY_ORG_HINTS)


def _ctrl_base(ctrl_port: int) -> str:
    return f"http://127.0.0.1:{ctrl_port}"


def api_get(ctrl_port: int, path: str, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(_ctrl_base(ctrl_port) + path, method="GET")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_put(ctrl_port: int, path: str, payload: dict, timeout: float = 8.0) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _ctrl_base(ctrl_port) + path,
        data=body,
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8").strip()
        return json.loads(raw) if raw else {}


def api_delete(ctrl_port: int, path: str, timeout: float = 5.0) -> bool:
    req = urllib.request.Request(_ctrl_base(ctrl_port) + path, method="DELETE")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        resp.read()
    return True


def close_all_connections(ctrl_port: int, timeout: float = 5.0) -> bool:
    """关闭指定独立 Mihomo 实例上遗留的旧连接，确保切换节点后长连接立即切到新出口。"""
    try:
        return api_delete(ctrl_port, "/connections", timeout=timeout)
    except Exception:
        return False


def get_group_info(ctrl_port: int, group: str) -> dict:
    d = api_get(ctrl_port, "/proxies/" + urllib.parse.quote(group))
    return {"current": d.get("now"), "all": d.get("all", [])}


def test_node_delay(
    ctrl_port: int,
    node_name: str,
    timeout_ms: int = 5000,
    delay_url: str | None = None,
) -> int:
    q = urllib.parse.quote(str(delay_url or DELAY_TEST_URL), safe="")
    path = (
        "/proxies/"
        + urllib.parse.quote(node_name)
        + f"/delay?url={q}&timeout={timeout_ms}"
    )
    try:
        d = api_get(ctrl_port, path, timeout=timeout_ms / 1000.0 + 3.0)
        return int(d.get("delay", -1))
    except Exception:
        return -1


def test_all_delays(
    ctrl_port: int,
    group: str,
    timeout_ms: int = 5000,
    delay_url: str | None = None,
) -> dict:
    names = get_group_info(ctrl_port, group)["all"]
    if not names:
        return {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        delays = list(ex.map(lambda n: test_node_delay(ctrl_port, n, timeout_ms, delay_url=delay_url), names))
    return dict(zip(names, delays))


def switch_node(
    ctrl_port: int,
    group: str,
    node_name: str,
    close_connections: bool = True,
) -> dict:
    api_put(ctrl_port, "/proxies/" + urllib.parse.quote(group), {"name": node_name})
    if close_connections:
        close_all_connections(ctrl_port)
    return get_group_info(ctrl_port, group)


def reload_config(ctrl_port: int, config_path: Path) -> bool:
    api_put(ctrl_port, "/configs?force=true", {"path": str(config_path)})
    return True


_BUILTIN_POLICY_NAMES = frozenset({"DIRECT", "REJECT", "PASS", "COMPATIBLE"})


def list_nodes_from_config(config_path: Path | str | None, group: str = "") -> list[str]:
    """从通道本地 YAML 配置文件兜底读取可用节点列表（熔断/离线/接口异常时保持可见）。"""
    if not config_path:
        return []
    path = Path(config_path)
    if not path.exists():
        return []
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    if not isinstance(cfg, dict):
        return []

    seen: set[str] = set()
    result: list[str] = []

    def _add(name: object) -> None:
        s = str(name or "").strip()
        if not s or s.upper() in _BUILTIN_POLICY_NAMES or s in seen:
            return
        seen.add(s)
        result.append(s)

    groups = cfg.get("proxy-groups") or []
    target_group = None
    if isinstance(groups, list) and groups:
        if group:
            for g in groups:
                if isinstance(g, dict) and str(g.get("name") or "").strip() == group:
                    target_group = g
                    break
        if target_group is None:
            for g in groups:
                if isinstance(g, dict):
                    target_group = g
                    break
    if isinstance(target_group, dict):
        for n in target_group.get("proxies") or []:
            _add(n)

    if not result:
        for p in cfg.get("proxies") or []:
            if isinstance(p, dict) and p.get("name"):
                _add(p.get("name"))
    return result


def find_proxy_in_config(config_path: Path | str | None, node_name: str) -> dict | None:
    """从通道本地 YAML 配置文件中按精确名称提取单个节点定义拷贝。"""
    target = str(node_name or "").strip()
    if not config_path or not target:
        return None
    path = Path(config_path)
    if not path.exists():
        return None
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    for p in cfg.get("proxies") or []:
        if isinstance(p, dict) and str(p.get("name") or "").strip() == target:
            return dict(p)
    return None


def _parse_exit_ip_payload(source: str, data: dict) -> dict | None:
    """统一解析多源出口 IP / 归属地 JSON 载荷（优先提取真实宽带运营商 isp）。"""
    if not isinstance(data, dict):
        return None
    if source == "ipinfo":
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return None
        org = str(data.get("org") or "").strip()
        asn = _extract_asn(org)
        isp = _strip_asn_prefix(org)
        return {
            "ip": ip,
            "city": str(data.get("city") or ""),
            "region": str(data.get("region") or ""),
            "country": str(data.get("country") or ""),
            "org": org,
            "isp": isp,
            "asn": asn,
            "domain": "",
        }
    if source == "ipwhois":
        if data.get("success") is False:
            return None
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return None
        conn = data.get("connection") if isinstance(data.get("connection"), dict) else {}
        asn = _extract_asn(conn.get("asn"))
        isp_raw = str(conn.get("isp") or "").strip()
        org_raw = str(conn.get("org") or data.get("org") or "").strip()
        domain = str(conn.get("domain") or "").strip()
        # 优先使用宽带运营商 isp，避免注册局 org（如 Japan Network Information Center）覆盖真家宽名称
        primary_name = isp_raw or org_raw
        org = f"{asn} {primary_name}".strip() if asn and primary_name else (asn or primary_name)
        return {
            "ip": ip,
            "city": str(data.get("city") or ""),
            "region": str(data.get("region") or ""),
            "country": str(data.get("country_code") or ""),
            "org": org,
            "isp": isp_raw or org_raw,
            "asn": asn,
            "domain": domain,
        }
    if source == "ipapi":
        if str(data.get("status") or "").lower() != "success":
            return None
        ip = str(data.get("query") or "").strip()
        if not ip:
            return None
        as_str = str(data.get("as") or "").strip()
        isp_raw = str(data.get("isp") or "").strip()
        org_raw = str(data.get("org") or "").strip()
        asn = _extract_asn(as_str)
        preferred_isp = isp_raw or org_raw
        if not as_str:
            org = f"{asn} {preferred_isp}".strip() if asn and preferred_isp else preferred_isp
        elif _is_registry_name(as_str) and preferred_isp and not _is_registry_name(preferred_isp):
            org = f"{asn} {preferred_isp}".strip() if asn else preferred_isp
        else:
            org = as_str
        result = {
            "ip": ip,
            "city": str(data.get("city") or ""),
            "region": str(data.get("regionName") or ""),
            "country": str(data.get("countryCode") or ""),
            "org": org,
            "isp": preferred_isp,
            "asn": asn,
            "domain": "",
        }
        for flag in ("hosting", "proxy", "mobile"):
            if flag in data:
                result[flag] = bool(data.get(flag))
        return result
    if source == "ipify":
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return None
        return {
            "ip": ip,
            "city": "",
            "region": "",
            "country": "",
            "org": "",
            "isp": "",
            "asn": "",
            "domain": "",
        }
    return None


def _get_cached_geo(ip: str, now_mono: float) -> dict | None:
    if not ip:
        return None
    with _GEO_CACHE_LOCK:
        entry = _EXIT_GEO_CACHE.get(ip)
        if not entry:
            return None
        ts, payload = entry
        if (now_mono - ts) > _GEO_CACHE_TTL_SEC:
            _EXIT_GEO_CACHE.pop(ip, None)
            return None
        return dict(payload)


def _store_cached_geo(proxy_port: int, payload: dict, now_mono: float) -> None:
    ip = str(payload.get("ip") or "").strip()
    if not ip:
        return
    has_geo = bool(payload.get("country") and (payload.get("org") or payload.get("isp")))
    with _GEO_CACHE_LOCK:
        _PORT_LAST_IP[proxy_port] = ip
        if has_geo:
            _EXIT_GEO_CACHE[ip] = (now_mono, dict(payload))


def _query_exit_ip_source(opener: urllib.request.OpenerDirector, source: str, url: str, timeout: float) -> dict | None:
    try:
        with opener.open(url, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        parsed = _parse_exit_ip_payload(source, raw)
        if parsed and parsed.get("ip"):
            return parsed
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            with _GEO_CACHE_LOCK:
                _SOURCE_COOLDOWN_UNTIL[source] = time.monotonic() + _SOURCE_COOLDOWN_SEC
    except Exception:
        pass
    return None


def _empty_exit_ip_info() -> dict:
    return {"ip": None, "city": "", "region": "", "country": "", "org": "", "isp": "", "asn": "", "domain": ""}


def get_exit_ip_info(proxy_port: int, timeout: float = 8.0) -> dict:
    """通过指定本地代理端口探测真实出口 IP 与归属地（按 IP 缓存 + 429 冷却 + 多源冗余）。"""
    proxy_url = f"http://127.0.0.1:{proxy_port}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    geo_sources = (
        ("ipinfo", "https://ipinfo.io/json"),
        ("ipwhois", "https://ipwho.is/"),
        ("ipapi", "http://ip-api.com/json/?fields=status,query,city,regionName,countryCode,org,isp,as,mobile,proxy,hosting"),
    )
    ipify_source = ("ipify", "https://api.ipify.org?format=json")
    now_mono = time.monotonic()

    def _query_geo_sources() -> dict | None:
        fresh: list[tuple[str, str]] = []
        cooled: list[tuple[str, str]] = []
        with _GEO_CACHE_LOCK:
            cur = time.monotonic()
            for src, u in geo_sources:
                if _SOURCE_COOLDOWN_UNTIL.get(src, 0.0) > cur:
                    cooled.append((src, u))
                else:
                    fresh.append((src, u))
        for src, u in fresh + cooled:
            parsed = _query_exit_ip_source(opener, src, u, timeout)
            if parsed and parsed.get("ip"):
                if parsed.get("country") and (parsed.get("org") or parsed.get("isp")):
                    _store_cached_geo(proxy_port, parsed, time.monotonic())
                    return parsed
                return parsed
        return None

    with _GEO_CACHE_LOCK:
        last_ip = _PORT_LAST_IP.get(proxy_port)
    if last_ip and _get_cached_geo(last_ip, now_mono) is not None:
        quick = _query_exit_ip_source(opener, ipify_source[0], ipify_source[1], timeout)
        if quick and quick.get("ip"):
            cur_ip = quick["ip"]
            cached = _get_cached_geo(cur_ip, time.monotonic())
            if cached is not None:
                with _GEO_CACHE_LOCK:
                    _PORT_LAST_IP[proxy_port] = cur_ip
                return cached
            full = _query_geo_sources()
            if full and full.get("ip"):
                return full
            _store_cached_geo(proxy_port, quick, time.monotonic())
            return quick

    full = _query_geo_sources()
    if full and full.get("ip"):
        return full

    quick = _query_exit_ip_source(opener, ipify_source[0], ipify_source[1], timeout)
    if quick and quick.get("ip"):
        cached = _get_cached_geo(quick["ip"], time.monotonic())
        if cached is not None:
            with _GEO_CACHE_LOCK:
                _PORT_LAST_IP[proxy_port] = quick["ip"]
            return cached
        _store_cached_geo(proxy_port, quick, time.monotonic())
        return quick

    return _empty_exit_ip_info()


def _matches_rule(name: str, rule: dict) -> bool:
    low = name.lower()
    inc_all = [str(x).lower() for x in (rule.get("include_all") or [])]
    inc_any = [str(x).lower() for x in (rule.get("include_any") or [])]
    exc_any = [str(x).lower() for x in (rule.get("exclude_any") or [])]

    if inc_all and not all(k in low for k in inc_all):
        return False
    if inc_any and not any(k in low for k in inc_any):
        return False
    if exc_any and any(k in low for k in exc_any):
        return False
    return True


def filter_subscription_proxies(
    proxies: list[dict],
    channel_rules: dict[str, dict],
) -> dict[str, list[dict]]:
    """按各通道配置的关键词白/黑名单从订阅全量节点中安全筛选出对应节点。"""
    grouped: dict[str, list[dict]] = {cid: [] for cid in channel_rules}
    for p in proxies or []:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "")
        if not name:
            continue
        for cid, rule in channel_rules.items():
            if _matches_rule(name, rule or {}):
                grouped[cid].append(p)
    return grouped


def _merge_proxies(existing: list[dict], incoming: list[dict]) -> tuple[list[dict], list[str]]:
    """以节点名为键合并节点：新参数覆盖旧参数，保留原有有效节点不丢失。"""
    by_name: dict[str, dict] = {}
    order: list[str] = []
    for p in existing or []:
        if isinstance(p, dict) and p.get("name"):
            n = p["name"]
            by_name[n] = p
            order.append(n)
    added: list[str] = []
    for p in incoming or []:
        n = p.get("name")
        if not n:
            continue
        if n not in by_name:
            order.append(n)
            added.append(n)
        by_name[n] = p
    return [by_name[n] for n in order], added


def sync_from_clash_verge(
    clash_dir: Path = CLASH_VERGE_DIR,
    channels: dict = CHANNELS,
    sync_cfg: dict = SUBSCRIPTION_SYNC,
) -> dict:
    """从本机 Clash Verge 订阅缓存安全提取各受控区域节点并热重载。

    注意：严禁返回、打印或记录任何服务器地址、密码、UUID 或订阅链接。
    """
    profiles_yaml = clash_dir / "profiles.yaml"
    if not profiles_yaml.exists():
        return {"ok": False, "error": "未找到本机 Clash Verge 订阅索引"}

    meta = yaml.safe_load(profiles_yaml.read_text(encoding="utf-8")) or {}
    items = meta.get("items") or []
    keyword = str((sync_cfg or {}).get("profile_keyword") or "").strip()

    target_file = None
    if keyword:
        for it in items:
            if keyword in str(it.get("name") or ""):
                target_file = it.get("file")
                break
    if not target_file:
        cur_uid = meta.get("current")
        for it in items:
            if it.get("uid") == cur_uid and it.get("file"):
                target_file = it.get("file")
                break
    if not target_file:
        return {"ok": False, "error": "未在 Clash Verge 中定位到目标订阅文件"}

    sub_path = clash_dir / "profiles" / target_file
    if not sub_path.exists():
        return {"ok": False, "error": "订阅本地缓存文件不存在，请先在 Clash 客户端更新一次订阅"}

    sub_data = yaml.safe_load(sub_path.read_text(encoding="utf-8")) or {}
    channel_rules = (sync_cfg or {}).get("channel_rules") or {}
    if not channel_rules:
        return {"ok": False, "error": "尚未在本地配置中定义 subscription_sync.channel_rules"}

    grouped = filter_subscription_proxies(sub_data.get("proxies") or [], channel_rules)
    if not any(grouped.values()):
        return {"ok": False, "error": "未从订阅中识别出符合规则的目标节点"}

    results: dict[str, dict] = {}
    for ch_id, incoming in grouped.items():
        if not incoming or ch_id not in channels or not channels[ch_id].get("managed"):
            continue
        ch = channels[ch_id]
        cfg_path: Path = ch["config_path"]
        ctrl_port: int = ch["ctrl_port"]
        group: str = ch["group"]

        prev_node = None
        try:
            prev_node = get_group_info(ctrl_port, group).get("current")
        except Exception:
            pass

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        rule = channel_rules.get(ch_id) or {}
        existing_clean = [
            p
            for p in (cfg.get("proxies") or [])
            if isinstance(p, dict) and p.get("name") and _matches_rule(str(p.get("name")), rule)
        ]
        merged, added = _merge_proxies(existing_clean, incoming)
        cfg["proxies"] = merged
        groups = cfg.get("proxy-groups") or []
        if groups:
            groups[0]["proxies"] = [p["name"] for p in merged]
            cfg["proxy-groups"] = groups

        ensure_mihomo_stability_options(cfg)
        ensure_anthropic_block_rules(cfg)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.exists():
            shutil.copy2(cfg_path, cfg_path.with_suffix(".yaml.bak"))
        cfg_path.write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        try:
            reload_config(ctrl_port, cfg_path)
            if prev_node and prev_node in [p["name"] for p in merged]:
                switch_node(ctrl_port, group, prev_node)
        except Exception as exc:
            append_log(f"{ch['label']}配置热重载异常：{exc}")

        results[ch_id] = {"total": len(merged), "added": added}

    summary_txt = "，".join(
        f"{channels[cid]['label']} {info['total']} 条（新增 {len(info['added'])}）"
        for cid, info in results.items()
    )
    append_log(f"已同步订阅节点：{summary_txt}")
    return {"ok": True, "channels": results, "summary": summary_txt}
