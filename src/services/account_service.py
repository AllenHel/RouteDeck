# -*- coding: utf-8 -*-
"""账号/页面配置管理、防串线校验与管理台下拉选项汇总服务（L3 核心业务层）。"""

import copy
import os
from pathlib import Path
import re
from typing import Optional

from .. import config
from ..core.managed_apps import _normalize_exec_path_str, normalize_app_args
from ..platform import desktop_apps, taskbar
from .channel_service import _sanitized_channel_dict
from .config_store import (
    COLOR_PRESETS,
    _MGR_LOCK,
    _load_editable_raw_config,
    _normalize_keywords,
    _slugify_id,
    save_raw_config,
)
from .subscription_service import list_all_subscriptions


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
                res = desktop_apps.resolve_desktop_app_path(raw_exec)
                if not res.get("ok"):
                    return {}, str(res.get("error") or "无法解析所填软件路径")
                exec_path = str(res.get("executable_path") or "").strip()
                resolved_pname = str(res.get("process_name") or "").strip()
                resolved_args = list(res.get("app_args") or [])
            else:
                exec_path = _normalize_exec_path_str(raw_exec)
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
            app_args = normalize_app_args(payload.get("app_args"))
        elif resolved_args:
            app_args = resolved_args
        else:
            app_args = normalize_app_args((existing_acc or {}).get("app_args"))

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
                taskbar.ensure_account_icons()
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
                taskbar.ensure_account_icons()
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
        "chrome_profiles": desktop_apps.scan_default_chrome_profiles(),
        "subscriptions": subs_res.get("subscriptions") or [],
        "subscription_error": subs_res.get("clash_error"),
    }
