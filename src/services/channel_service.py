# -*- coding: utf-8 -*-
"""代理通道生命周期、Mihomo YAML 生成校验与热重载服务（L3 核心业务层）。"""

import copy
import os
from pathlib import Path
import re
import shutil
import time
from typing import Callable, Optional
import yaml

from .. import clash_client, config
from ..core.network import (
    RESERVED_PORTS,
    _validate_port,
    allocate_free_port,
    is_port_listening,
    parse_proxy_uri,
)
from ..core.process_control import default_respawn_mihomo, stop_channel_mihomo
from .config_store import (
    _MGR_LOCK,
    _load_editable_raw_config,
    _normalize_keywords,
    _slugify_id,
    _used_ports_from_raw,
    save_raw_config,
)
from .subscription_service import _match_subscription_proxies, _pick_proxies_by_names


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
        **clash_client.DEFAULT_MIHOMO_STABILITY_OPTIONS,
        "external-controller": f"127.0.0.1:{int(ctrl_port)}",
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": group,
                "type": "select",
                "proxies": proxy_names,
            }
        ],
        "rules": [*clash_client.ANTHROPIC_BLOCK_RULES, f"MATCH,{group}"],
    }
    cfg_path.write_text(
        yaml.safe_dump(cfg_obj, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return cfg_path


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
    if isinstance(ch.get("node_tags"), dict):
        out["node_tags"] = copy.deepcopy(ch["node_tags"])
    return out


_VALID_NODE_TAG_LEVELS = ("ok", "info", "warn", "bad")


def set_channel_node_tag(
    ch_id: str,
    node_name: str,
    text: str = "",
    level: str = "info",
    source: str = "manual",
    skip_if_manual: bool = False,
    engine=None,
    config_file: Optional[Path] = None,
) -> dict:
    """为指定托管通道下的节点新增、更新或清除展示标注（text 留空即清除；支持保护手工标签）。"""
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
        existing = tags.get(clean_node)
        if skip_if_manual and clean_text and isinstance(existing, dict):
            ex_text = str(existing.get("text") or "").strip()
            ex_source = str(existing.get("source") or "manual").strip().lower()
            if ex_text and ex_source != "auto":
                return {
                    "ok": True,
                    "skipped": True,
                    "channel_id": ch_id,
                    "node_name": clean_node,
                    "tag": copy.deepcopy(existing),
                    "node_tags": copy.deepcopy(tags),
                }
        elif skip_if_manual and clean_text and isinstance(existing, str) and existing.strip():
            return {
                "ok": True,
                "skipped": True,
                "channel_id": ch_id,
                "node_name": clean_node,
                "tag": existing,
                "node_tags": copy.deepcopy(tags),
            }

        if not clean_text:
            tags.pop(clean_node, None)
            if tags:
                target["node_tags"] = tags
            else:
                target.pop("node_tags", None)
        else:
            entry = {"text": clean_text, "level": clean_level}
            if str(source or "manual").strip().lower() == "auto":
                entry["source"] = "auto"
            tags[clean_node] = entry
            target["node_tags"] = tags

        save_raw_config(raw, config_file)
        if engine is not None:
            engine.reload_from_config()
        return {
            "ok": True,
            "skipped": False,
            "channel_id": ch_id,
            "node_name": clean_node,
            "tag": copy.deepcopy((target.get("node_tags") or {}).get(clean_node)),
            "node_tags": copy.deepcopy(target.get("node_tags") or {}),
        }


def set_channel_node_tags_batch(
    ch_id: str,
    items: list[dict],
    source: str = "auto",
    skip_if_manual: bool = True,
    engine=None,
    config_file: Optional[Path] = None,
) -> dict:
    """批量写入托管通道节点标签，单次读盘/写盘以减少批量体检期间的重复 IO。"""
    with _MGR_LOCK:
        raw = _load_editable_raw_config(config_file)
        channels_list = raw.setdefault("channels", [])
        target = next((c for c in channels_list if c.get("id") == ch_id), None)
        if not target:
            return {"ok": False, "error": "未找到该节点通道"}
        if not target.get("managed"):
            return {"ok": False, "error": "仅托管代理通道支持节点标注"}

        tags = target.get("node_tags")
        tags = dict(tags) if isinstance(tags, dict) else {}
        src_norm = str(source or "auto").strip().lower()
        tagged_count = 0
        skipped_manual_count = 0
        changed = False

        for item in (items or []):
            if not isinstance(item, dict):
                continue
            clean_node = str(item.get("name") or "").strip()
            clean_text = str(item.get("text") or "").strip()[:32]
            if not clean_node or not clean_text:
                continue
            clean_level = str(item.get("level") or "info").strip().lower()
            if clean_level not in _VALID_NODE_TAG_LEVELS:
                clean_level = "info"

            existing = tags.get(clean_node)
            if skip_if_manual:
                if isinstance(existing, dict):
                    ex_text = str(existing.get("text") or "").strip()
                    ex_source = str(existing.get("source") or "manual").strip().lower()
                    if ex_text and ex_source != "auto":
                        skipped_manual_count += 1
                        continue
                elif isinstance(existing, str) and existing.strip():
                    skipped_manual_count += 1
                    continue

            entry = {"text": clean_text, "level": clean_level}
            if src_norm == "auto":
                entry["source"] = "auto"
            if tags.get(clean_node) != entry:
                tags[clean_node] = entry
                changed = True
            tagged_count += 1

        if changed:
            if tags:
                target["node_tags"] = tags
            else:
                target.pop("node_tags", None)
            save_raw_config(raw, config_file)
            if engine is not None:
                engine.reload_from_config()

        return {
            "ok": True,
            "tagged_count": tagged_count,
            "skipped_manual_count": skipped_manual_count,
            "changed": changed,
        }


def get_sanitized_channel_config(ch_id: str) -> Optional[dict]:
    """获取指定通道的脱敏配置（绝不返回代理密码明文）。"""
    raw = _load_editable_raw_config()
    sub_rules = (raw.get("subscription_sync") or {}).get("channel_rules") or {}
    for ch in raw.get("channels") or []:
        if ch.get("id") == ch_id:
            return _sanitized_channel_dict(ch, sub_rules)
    return None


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


def _parse_ctrl_port(val, fallback: int) -> int:
    s = str(val or "").strip()
    if ":" in s:
        try:
            return int(s.rsplit(":", 1)[1])
        except ValueError:
            pass
    return int(fallback)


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
            src_type = str(
                payload.get("source_type")
                or target.get("source_type")
                or ("manual_proxy" if target.get("manual_proxy") else "subscription")
            )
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
        clash_client.ensure_anthropic_block_rules(cfg)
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


def remove_channel_node(
    ch_id: str,
    node_name: str,
    engine=None,
    reload_running: bool = True,
    config_file: Optional[Path] = None,
    runtime_dir: Optional[Path] = None,
    reload_fn: Callable[[int, Path], bool] = clash_client.reload_config,
    port_check_fn: Callable[[int], bool] = is_port_listening,
) -> dict:
    """安全移除托管通道中的单条非在用废节点（多策略组同步清理，重载失败自动回滚）。"""
    with _MGR_LOCK:
        target_node = str(node_name or "").strip()
        if not target_node:
            return {"ok": False, "error": "缺少节点名称"}
        raw = _load_editable_raw_config(config_file)
        target = next((c for c in (raw.get("channels") or []) if c.get("id") == ch_id), None)
        if not target or not target.get("managed"):
            return {"ok": False, "error": "仅托管代理通道支持移除节点"}

        rt_dir = runtime_dir or config.RUNTIME_DIR
        cfg_path = _resolve_channel_yaml_path(target, rt_dir)
        if not cfg_path.is_file():
            return {"ok": False, "error": "通道配置文件不存在"}

        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        proxies = [p for p in (cfg.get("proxies") or []) if isinstance(p, dict) and p.get("name")]
        if not any(str(p.get("name") or "").strip() == target_node for p in proxies):
            return {"ok": False, "error": f"未在通道配置中找到节点：{target_node}"}
        if len(proxies) <= 1:
            return {"ok": False, "error": "通道至少需要保留 1 条节点，无法移除最后一条"}

        if engine is not None:
            ch_snap = ((engine.get_snapshot().get("channels") or {}).get(ch_id) or {})
            cur_node = str(ch_snap.get("current_node") or "").strip()
            is_killed = bool(ch_snap.get("killed"))
            if cur_node == target_node and not is_killed:
                return {"ok": False, "error": "该节点正在使用中，请先切换到其他节点后再移除"}

        new_proxies = [p for p in proxies if str(p.get("name") or "").strip() != target_node]
        new_names = [str(p["name"]) for p in new_proxies]
        cfg["proxies"] = new_proxies
        groups = cfg.get("proxy-groups")
        if isinstance(groups, list) and groups:
            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                if isinstance(grp.get("proxies"), list):
                    kept_group_names = [
                        str(n) for n in grp["proxies"] if str(n).strip() != target_node
                    ]
                    grp["proxies"] = kept_group_names if kept_group_names else list(new_names)
        else:
            group = str(target.get("group") or ch_id.upper())
            cfg["proxy-groups"] = [{"name": group, "type": "select", "proxies": list(new_names)}]

        clash_client.ensure_mihomo_stability_options(cfg)
        clash_client.ensure_anthropic_block_rules(cfg)
        bak_path = cfg_path.with_suffix(".yaml.bak")
        shutil.copy2(cfg_path, bak_path)
        cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

        ctrl_port = int(target.get("ctrl_port") or 0)
        if reload_running and ctrl_port and port_check_fn(ctrl_port):
            apply_ok = True
            apply_err = ""
            try:
                apply_ok = bool(reload_fn(ctrl_port, cfg_path))
                if not apply_ok:
                    apply_err = "控制接口拒绝重载该配置"
            except Exception as exc:
                apply_ok = False
                apply_err = str(exc)

            if not apply_ok:
                if bak_path.is_file():
                    shutil.copy2(bak_path, cfg_path)
                if engine is not None:
                    engine.reload_from_config()
                return {
                    "ok": False,
                    "error": f"底层代理重载失败，已自动回滚到移除前配置：{apply_err}",
                }

        tags = target.get("node_tags")
        if isinstance(tags, dict) and target_node in tags:
            tags = dict(tags)
            tags.pop(target_node, None)
            if tags:
                target["node_tags"] = tags
            else:
                target.pop("node_tags", None)
            save_raw_config(raw, config_file)

        if engine is not None:
            if hasattr(engine, "prune_channel_node"):
                engine.prune_channel_node(ch_id, target_node)
            engine.reload_from_config()

        config.append_log(f"已从通道「{target.get('label', ch_id)}」移除节点：{target_node}")
        return {
            "ok": True,
            "removed": target_node,
            "remaining": len(new_proxies),
            "message": f"已从通道移除节点：{target_node}",
        }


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
        clash_client.ensure_anthropic_block_rules(cfg)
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
        _, block_changed = clash_client.ensure_anthropic_block_rules(parsed)
        out_yaml = (
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False)
            if block_changed
            else yaml_text
        )
        cfg_path.write_text(out_yaml, encoding="utf-8")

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
