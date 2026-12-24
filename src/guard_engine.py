# -*- coding: utf-8 -*-
"""方案 A 养号安全守卫核心逻辑（严锁出口 IP、仅同出口线路互备、绝不偷换新 IP）。"""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Optional
import uuid

from . import clash_client
from .config import (
    ACCOUNTS,
    CHANNELS,
    CHECK_INTERVAL_SEC,
    MAX_FAILS_BEFORE_RESCUE,
    RUNTIME_DIR,
    STATE_FILE,
    append_log,
)
from .core import ai_probe
from .core.network import is_port_listening
from .core.process_control import default_respawn_mihomo, probe_single_node_isolated, stop_channel_mihomo


def normalize_node_family(node_name: str) -> str:
    """剥离线路前缀（如【8x】透传专线|）与尾部修饰，提取家宽基础家族名。"""
    s = (node_name or "").strip()
    s = re.sub(r"^【[^】]+】[^|]*\|", "", s)
    s = re.sub(r"\|(优秀|不可直连|稳定|备用|推荐|直连)$", "", s)
    return s.strip()


# 日本主流真实家宽 / 宽带接入商 ASN 白名单（绝不包含注册局或机房云商）
DEFAULT_JP_RESIDENTIAL_ASNS: frozenset[str] = frozenset({
    "AS2518",   # BIGLOBE Inc.
    "AS4713",   # NTT / OCN
    "AS2527",   # Sony Network Communications (NURO / So-net)
    "AS17676",  # SoftBank Corp. / Yahoo BB
    "AS2516",   # KDDI / au one
    "AS4685",   # Asahi Net
    "AS2497",   # IIJ
    "AS9617",   # J:COM
    "AS2519",   # ARTERIA Networks
    "AS17511",  # OPTAGE / eo
    "AS17688",  # NIFTY
    "AS55391",  # INTERNET MULTIFEED / transix
    "AS18126",  # Chubu Telecommunications / Commufa
    "AS10013",  # NTT Plala
    "AS17513",  # QTNet
    "AS4725",   # SoftBank / ODN
})

_MAX_TRUSTED_OVERRIDE_IPS = 10


def _extract_asn_from_ip_info(ip_info: dict) -> str:
    raw_asn = str((ip_info or {}).get("asn") or "").strip().upper()
    if re.fullmatch(r"AS\d+", raw_asn):
        return raw_asn
    combined = " ".join(
        str((ip_info or {}).get(k) or "").strip()
        for k in ("org", "isp")
    )
    m = re.search(r"\bAS(\d+)\b", combined, flags=re.IGNORECASE)
    return f"AS{m.group(1)}" if m else ""


def _check_residential_policy(ip_info: dict, ch_cfg: dict) -> tuple[bool, str, str]:
    """返回 (是否通过, 原因, 拦截类别：''|'country'|'missing_org'|'blacklist'|'not_whitelisted')。"""
    country = (ip_info.get("country") or "").strip().upper()
    org = (ip_info.get("org") or "").strip()
    isp = (ip_info.get("isp") or "").strip()
    domain = (ip_info.get("domain") or "").strip()
    trusted_country = (ch_cfg.get("trusted_country") or "").strip().upper()
    display_org = org or isp

    if trusted_country and country != trusted_country:
        return False, f"归属国家异常（当前为 {country or '未知'}，非 {trusted_country}）", "country"

    combined_low = " ".join(p for p in (org, isp, domain) if p).lower()
    if not combined_low:
        return False, "缺少运营商信息，保守按异常处理", "missing_org"

    # 机房 / 云商黑名单最高优先级一票否决（同时检查 org、isp、domain）
    for blk in ch_cfg.get("blocked_isp_keywords") or ():
        if blk and blk.lower() in combined_low:
            return False, f"命中非家宽机房/云商黑名单（{display_org}）", "blacklist"

    for ok_kw in ch_cfg.get("trusted_isp_keywords") or ():
        if ok_kw and ok_kw.lower() in combined_low:
            return True, f"真家宽白名单验证通过（{display_org}）", ""

    asn = _extract_asn_from_ip_info(ip_info)
    allowed_asns: set[str] = {
        str(x).strip().upper()
        for x in (ch_cfg.get("trusted_asns") or ())
        if str(x).strip()
    }
    if trusted_country == "JP":
        allowed_asns.update(DEFAULT_JP_RESIDENTIAL_ASNS)
    if asn and asn in allowed_asns:
        return True, f"真家宽 ASN 白名单验证通过（{asn} / {display_org}）", ""

    return False, f"运营商不在真家宽白名单内（{display_org}）", "not_whitelisted"


def is_trusted_residential(ip_info: dict, ch_cfg: dict) -> tuple[bool, str]:
    """校验出口 IP 是否满足可信真家宽锁区条件（国家匹配 + 黑名单否决 + 关键词/ASN 白名单）。"""
    ok, reason, _kind = _check_residential_policy(ip_info, ch_cfg)
    return ok, reason


def _parse_timer_target(raw: str) -> Optional[datetime]:
    """解析倒计时目标时间字符串（兼容 YYYY-MM-DD HH:MM[:SS] 与 ISO T 分隔）。"""
    s = str(raw or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").rstrip("Z")
    if "." in s:
        s = s.split(".", 1)[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def format_timer_remaining(target_at: str, now: Optional[datetime] = None) -> dict:
    """计算倒计时剩余时间与人类可读文案。"""
    target_dt = _parse_timer_target(target_at)
    if target_dt is None:
        return {
            "expired": False,
            "remaining_sec": 0,
            "short_text": "时间无效",
            "full_text": "目标时间无效",
        }
    ref_now = now or datetime.now()
    sec = int((target_dt - ref_now).total_seconds())
    if sec <= 0:
        return {
            "expired": True,
            "remaining_sec": 0,
            "short_text": "已到期",
            "full_text": "已到期，请及时处理",
        }
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        short_txt = f"剩{days}天{hours}时"
        full_txt = f"剩余 {days}天 {hours:02d}小时 {minutes:02d}分"
    elif hours > 0:
        short_txt = f"剩{hours}时{minutes}分"
        full_txt = f"剩余 {hours}小时 {minutes:02d}分"
    else:
        show_m = max(1, minutes)
        short_txt = f"剩{show_m}分"
        full_txt = f"剩余不足 {show_m} 分钟" if minutes == 0 else f"剩余 {minutes} 分钟"
    return {
        "expired": False,
        "remaining_sec": sec,
        "short_text": short_txt,
        "full_text": full_txt,
    }


def get_same_family_candidates(current_node: str, all_nodes: list[str]) -> list[str]:
    """返回与当前节点同一家宽家族的可用备用线路（排除自身与不可直连线路）。"""
    if not current_node:
        return []
    target_family = normalize_node_family(current_node)
    candidates: list[str] = []
    for n in all_nodes or []:
        if not n or n == current_node or "不可直连" in n:
            continue
        if normalize_node_family(n) == target_family:
            candidates.append(n)
    return candidates


def rank_same_family_candidates(
    ctrl_port: int,
    candidates: list[str],
    test_delay_fn: Callable[[int, str], int],
) -> list[str]:
    """按实测延迟从低到高排序同出口备用候选节点；测速失败项置于末尾兜底。"""
    if len(candidates) <= 1:
        return list(candidates)
    scored: list[tuple[int, int, int, str]] = []
    for idx, cand in enumerate(candidates):
        try:
            delay = int(test_delay_fn(ctrl_port, cand))
        except Exception:
            delay = -1
        if delay > 0:
            scored.append((0, delay, idx, cand))
        else:
            scored.append((1, 0, idx, cand))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in scored]


class GuardEngine:
    """严锁出口 IP 的双家宽守护与状态调度中心。"""

    def __init__(
        self,
        state_file: Path = STATE_FILE,
        channels: dict = CHANNELS,
        accounts: list[dict] = ACCOUNTS,
        port_check_fn: Callable[[int], bool] = is_port_listening,
        get_group_fn: Callable[[int, str], dict] = clash_client.get_group_info,
        switch_node_fn: Callable[[int, str, str], dict] = clash_client.switch_node,
        get_exit_ip_fn: Callable[[int], dict] = clash_client.get_exit_ip_info,
        test_delay_fn: Callable[[int, str], int] = clash_client.test_node_delay,
        respawn_fn: Callable[[str, Optional[str]], bool] = default_respawn_mihomo,
        stop_channel_fn: Optional[Callable[[str, Path], bool]] = None,
        probe_node_fn: Optional[Callable[..., dict]] = None,
        ai_probe_fn: Optional[Callable[..., dict]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[[str], None] = append_log,
        max_fails_before_rescue: Optional[int] = None,
    ) -> None:
        self.state_file = Path(state_file)
        self.channels = channels
        self.accounts = accounts
        self._port_check = port_check_fn
        self._get_group = get_group_fn
        self._switch_node = switch_node_fn
        self._get_exit_ip = get_exit_ip_fn
        self._test_delay = test_delay_fn
        self._respawn = respawn_fn
        self._stop_channel = stop_channel_fn
        self._probe_node = probe_node_fn or probe_single_node_isolated
        self._ai_probe_fn = ai_probe_fn or ai_probe.run_ai_probe_via_port
        self._sleep = sleep_fn
        self._log = log_fn
        self._max_fails_before_rescue = max(
            1,
            int(MAX_FAILS_BEFORE_RESCUE if max_fails_before_rescue is None else max_fails_before_rescue),
        )

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._persistent = self._load_state()
        self._fail_counts = {cid: 0 for cid, c in self.channels.items() if c.get("managed")}
        self._snapshots: dict[str, dict] = {}
        self._node_probe_cache: dict[str, dict[str, dict]] = {}
        self._batch_probe_jobs: dict[str, dict] = {}
        self._batch_probe_stops: dict[str, threading.Event] = {}
        persisted_probes = self._persistent.get("node_probes") or {}
        if isinstance(persisted_probes, dict):
            for cid, bucket in persisted_probes.items():
                if isinstance(bucket, dict):
                    self._node_probe_cache[str(cid)] = {
                        str(n): dict(v) for n, v in bucket.items() if isinstance(v, dict)
                    }
        self._events: list[dict] = []
        self._last_checked_at: Optional[str] = None
        self._init_default_snapshots()

    def _chrome_account_ids(self) -> list[str]:
        return [a["id"] for a in self.accounts if a.get("kind") == "chrome"]

    def _all_account_ids(self) -> list[str]:
        return [a["id"] for a in self.accounts if a.get("id")]

    def _remember_trusted_override_ip(self, ch_state: dict, ip: str) -> None:
        if not ip:
            return
        cur_list = [str(x) for x in (ch_state.get("trusted_override_ips") or []) if str(x).strip()]
        if ip in cur_list:
            cur_list.remove(ip)
        cur_list.insert(0, ip)
        ch_state["trusted_override_ips"] = cur_list[:_MAX_TRUSTED_OVERRIDE_IPS]

    def _has_verified_residential_history(self, ch_id: str, ip: str) -> Optional[dict]:
        """在历史台账中检索该 IP 是否曾被验证为合法真家宽，避免归属地源抖动误杀。"""
        if not ip:
            return None
        bad_marks = ("拦截", "漂移", "异常")
        with self._lock:
            for item in self._persistent.get("ip_history") or []:
                if item.get("channel") != ch_id or item.get("ip") != ip:
                    continue
                reason = str(item.get("reason") or "")
                org = str(item.get("org") or "").strip()
                if any(m in reason for m in bad_marks):
                    continue
                if not org or org == "未知运营商":
                    continue
                loc = str(item.get("location") or "")
                parts = [p.strip() for p in loc.split(",") if p.strip()]
                city = parts[0] if len(parts) >= 2 else ""
                country = parts[-1] if parts else ""
                return {"ip": ip, "city": city, "region": "", "country": country, "org": org}
        return None

    def _channel_accounts_label(self, ch_id: str) -> str:
        names = [a["name"] for a in self.accounts if a.get("channel") == ch_id]
        if names:
            return " / ".join(names)
        return self.channels.get(ch_id, {}).get("label", ch_id)

    def _fallback_nodes(self, ch_id: str) -> list[str]:
        """当通道熔断、离线或控制接口异常时，从本地 YAML/缓存兜底返回可用节点列表。"""
        ch = self.channels.get(ch_id) or {}
        nodes = clash_client.list_nodes_from_config(ch.get("config_path"), ch.get("group", ""))
        if nodes:
            return nodes
        with self._lock:
            prev_nodes = list((self._snapshots.get(ch_id) or {}).get("nodes") or [])
            if prev_nodes:
                return prev_nodes
            last_node = str(
                ((self._persistent.get("channels") or {}).get(ch_id) or {}).get("last_node") or ""
            ).strip()
        return [last_node] if last_node else []

    def _get_node_probes_copy(self, ch_id: str) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in (self._node_probe_cache.get(ch_id) or {}).items()}

    def _record_node_probe(
        self,
        ch_id: str,
        node_name: str,
        result: dict,
        persist: bool = True,
    ) -> None:
        with self._lock:
            bucket = self._node_probe_cache.setdefault(ch_id, {})
            bucket[node_name] = dict(result)
            persisted_bucket = self._persistent.setdefault("node_probes", {}).setdefault(ch_id, {})
            persisted_bucket[node_name] = dict(result)
            if persist:
                self._save_state()
            if ch_id in self._snapshots:
                self._snapshots[ch_id]["node_probes"] = {k: dict(v) for k, v in bucket.items()}

    def prune_channel_node(self, ch_id: str, node_name: str) -> None:
        """移除通道节点后，同步清理旧体检记录、当前节点引用并刷新快照。"""
        target = str(node_name or "").strip()
        if not target:
            return
        ch = self.channels.get(ch_id) or {}
        cfg_nodes = clash_client.list_nodes_from_config(ch.get("config_path"), ch.get("group", ""))
        with self._lock:
            bucket = self._node_probe_cache.get(ch_id)
            if isinstance(bucket, dict):
                bucket.pop(target, None)
            persisted_probes = (self._persistent.get("node_probes") or {}).get(ch_id)
            if isinstance(persisted_probes, dict):
                persisted_probes.pop(target, None)
            ch_state = (self._persistent.get("channels") or {}).get(ch_id)
            if isinstance(ch_state, dict) and str(ch_state.get("last_node") or "").strip() == target:
                ch_state["last_node"] = ""
            snap = self._snapshots.get(ch_id)
            if isinstance(snap, dict):
                snap["node_probes"] = {
                    k: dict(v) for k, v in (self._node_probe_cache.get(ch_id) or {}).items()
                }
                if cfg_nodes:
                    snap["nodes"] = [n for n in cfg_nodes if str(n).strip() != target]
                else:
                    snap["nodes"] = [n for n in (snap.get("nodes") or []) if str(n).strip() != target]
                if str(snap.get("current_node") or "").strip() == target:
                    snap["current_node"] = ""
            self._save_state()

    def _init_default_snapshots(self) -> None:
        for cid, ch in self.channels.items():
            if not ch.get("managed"):
                self._snapshots[cid] = {
                    "id": cid,
                    "label": ch["label"],
                    "region": ch["region"],
                    "port": ch["port"],
                    "managed": False,
                    "listening": False,
                    "status": "unknown",
                    "message": "等待首轮检测",
                }
            else:
                saved = self._persistent.get("channels", {}).get(cid, {})
                lock_mode = saved.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
                self._snapshots[cid] = {
                    "id": cid,
                    "label": ch["label"],
                    "region": ch["region"],
                    "port": ch["port"],
                    "ctrl_port": ch["ctrl_port"],
                    "group": ch["group"],
                    "managed": True,
                    "listening": False,
                    "current_node": saved.get("last_node") or "",
                    "nodes": self._fallback_nodes(cid),
                    "node_probes": self._get_node_probes_copy(cid),
                    "batch_probe": self.get_batch_probe_status(cid),
                    "delay_ms": -1,
                    "actual_ip": None,
                    "ip_info": saved.get("last_ip_info") or {},
                    "locked_ip": saved.get("locked_ip") or ch.get("default_locked_ip"),
                    "lock_mode": lock_mode,
                    "lock_mode_label": "动态真家宽锁区" if lock_mode == "jp_residential" else "严锁单 IP",
                    "supports_residential_mode": bool(ch.get("trusted_country")),
                    "kill_switch": bool(saved.get("kill_switch", False)),
                    "killed": bool(saved.get("killed", False)),
                    "last_kill_reason": saved.get("last_kill_reason") or "",
                    "last_kill_ip": saved.get("last_kill_ip") or "",
                    "last_kill_ip_info": dict(saved.get("last_kill_ip_info") or {}),
                    "ip_matched": None,
                    "fail_count": 0,
                    "status": "alert" if saved.get("killed") else "unknown",
                    "message": "已触发熔断断流，请在总控台恢复通道" if saved.get("killed") else "等待首轮检测",
                    "updated_at": None,
                }

    def _load_state(self) -> dict:
        chrome_ids = self._chrome_account_ids()
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("channels", {})
                    for cid, ch in self.channels.items():
                        if ch.get("managed"):
                            ch_s = data["channels"].setdefault(cid, {})
                            ch_s.setdefault("lock_mode", ch.get("default_lock_mode", "strict_ip"))
                            ch_s.setdefault("kill_switch", False)
                            ch_s.setdefault("killed", False)
                    if not isinstance(data.get("ip_history"), list):
                        data["ip_history"] = []
                    notes = data.get("account_notes")
                    if not isinstance(notes, dict):
                        notes = {}
                    for aid in chrome_ids:
                        notes.setdefault(aid, "")
                    data["account_notes"] = notes
                    timers = data.get("account_timers")
                    if not isinstance(timers, dict):
                        timers = {}
                    data["account_timers"] = timers
                    if not isinstance(data.get("node_probes"), dict):
                        data["node_probes"] = {}
                    return data
            except Exception:
                pass
        channels_state = {}
        for cid, ch in self.channels.items():
            if ch.get("managed"):
                channels_state[cid] = {
                    "locked_ip": ch.get("default_locked_ip") or None,
                    "lock_mode": ch.get("default_lock_mode", "strict_ip"),
                    "last_node": None,
                    "last_ip_info": {},
                }
        return {
            "channels": channels_state,
            "ip_history": [],
            "account_notes": {aid: "" for aid in chrome_ids},
            "account_timers": {},
            "node_probes": {},
        }

    def _save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._persistent, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.state_file)

    def _add_event(self, level: str, channel: str, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        should_log = True
        log_suffix = ""
        with self._lock:
            if (
                self._events
                and self._events[0]["level"] == level
                and self._events[0]["channel"] == channel
                and self._events[0]["message"] == message
            ):
                ev = self._events[0]
                ev["time"] = ts
                ev["count"] = ev.get("count", 1) + 1
                should_log = (ev["count"] % 10 == 0)
                log_suffix = f"（连续第 {ev['count']} 次）"
            else:
                self._events.insert(
                    0,
                    {
                        "time": ts,
                        "first_time": ts,
                        "level": level,
                        "channel": channel,
                        "message": message,
                        "count": 1,
                    },
                )
                self._events = self._events[:50]
        if should_log:
            self._log(f"[{channel}] {message}{log_suffix}")

    def _record_ip_history(
        self,
        ch_id: str,
        ip: str,
        ip_info: dict,
        node: str,
        reason: str,
    ) -> None:
        if not ip:
            return
        accounts_label = self._channel_accounts_label(ch_id)
        city = (ip_info or {}).get("city") or ""
        country = (ip_info or {}).get("country") or ""
        loc = ", ".join(p for p in (city, country) if p) or "未知地区"
        org = (ip_info or {}).get("org") or "未知运营商"
        with self._lock:
            history = self._persistent.setdefault("ip_history", [])
            last_for_ch = next((item for item in history if item.get("channel") == ch_id), None)
            if last_for_ch and last_for_ch.get("ip") == ip:
                return
            history.insert(
                0,
                {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "channel": ch_id,
                    "accounts": accounts_label,
                    "ip": ip,
                    "location": loc,
                    "org": org,
                    "node": node or "",
                    "reason": reason,
                },
            )
            self._persistent["ip_history"] = history[:100]
            self._save_state()

    def _invoke_stop_channel(self, ch_id: str) -> bool:
        ch = self.channels.get(ch_id) or {}
        cfg_path = Path(ch.get("config_path") or (RUNTIME_DIR / ch_id / "config.yaml"))
        if self._stop_channel is not None:
            return bool(self._stop_channel(ch_id, cfg_path))
        return bool(stop_channel_mihomo(ch_id, cfg_path))

    def check_channel(self, ch_id: str) -> dict:
        """执行单条受控家宽通道的存活、出口 IP 与方案 A 严锁巡检。"""
        ch = self.channels[ch_id]
        port = ch["port"]
        ctrl_port = ch["ctrl_port"]
        group = ch["group"]
        label = ch["label"]

        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            locked_ip = ch_state.get("locked_ip")
            last_node = ch_state.get("last_node")
            lock_mode = ch_state.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
            kill_switch = bool(ch_state.get("kill_switch", False))
            is_killed = bool(ch_state.get("killed", False))
        lock_mode_label = "动态真家宽锁区" if lock_mode == "jp_residential" else "严锁单 IP"

        if is_killed:
            listening_now = self._port_check(port)
            fallback_nodes = self._fallback_nodes(ch_id)
            snap = {
                "id": ch_id,
                "label": label,
                "region": ch["region"],
                "port": port,
                "ctrl_port": ctrl_port,
                "group": group,
                "managed": True,
                "listening": listening_now,
                "current_node": last_node or "",
                "nodes": fallback_nodes,
                "node_probes": self._get_node_probes_copy(ch_id),
                "delay_ms": -1,
                "actual_ip": None,
                "ip_info": ch_state.get("last_ip_info") or {},
                "locked_ip": locked_ip,
                "lock_mode": lock_mode,
                "lock_mode_label": lock_mode_label,
                "supports_residential_mode": bool(ch.get("trusted_country")),
                "kill_switch": kill_switch,
                "killed": True,
                "last_kill_reason": ch_state.get("last_kill_reason") or "",
                "last_kill_ip": ch_state.get("last_kill_ip") or "",
                "last_kill_ip_info": dict(ch_state.get("last_kill_ip_info") or {}),
                "ip_matched": False,
                "fail_count": self._fail_counts.get(ch_id, 0),
                "status": "alert",
                "message": f"{label}已触发熔断断流，可点击节点隔离探测出口 IP，或核实安全后直接切换恢复。",
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
            with self._lock:
                self._snapshots[ch_id] = snap
            return snap

        listening = self._port_check(port)
        ctrl_up = self._port_check(ctrl_port)
        if not listening or not ctrl_up:
            self._add_event("warning", ch_id, f"{label}代理引擎离线，正在静默拉起")
            ok = self._respawn(ch_id, last_node)
            listening = self._port_check(port)
            ctrl_up = self._port_check(ctrl_port)
            if not ok or not listening:
                snap = {
                    "id": ch_id,
                    "label": label,
                    "region": ch["region"],
                    "port": port,
                    "ctrl_port": ctrl_port,
                    "group": group,
                    "managed": True,
                    "listening": False,
                    "current_node": last_node or "",
                    "nodes": self._fallback_nodes(ch_id),
                    "node_probes": self._get_node_probes_copy(ch_id),
                    "delay_ms": -1,
                    "actual_ip": None,
                    "ip_info": {},
                    "locked_ip": locked_ip,
                    "lock_mode": lock_mode,
                    "lock_mode_label": lock_mode_label,
                    "supports_residential_mode": bool(ch.get("trusted_country")),
                    "kill_switch": kill_switch,
                    "killed": False,
                    "last_kill_reason": "",
                    "last_kill_ip": "",
                    "last_kill_ip_info": {},
                    "ip_matched": False,
                    "fail_count": self._fail_counts.get(ch_id, 0) + 1,
                    "status": "alert",
                    "message": f"{label}引擎拉起失败，已暂停使用该通道",
                    "updated_at": datetime.now().strftime("%H:%M:%S"),
                }
                with self._lock:
                    self._fail_counts[ch_id] = snap["fail_count"]
                    self._snapshots[ch_id] = snap
                return snap
            self._add_event("info", ch_id, f"{label}引擎已拉起并恢复运行")

        current_node = last_node or ""
        all_nodes: list[str] = []
        try:
            ginfo = self._get_group(ctrl_port, group)
            current_node = ginfo.get("current") or current_node
            all_nodes = ginfo.get("all") or []
        except Exception as exc:
            self._add_event("warning", ch_id, f"{label}控制接口读取失败：{exc}")
        if not all_nodes:
            all_nodes = self._fallback_nodes(ch_id)

        if current_node:
            with self._lock:
                ch_state["last_node"] = current_node
                self._save_state()

        delay_ms = -1
        if current_node:
            try:
                delay_ms = self._test_delay(ctrl_port, current_node)
            except Exception:
                delay_ms = -1

        ip_info = self._get_exit_ip(port) or {}
        actual_ip = ip_info.get("ip")

        status = "ok"
        ip_matched = None
        message = "出口 IP 锁定正常"

        if actual_ip:
            prev_fails = self._fail_counts.get(ch_id, 0)
            self._fail_counts[ch_id] = 0
            if lock_mode == "jp_residential":
                missing_geo = not ip_info.get("country") and not ip_info.get("org")
                geo_unknown_warn = False
                if missing_geo:
                    cached_geo = ch_state.get("last_ip_info") or {}
                    hist_geo = self._has_verified_residential_history(ch_id, actual_ip)
                    if actual_ip == locked_ip:
                        trusted, reason = True, "保持原已验证真家宽 IP"
                        if cached_geo.get("ip") == actual_ip and (cached_geo.get("country") or cached_geo.get("org")):
                            ip_info = dict(cached_geo)
                    elif hist_geo is not None:
                        trusted, reason = True, f"命中历史已验证真家宽 IP（{hist_geo.get('org', '')}）"
                        ip_info = hist_geo
                    else:
                        trusted = False
                        geo_unknown_warn = True
                        reason = "归属地暂未查询到"
                else:
                    trusted, reason, block_kind = _check_residential_policy(ip_info, ch)
                    # 仅针对「运营商名称不在白名单」支持人工核实放行；国家不符与机房黑名单绝不放行
                    if not trusted and block_kind == "not_whitelisted":
                        override_ips = ch_state.get("trusted_override_ips") or []
                        if actual_ip in override_ips:
                            trusted, reason = True, "已按人工核实记录放行"

                if geo_unknown_warn:
                    ip_matched = None
                    status = "warning"
                    message = f"{label}出口 {actual_ip} 归属地暂未查询到，观察中（未触发熔断）"
                    self._add_event("warning", ch_id, message)
                elif trusted:
                    ip_matched = True
                    old_ip = locked_ip
                    if actual_ip != old_ip:
                        locked_ip = actual_ip
                        with self._lock:
                            ch_state["locked_ip"] = actual_ip
                            if ip_info.get("country") or ip_info.get("org"):
                                ch_state["last_ip_info"] = ip_info
                            self._save_state()
                        self._add_event(
                            "info",
                            ch_id,
                            f"{label}动态真家宽正常轮换：{old_ip or '无'} → {actual_ip}（{ip_info.get('org', '')}）",
                        )
                        self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "动态真家宽正常轮换")
                    else:
                        with self._lock:
                            if ip_info.get("country") or ip_info.get("org"):
                                ch_state["last_ip_info"] = ip_info
                            self._save_state()
                        self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "当前锁定生效")
                        if prev_fails > 0:
                            self._add_event("info", ch_id, f"{label}线路已恢复连通，出口保持 {actual_ip}")
                    if delay_ms > 800:
                        status = "warning"
                        message = f"真家宽正常，但当前延迟偏高（{delay_ms} ms）"
                    else:
                        status = "ok"
                        message = f"{ch['region']}真家宽锁区正常"
                else:
                    ip_matched = False
                    status = "ip_drift"
                    message = (
                        f"{label}检测到非可信真家宽出口：{actual_ip}（{reason}），"
                        "已按方案 A 锁止保护，请核实后手动处理。"
                    )
                    self._add_event("alert", ch_id, message)
                    self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "非真家宽告警拦截")
            else:
                if not locked_ip:
                    locked_ip = actual_ip
                    with self._lock:
                        ch_state["locked_ip"] = locked_ip
                        ch_state["last_ip_info"] = ip_info
                        self._save_state()
                    self._add_event("info", ch_id, f"{label}已自动锁定初始出口 IP：{locked_ip}")
                    self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "首次锁定基准")
                    ip_matched = True
                    message = "出口 IP 锁定正常"
                elif actual_ip == locked_ip:
                    ip_matched = True
                    with self._lock:
                        ch_state["last_ip_info"] = ip_info
                        self._save_state()
                    self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "当前锁定生效")
                    if prev_fails > 0:
                        self._add_event("info", ch_id, f"{label}线路已恢复连通，出口 IP 保持 {actual_ip}")
                    if delay_ms > 800:
                        status = "warning"
                        message = f"出口 IP 正常，但当前延迟偏高（{delay_ms} ms）"
                    else:
                        status = "ok"
                        message = "出口 IP 锁定正常"
                else:
                    ip_matched = False
                    status = "ip_drift"
                    message = (
                        f"{label}出口 IP 发生漂移！已锁定 {locked_ip}，当前变为 {actual_ip}。"
                        "为保账号安全未自动切换，请核实后手动处理。"
                    )
                    self._add_event("alert", ch_id, message)
                    self._record_ip_history(ch_id, actual_ip, ip_info, current_node, "出口 IP 漂移告警")
        else:
            fails = self._fail_counts.get(ch_id, 0) + 1
            self._fail_counts[ch_id] = fails
            ip_matched = False
            if fails < self._max_fails_before_rescue:
                status = "warning"
                message = f"{label}出口探测超时（第 {fails}/{self._max_fails_before_rescue} 次），观察中"
                if fails == 1:
                    self._add_event("warning", ch_id, message)
            else:
                recovered = False
                original_node = current_node
                active_node = original_node
                candidates = get_same_family_candidates(original_node, all_nodes)
                candidates = rank_same_family_candidates(ctrl_port, candidates, self._test_delay)
                self._add_event(
                    "warning",
                    ch_id,
                    f"{label}连续 {fails} 次超时，按方案 A 仅在同出口备用线路中择优排查（共 {len(candidates)} 条）",
                )
                for cand in candidates:
                    try:
                        self._switch_node(ctrl_port, group, cand)
                        active_node = cand
                    except Exception:
                        continue
                    self._sleep(2)
                    cand_info = self._get_exit_ip(port) or {}
                    cand_ip = cand_info.get("ip")
                    cand_ok = False
                    if cand_ip:
                        if lock_mode == "jp_residential":
                            cand_ok = (cand_ip == locked_ip) or is_trusted_residential(cand_info, ch)[0]
                        else:
                            cand_ok = (not locked_ip) or (cand_ip == locked_ip)
                    if cand_ok:
                        current_node = cand
                        actual_ip = cand_ip
                        ip_info = cand_info
                        ip_matched = True
                        status = "ok"
                        self._fail_counts[ch_id] = 0
                        with self._lock:
                            ch_state["last_node"] = cand
                            ch_state["last_ip_info"] = cand_info
                            if not locked_ip or lock_mode == "jp_residential":
                                locked_ip = cand_ip
                                ch_state["locked_ip"] = locked_ip
                            self._save_state()
                        message = f"已切至同出口备用线路 {cand} 并恢复连通（出口：{cand_ip}）"
                        self._add_event("info", ch_id, f"{label}{message}")
                        self._record_ip_history(ch_id, cand_ip, cand_info, cand, "同出口备用线路恢复")
                        try:
                            delay_ms = self._test_delay(ctrl_port, cand)
                        except Exception:
                            pass
                        recovered = True
                        break
                    elif cand_ip and locked_ip and cand_ip != locked_ip:
                        self._add_event(
                            "warning",
                            ch_id,
                            f"备用线路 {cand} 出口为 {cand_ip}，与锁定 IP {locked_ip} 不符，已拒绝并回退",
                        )

                if not recovered:
                    if original_node and active_node != original_node:
                        try:
                            self._switch_node(ctrl_port, group, original_node)
                            current_node = original_node
                        except Exception:
                            pass
                    status = "alert"
                    message = (
                        f"{label}锁定出口（{locked_ip or '未锁定'}）当前不可达。"
                        "已按方案 A 严锁策略保持原节点，绝不私自更换新 IP，请手动切节点。"
                    )
                    self._add_event("alert", ch_id, message)

        killed_now = False
        if status == "ip_drift" and kill_switch:
            try:
                self._invoke_stop_channel(ch_id)
            except Exception as exc:
                self._add_event("warning", ch_id, f"{label}自动熔断停流执行异常：{exc}")
            killed_now = True
            listening = False
            status = "alert"
            message += "（已自动熔断断流）"
            with self._lock:
                ch_state["killed"] = True
                ch_state["last_kill_reason"] = message
                ch_state["last_kill_ip"] = actual_ip or ""
                ch_state["last_kill_ip_info"] = dict(ip_info or {})
                self._save_state()
            self._add_event("alert", ch_id, f"{label}发生 IP 异常，已自动拉闸断流停止本地端口 {port}")

        snap = {
            "id": ch_id,
            "label": label,
            "region": ch["region"],
            "port": port,
            "ctrl_port": ctrl_port,
            "group": group,
            "managed": True,
            "listening": listening,
            "current_node": current_node,
            "nodes": all_nodes,
            "node_probes": self._get_node_probes_copy(ch_id),
            "delay_ms": delay_ms,
            "actual_ip": actual_ip,
            "ip_info": ip_info,
            "locked_ip": locked_ip,
            "lock_mode": lock_mode,
            "lock_mode_label": lock_mode_label,
            "supports_residential_mode": bool(ch.get("trusted_country")),
            "kill_switch": kill_switch,
            "killed": killed_now,
            "last_kill_reason": ch_state.get("last_kill_reason", "") if killed_now else "",
            "last_kill_ip": ch_state.get("last_kill_ip", "") if killed_now else "",
            "last_kill_ip_info": dict(ch_state.get("last_kill_ip_info") or {}) if killed_now else {},
            "ip_matched": ip_matched,
            "fail_count": self._fail_counts.get(ch_id, 0),
            "status": status,
            "message": message,
            "updated_at": datetime.now().strftime("%H:%M:%S"),
        }
        with self._lock:
            self._snapshots[ch_id] = snap
        return snap

    def check_unmanaged_channels(self) -> None:
        for cid, ch in self.channels.items():
            if ch.get("managed"):
                continue
            listening = self._port_check(ch["port"])
            snap = {
                "id": cid,
                "label": ch["label"],
                "region": ch["region"],
                "port": ch["port"],
                "managed": False,
                "listening": listening,
                "status": "ok" if listening else "warning",
                "message": "日常流量通道正常" if listening else f"未检测到 {ch['port']} 端口监听",
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
            with self._lock:
                self._snapshots[cid] = snap

    def run_once(self) -> dict:
        self.check_unmanaged_channels()
        for cid, ch in self.channels.items():
            if ch.get("managed"):
                self.check_channel(cid)
        with self._lock:
            self._last_checked_at = datetime.now().strftime("%H:%M:%S")
        return self.get_snapshot()

    def assess_node_probe(self, ch_id: str, ip_info: dict, ch_state: dict) -> dict:
        """结合通道安全策略评估单节点探测到的出口 IP 风险等级与操作建议。"""
        ch = self.channels.get(ch_id) or {}
        info = ip_info or {}
        actual_ip = str(info.get("ip") or "").strip()
        if not actual_ip:
            return {
                "level": "danger",
                "summary": "节点不可达或探测超时",
                "detail": "未能通过该节点探测到出口 IP，建议换其他节点或稍后重试。",
                "same_as_locked": False,
                "residential_ok": False,
                "residential_verified": False,
                "policy_allowed": False,
                "block_kind": "unreachable",
            }

        locked_ip = str(ch_state.get("locked_ip") or ch.get("default_locked_ip") or "").strip()
        lock_mode = ch_state.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
        same_as_locked = bool(locked_ip and actual_ip == locked_ip)
        trusted_country = str(ch.get("trusted_country") or "").strip().upper()
        override_ips = ch_state.get("trusted_override_ips") or []

        if trusted_country:
            missing_geo = not (info.get("country") or info.get("org") or info.get("isp"))
            if missing_geo:
                return {
                    "level": "warning",
                    "summary": "出口 IP 可达，但归属地暂未查询到",
                    "detail": "外部归属地接口暂时未返回详情，请稍后再测一次确认运营商属性。",
                    "same_as_locked": same_as_locked,
                    "residential_ok": False,
                    "residential_verified": False,
                    "policy_allowed": False,
                    "block_kind": "missing_geo",
                }
            ok, reason, block_kind = _check_residential_policy(info, ch)
            if block_kind == "blacklist":
                return {
                    "level": "danger",
                    "summary": "命中机房/云商黑名单，严禁切换",
                    "detail": reason,
                    "same_as_locked": same_as_locked,
                    "residential_ok": False,
                    "residential_verified": False,
                    "policy_allowed": False,
                    "block_kind": "blacklist",
                }
            if block_kind == "country":
                return {
                    "level": "danger",
                    "summary": "出口国家与通道要求不符，严禁切换",
                    "detail": reason,
                    "same_as_locked": same_as_locked,
                    "residential_ok": False,
                    "residential_verified": False,
                    "policy_allowed": False,
                    "block_kind": "country",
                }
            if ok or (block_kind == "not_whitelisted" and actual_ip in override_ips):
                if lock_mode == "jp_residential" or same_as_locked or not locked_ip:
                    summary = (
                        "与当前锁定 IP 一致，切换零风控风险"
                        if same_as_locked
                        else "符合真家宽安全标准，可安全切换"
                    )
                    detail = (
                        "当前节点与基准 IP 相同，仅更换连接线路。"
                        if same_as_locked
                        else "已通过国家与真家宽运营商核验。"
                    )
                    return {
                        "level": "ok",
                        "summary": summary,
                        "detail": detail,
                        "same_as_locked": same_as_locked,
                        "residential_ok": True,
                        "residential_verified": True,
                        "policy_allowed": True,
                        "block_kind": "",
                    }
                return {
                    "level": "warning",
                    "summary": "真家宽正常，但与当前锁定 IP 不同",
                    "detail": "切换后出口 IP 将改变，建议先关闭该通道窗口，并勾选「同步设为锁定基准」。",
                    "same_as_locked": False,
                    "residential_ok": True,
                    "residential_verified": True,
                    "policy_allowed": False,
                    "block_kind": "ip_diff",
                }
            return {
                "level": "warning",
                "summary": "运营商不在真家宽白名单内，请谨慎核实",
                "detail": reason,
                "same_as_locked": same_as_locked,
                "residential_ok": False,
                "residential_verified": False,
                "policy_allowed": False,
                "block_kind": "not_whitelisted",
            }

        if same_as_locked or not locked_ip:
            return {
                "level": "ok",
                "summary": (
                    "与当前锁定 IP 一致，切换零风控风险"
                    if same_as_locked
                    else "节点可达，可切换并锁定该出口 IP"
                ),
                "detail": (
                    "当前节点出口与锁定基准一致，可安心切换。"
                    if same_as_locked
                    else "切换时建议勾选「同步设为锁定基准」。"
                ),
                "same_as_locked": same_as_locked,
                "residential_ok": False,
                "residential_verified": False,
                "policy_allowed": True,
                "block_kind": "",
            }
        return {
            "level": "warning",
            "summary": "节点可达，但出口 IP 与当前锁定基准不同",
            "detail": "严锁单 IP 模式下切换会变更出口 IP，建议先关闭该通道窗口，并勾选「同步设为锁定基准」。",
            "same_as_locked": False,
            "residential_ok": False,
            "residential_verified": False,
            "policy_allowed": False,
            "block_kind": "ip_diff",
        }

    def probe_node(
        self,
        ch_id: str,
        node_name: str,
        force_isolated: bool = False,
        include_ai: bool = False,
        persist: bool = True,
    ) -> dict:
        """探测指定节点的延迟与真实出口 IP（AI 全面体检强制走独立隔离探针防串号）。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        target_node = str(node_name or "").strip()
        if not target_node:
            return {"ok": False, "error": "缺少节点名称"}

        ch = self.channels[ch_id]
        with self._lock:
            ch_state = dict((self._persistent.get("channels") or {}).get(ch_id) or {})
            snap = dict(self._snapshots.get(ch_id) or {})
            prev_probe = dict((self._node_probe_cache.get(ch_id) or {}).get(target_node) or {})
        is_killed = bool(ch_state.get("killed"))
        listening = bool(snap.get("listening"))
        current_node = str(snap.get("current_node") or ch_state.get("last_node") or "")

        ai_res = None
        use_live_channel = (
            not force_isolated
            and not include_ai
            and not is_killed
            and listening
            and current_node == target_node
        )
        if use_live_channel:
            try:
                delay_ms = int(self._test_delay(ch["ctrl_port"], target_node))
            except Exception:
                delay_ms = -1
            try:
                ip_info = self._get_exit_ip(ch["port"]) or {}
            except Exception:
                ip_info = {}

            # 探测完成后校验通道是否已熔断或节点已切换，避免结果串号到旧节点
            with self._lock:
                after_state = dict((self._persistent.get("channels") or {}).get(ch_id) or {})
                after_snap = dict(self._snapshots.get(ch_id) or {})
            after_killed = bool(after_state.get("killed"))
            actual_cur = ""
            try:
                grp_info = self._get_group(ch["ctrl_port"], ch["group"]) or {}
                actual_cur = str(grp_info.get("current") or "").strip()
            except Exception:
                actual_cur = str(after_snap.get("current_node") or "").strip()

            if after_killed or (actual_cur and actual_cur != target_node):
                raw = self._probe_node(ch_id, target_node) or {}
                if not raw.get("ok"):
                    return {"ok": False, "error": "探测期间通道节点已切换，请重试"}
                delay_ms = int(raw.get("delay_ms", -1))
                ip_info = raw.get("ip_info") or {}
                assessment = self.assess_node_probe(ch_id, ip_info, after_state)
                isolated = True
            else:
                assessment = self.assess_node_probe(ch_id, ip_info, after_state)
                isolated = False
        else:
            if include_ai:
                try:
                    raw = self._probe_node(ch_id, target_node, include_ai=True) or {}
                except TypeError:
                    raw = self._probe_node(ch_id, target_node) or {}
            else:
                raw = self._probe_node(ch_id, target_node) or {}
            if not raw.get("ok"):
                return {"ok": False, "error": raw.get("error") or "隔离探测失败"}
            delay_ms = int(raw.get("delay_ms", -1))
            ip_info = raw.get("ip_info") or {}
            assessment = self.assess_node_probe(ch_id, ip_info, ch_state)
            if include_ai:
                raw_ai = raw.get("ai_probe")
                if isinstance(raw_ai, dict) and raw_ai.get("services"):
                    refined = ai_probe.summarize_ai_probe(
                        raw_ai.get("services") or {},
                        raw_ai.get("stability") or {},
                        ip_info=ip_info,
                        assessment=assessment,
                    )
                    ai_res = {
                        "services": raw_ai.get("services") or {},
                        "stability": raw_ai.get("stability") or {},
                        **refined,
                    }
                else:
                    ai_res = ai_probe.make_unreachable_ai_probe(ip_info=ip_info, assessment=assessment)
            isolated = True

        result = {
            "ok": True,
            "channel": ch_id,
            "node": target_node,
            "delay_ms": delay_ms,
            "ip_info": ip_info,
            "ip": str(ip_info.get("ip") or ""),
            "location": ", ".join(
                x for x in (ip_info.get("city"), ip_info.get("region"), ip_info.get("country")) if x
            ),
            "org": str(ip_info.get("org") or ip_info.get("isp") or ""),
            "isolated": isolated,
            "assessment": assessment,
            "probed_at": datetime.now().strftime("%H:%M:%S"),
        }
        if include_ai and ai_res is not None:
            result["ai_probe"] = ai_res
        elif not include_ai and isinstance(prev_probe.get("ai_probe"), dict) and prev_probe.get("ip") == result["ip"]:
            result["ai_probe"] = prev_probe["ai_probe"]
        self._record_node_probe(ch_id, target_node, result, persist=persist)
        return result

    def get_batch_probe_status(self, ch_id: str) -> dict:
        """返回指定通道批量体检任务当前进度状态。"""
        with self._lock:
            job = self._batch_probe_jobs.get(ch_id)
            if not job:
                return {
                    "running": False,
                    "done": 0,
                    "total": 0,
                    "current_node": "",
                    "stopped": False,
                    "auto_tag": False,
                    "tagged_count": 0,
                    "skipped_manual_count": 0,
                    "error_count": 0,
                    "started_at": "",
                    "finished_at": "",
                }
            return dict(job)

    def start_channel_batch_probe(
        self,
        ch_id: str,
        include_ai: bool = True,
        auto_tag: bool = False,
        overwrite_manual_tags: bool = False,
        interval_sec: float = 1.5,
        tag_writer_fn: Optional[Callable[..., dict]] = None,
        batch_tag_writer_fn: Optional[Callable[..., dict]] = None,
    ) -> dict:
        """启动通道逐条低频串行批量体检（温和间隔防限流，分批落盘，支持随时中止）。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        with self._lock:
            existing = self._batch_probe_jobs.get(ch_id)
            if existing and existing.get("running"):
                return {"ok": False, "error": "该通道批量体检正在进行中", "batch_probe": dict(existing)}
            nodes = list((self._snapshots.get(ch_id) or {}).get("nodes") or [])
            if not nodes:
                nodes = self._fallback_nodes(ch_id)
            if not nodes:
                return {"ok": False, "error": "当前通道暂无可探测节点"}

            stop_ev = threading.Event()
            self._batch_probe_stops[ch_id] = stop_ev
            job = {
                "running": True,
                "done": 0,
                "total": len(nodes),
                "current_node": nodes[0],
                "stopped": False,
                "auto_tag": bool(auto_tag),
                "tagged_count": 0,
                "skipped_manual_count": 0,
                "error_count": 0,
                "started_at": datetime.now().strftime("%H:%M:%S"),
                "finished_at": "",
            }
            self._batch_probe_jobs[ch_id] = job
            if ch_id in self._snapshots:
                self._snapshots[ch_id]["batch_probe"] = dict(job)

        def _worker() -> None:
            gap = max(0.0, float(interval_sec))
            flush_every = 5
            pending_tags: list[dict] = []
            unsaved_probes = 0

            def _flush_batch() -> None:
                nonlocal unsaved_probes
                if unsaved_probes > 0:
                    with self._lock:
                        self._save_state()
                    unsaved_probes = 0
                if pending_tags and batch_tag_writer_fn is not None:
                    batch_items = list(pending_tags)
                    pending_tags.clear()
                    try:
                        tr = batch_tag_writer_fn(
                            ch_id,
                            batch_items,
                            source="auto",
                            skip_if_manual=not overwrite_manual_tags,
                        ) or {}
                        with self._lock:
                            job["tagged_count"] += int(tr.get("tagged_count") or 0)
                            job["skipped_manual_count"] += int(tr.get("skipped_manual_count") or 0)
                            if ch_id in self._snapshots:
                                self._snapshots[ch_id]["batch_probe"] = dict(job)
                    except Exception:
                        pass

            try:
                for idx, node_name in enumerate(nodes):
                    if stop_ev.is_set():
                        with self._lock:
                            job["stopped"] = True
                        break
                    with self._lock:
                        job["current_node"] = node_name
                        if ch_id in self._snapshots:
                            self._snapshots[ch_id]["batch_probe"] = dict(job)
                    try:
                        res = self.probe_node(
                            ch_id,
                            node_name,
                            include_ai=include_ai,
                            persist=False,
                        )
                        if not res.get("ok"):
                            with self._lock:
                                job["error_count"] += 1
                        else:
                            unsaved_probes += 1
                            if auto_tag:
                                suggested = ((res.get("ai_probe") or {}).get("suggested_tag") or {})
                                stxt = str(suggested.get("text") or "").strip()
                                slvl = str(suggested.get("level") or "info").strip()
                                if stxt:
                                    if batch_tag_writer_fn is not None:
                                        pending_tags.append({"name": node_name, "text": stxt, "level": slvl})
                                    elif tag_writer_fn is not None:
                                        try:
                                            tr = tag_writer_fn(
                                                ch_id,
                                                node_name,
                                                text=stxt,
                                                level=slvl,
                                                source="auto",
                                                skip_if_manual=not overwrite_manual_tags,
                                            ) or {}
                                            with self._lock:
                                                if tr.get("skipped"):
                                                    job["skipped_manual_count"] += 1
                                                elif tr.get("ok"):
                                                    job["tagged_count"] += 1
                                        except Exception:
                                            pass
                    except Exception:
                        with self._lock:
                            job["error_count"] += 1
                    with self._lock:
                        job["done"] = idx + 1
                        if ch_id in self._snapshots:
                            self._snapshots[ch_id]["batch_probe"] = dict(job)
                    if unsaved_probes >= flush_every:
                        _flush_batch()
                    if idx + 1 < len(nodes) and gap > 0:
                        if stop_ev.wait(gap):
                            with self._lock:
                                job["stopped"] = True
                            break
            finally:
                _flush_batch()

            with self._lock:
                job["running"] = False
                job["current_node"] = ""
                job["finished_at"] = datetime.now().strftime("%H:%M:%S")
                if ch_id in self._snapshots:
                    self._snapshots[ch_id]["batch_probe"] = dict(job)
            label = self.channels.get(ch_id, {}).get("label", ch_id)
            tail = "（已手动中止）" if job["stopped"] else ""
            self._add_event(
                "info",
                ch_id,
                f"{label}批量 AI 体检结束：完成 {job['done']}/{job['total']} 条{tail}",
            )

        t = threading.Thread(target=_worker, name=f"BatchProbe-{ch_id}", daemon=True)
        t.start()
        return {"ok": True, "batch_probe": dict(job)}

    def stop_channel_batch_probe(self, ch_id: str) -> dict:
        """请求中止指定通道正在进行的批量体检任务。"""
        with self._lock:
            stop_ev = self._batch_probe_stops.get(ch_id)
            job = self._batch_probe_jobs.get(ch_id)
            if stop_ev is not None:
                stop_ev.set()
            if job and job.get("running"):
                job["stopped"] = True
            status_copy = dict(job) if job else self.get_batch_probe_status(ch_id)
        return {"ok": True, "batch_probe": status_copy}

    def manual_switch(self, ch_id: str, node_name: str, lock_new_ip: bool = False) -> dict:
        """人工手动切换节点；若 lock_new_ip=True，则同步把新出口 IP 设为锁定基准。"""
        ch = self.channels[ch_id]
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            was_killed = bool(ch_state.get("killed"))
            if was_killed:
                ch_state["killed"] = False
                ch_state.pop("last_kill_reason", None)
                ch_state.pop("last_kill_ip", None)
                ch_state.pop("last_kill_ip_info", None)
                self._save_state()
        if was_killed or not self._port_check(ch["ctrl_port"]):
            self._respawn(ch_id, node_name)
            self._sleep(0.5)
        info = self._switch_node(ch["ctrl_port"], ch["group"], node_name)
        self._sleep(1.0)
        ip_info = self._get_exit_ip(ch["port"]) or {}
        new_ip = ip_info.get("ip")

        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            lock_mode = ch_state.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
            ch_state["last_node"] = node_name
            if lock_new_ip and new_ip:
                ch_state["locked_ip"] = new_ip
                if ip_info.get("country") or ip_info.get("org") or ip_info.get("isp"):
                    ch_state["last_ip_info"] = ip_info
                if lock_mode == "jp_residential" and (ip_info.get("country") or ip_info.get("org") or ip_info.get("isp")):
                    ok, _why, block_kind = _check_residential_policy(ip_info, ch)
                    # 仅对“名称未命中白名单”记录人工核实放行；国家不符与机房黑名单绝不放行
                    if not ok and block_kind == "not_whitelisted":
                        self._remember_trusted_override_ip(ch_state, new_ip)
            self._save_state()
            self._fail_counts[ch_id] = 0
            ch_state_snapshot = dict(ch_state)

        if new_ip:
            probe_result = {
                "ok": True,
                "channel": ch_id,
                "node": node_name,
                "delay_ms": -1,
                "ip_info": ip_info,
                "ip": str(new_ip),
                "location": ", ".join(
                    x for x in (ip_info.get("city"), ip_info.get("region"), ip_info.get("country")) if x
                ),
                "org": str(ip_info.get("org") or ip_info.get("isp") or ""),
                "isolated": False,
                "assessment": self.assess_node_probe(ch_id, ip_info, ch_state_snapshot),
                "probed_at": datetime.now().strftime("%H:%M:%S"),
            }
            self._record_node_probe(ch_id, node_name, probe_result)

        self._add_event(
            "info",
            ch_id,
            f"人工切换至 {node_name}" + (f"，并锁定新基准 IP：{new_ip}" if lock_new_ip and new_ip else ""),
        )
        if new_ip:
            self._record_ip_history(
                ch_id,
                new_ip,
                ip_info,
                node_name,
                "人工切换节点并锁定" if lock_new_ip else "人工切换节点",
            )
        snap = self.check_channel(ch_id)
        return {"ok": True, "group": info, "snapshot": snap, "new_ip": new_ip}

    def lock_current_ip(self, ch_id: str) -> dict:
        """将当前通道的实际出口 IP 设为新的锁定基准 IP。"""
        ch = self.channels[ch_id]
        ip_info = self._get_exit_ip(ch["port"]) or {}
        cur_ip = ip_info.get("ip")
        if not cur_ip:
            return {"ok": False, "error": f"{ch['label']}当前无法获取出口 IP，无法锁定"}
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            lock_mode = ch_state.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
            ch_state["locked_ip"] = cur_ip
            if ip_info.get("country") or ip_info.get("org"):
                ch_state["last_ip_info"] = ip_info
            if lock_mode == "jp_residential" and (ip_info.get("country") or ip_info.get("org")):
                ok, _why, block_kind = _check_residential_policy(ip_info, ch)
                if not ok and block_kind == "not_whitelisted":
                    self._remember_trusted_override_ip(ch_state, cur_ip)
            self._save_state()
            self._fail_counts[ch_id] = 0
        self._add_event("info", ch_id, f"已人工锁定新基准出口 IP：{cur_ip}")
        snap = self.check_channel(ch_id)
        return {"ok": True, "locked_ip": cur_ip, "snapshot": snap}

    def set_lock_mode(self, ch_id: str, mode: str) -> dict:
        """切换通道的锁定模式（strict_ip 严锁单 IP / jp_residential 动态真家宽锁区）。"""
        if mode not in ("strict_ip", "jp_residential"):
            return {"ok": False, "error": "不支持的锁定模式"}
        ch = self.channels[ch_id]
        if mode == "jp_residential" and not ch.get("trusted_country"):
            return {"ok": False, "error": f"{ch['label']}暂不支持动态真家宽锁区模式"}
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            ch_state["lock_mode"] = mode
            self._save_state()
            self._fail_counts[ch_id] = 0
        mode_cn = "动态真家宽锁区" if mode == "jp_residential" else "严锁单 IP"
        self._add_event("info", ch_id, f"{ch['label']}已切换为【{mode_cn}】模式")
        snap = self.check_channel(ch_id)
        return {"ok": True, "lock_mode": mode, "snapshot": snap}

    def set_kill_switch(self, ch_id: str, enabled: bool) -> dict:
        """开启或关闭通道 IP 漂移自动熔断拉闸保护。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        en = bool(enabled)
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            ch_state["kill_switch"] = en
            self._save_state()
            if ch_id in self._snapshots:
                self._snapshots[ch_id]["kill_switch"] = en
        label = self.channels[ch_id]["label"]
        self._add_event("info", ch_id, f"{label}已{'开启' if en else '关闭'} IP 漂移自动熔断保护")
        return {"ok": True, "kill_switch": en, "snapshot": self._snapshots.get(ch_id, {})}

    def kill_channel(self, ch_id: str) -> dict:
        """立即手动熔断通道，停止该通道代理监听以阻断出口流量。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        try:
            self._invoke_stop_channel(ch_id)
        except Exception as exc:
            return {"ok": False, "error": f"停流失败：{exc}"}
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            ch_state["killed"] = True
            ch_state["last_kill_reason"] = "已手动触发熔断断流"
            ch_state["last_kill_ip"] = ""
            ch_state["last_kill_ip_info"] = {}
            self._save_state()
        label = self.channels[ch_id]["label"]
        self._add_event("alert", ch_id, f"已手动熔断停止 {label}（端口 {self.channels[ch_id]['port']}）")
        snap = self.check_channel(ch_id)
        return {"ok": True, "killed": True, "snapshot": snap}

    def resume_channel(self, ch_id: str, accept_current_ip: bool = False) -> dict:
        """解除通道熔断锁定并重新拉起代理内核；可选认可当前新 IP 并更新锁定基准。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        ch = self.channels[ch_id]
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            ch_state["killed"] = False
            ch_state.pop("last_kill_reason", None)
            ch_state.pop("last_kill_ip", None)
            ch_state.pop("last_kill_ip_info", None)
            last_node = ch_state.get("last_node")
            lock_mode = ch_state.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
            self._fail_counts[ch_id] = 0
            self._save_state()
        ok = self._respawn(ch_id, last_node)
        label = ch["label"]
        if accept_current_ip:
            self._sleep(1.0)
            cur_info = self._get_exit_ip(ch["port"]) or {}
            cur_ip = cur_info.get("ip")
            if cur_ip:
                allow_accept = True
                used_override = False
                if lock_mode == "jp_residential" and (cur_info.get("country") or cur_info.get("org")):
                    allow_accept, _why, block_kind = _check_residential_policy(cur_info, ch)
                    # 仅对“名称未命中白名单”允许人工核实放行；国家不符/机房黑名单坚决拦截
                    if not allow_accept and block_kind == "not_whitelisted":
                        allow_accept = True
                        used_override = True
                if allow_accept:
                    with self._lock:
                        ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
                        ch_state["locked_ip"] = cur_ip
                        if cur_info.get("country") or cur_info.get("org"):
                            ch_state["last_ip_info"] = cur_info
                        if used_override:
                            self._remember_trusted_override_ip(ch_state, cur_ip)
                        self._save_state()
                    reason_tag = "解除熔断并人工核实采用当前 IP" if used_override else "解除熔断并采用当前 IP"
                    self._record_ip_history(ch_id, cur_ip, cur_info, last_node or "", reason_tag)
                    self._add_event("info", ch_id, f"已解除 {label} 熔断锁定并采用当前出口 IP：{cur_ip}")
                else:
                    self._add_event("warning", ch_id, f"{label}当前出口 {cur_ip} 命中安全拦截（国家不符或机房黑名单），未覆盖锁定基准")
            else:
                self._add_event("info", ch_id, f"已解除 {label} 熔断锁定并尝试恢复运行（暂未探测到当前 IP）")
        else:
            self._add_event("info", ch_id, f"已解除 {label} 熔断锁定并尝试恢复运行")
        snap = self.check_channel(ch_id)
        if not ok and not snap.get("listening"):
            return {"ok": False, "error": f"{label}恢复拉起失败，请检查节点配置", "snapshot": snap}
        return {"ok": True, "killed": False, "snapshot": snap}

    def set_account_note(self, acc_id: str, note: str) -> dict:
        """保存或清空账号的手动风控/备忘备注（最长 120 字）。"""
        if acc_id not in self._chrome_account_ids():
            return {"ok": False, "error": "该对象不支持手动备注"}
        cleaned = (note or "").strip()[:120]
        with self._lock:
            notes = self._persistent.setdefault("account_notes", {})
            notes[acc_id] = cleaned
            self._save_state()
        return {"ok": True, "account_notes": dict(notes)}

    def _build_timers_snapshot(self, now: Optional[datetime] = None) -> tuple[dict[str, list[dict]], int]:
        ref_now = now or datetime.now()
        out: dict[str, list[dict]] = {}
        due_total = 0
        with self._lock:
            raw_map = self._persistent.get("account_timers") or {}
            items_copy = {str(k): [dict(t) for t in (v or []) if isinstance(t, dict)] for k, v in raw_map.items()}
        for aid, items in items_copy.items():
            enriched: list[dict] = []
            for t in items:
                target_at = str(t.get("target_at") or "").strip()
                rem = format_timer_remaining(target_at, now=ref_now)
                if rem["expired"]:
                    due_total += 1
                enriched.append({
                    "id": str(t.get("id") or ""),
                    "label": str(t.get("label") or ""),
                    "target_at": target_at,
                    "created_at": str(t.get("created_at") or ""),
                    **rem,
                })
            enriched.sort(key=lambda x: x["target_at"])
            if enriched:
                out[aid] = enriched
        return out, due_total

    def _resolve_target_at(
        self,
        target_at: str = "",
        offset_days: float | None = None,
        offset_hours: float | None = None,
    ) -> Optional[str]:
        if target_at and str(target_at).strip():
            dt = _parse_timer_target(target_at)
            return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None
        delta_sec = 0.0
        has_offset = False
        if offset_days is not None and str(offset_days).strip() != "":
            delta_sec += float(offset_days) * 86400.0
            has_offset = True
        if offset_hours is not None and str(offset_hours).strip() != "":
            delta_sec += float(offset_hours) * 3600.0
            has_offset = True
        if has_offset and delta_sec > 0:
            return (datetime.now() + timedelta(seconds=delta_sec)).strftime("%Y-%m-%d %H:%M:%S")
        return None

    def add_account_timer(
        self,
        acc_id: str,
        label: str,
        target_at: str = "",
        offset_days: float | None = None,
        offset_hours: float | None = None,
    ) -> dict:
        """为指定账号/页面添加一条持久化倒计时提醒。"""
        if acc_id not in self._all_account_ids():
            return {"ok": False, "error": "未知账号或页面"}
        cleaned_label = str(label or "").strip()[:60]
        if not cleaned_label:
            return {"ok": False, "error": "请填写倒计时提醒事项"}
        try:
            resolved_target = self._resolve_target_at(target_at, offset_days, offset_hours)
        except (TypeError, ValueError):
            return {"ok": False, "error": "倒计时时间偏移参数无效"}
        if not resolved_target:
            return {"ok": False, "error": "请填写有效的目标日期时间或天数"}
        timer_item = {
            "id": "tm_" + uuid.uuid4().hex[:8],
            "label": cleaned_label,
            "target_at": resolved_target,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            timers_map = self._persistent.setdefault("account_timers", {})
            timers_map.setdefault(acc_id, []).append(timer_item)
            self._save_state()
        timers_snap, due_count = self._build_timers_snapshot()
        return {
            "ok": True,
            "timer": timer_item,
            "account_timers": timers_snap,
            "due_timer_count": due_count,
        }

    def update_account_timer(self, acc_id: str, timer_id: str, label: str, target_at: str) -> dict:
        """编辑已有的账号倒计时提醒。"""
        if acc_id not in self._all_account_ids():
            return {"ok": False, "error": "未知账号或页面"}
        cleaned_label = str(label or "").strip()[:60]
        if not cleaned_label:
            return {"ok": False, "error": "请填写倒计时提醒事项"}
        resolved_target = self._resolve_target_at(target_at)
        if not resolved_target:
            return {"ok": False, "error": "目标日期时间格式无效"}
        found = False
        with self._lock:
            items = (self._persistent.get("account_timers") or {}).get(acc_id) or []
            for item in items:
                if str(item.get("id")) == str(timer_id):
                    item["label"] = cleaned_label
                    item["target_at"] = resolved_target
                    found = True
                    break
            if found:
                self._save_state()
        if not found:
            return {"ok": False, "error": "未找到对应倒计时记录"}
        timers_snap, due_count = self._build_timers_snapshot()
        return {"ok": True, "account_timers": timers_snap, "due_timer_count": due_count}

    def delete_account_timer(self, acc_id: str, timer_id: str) -> dict:
        """删除（或标记完成）一条账号倒计时提醒。"""
        if acc_id not in self._all_account_ids():
            return {"ok": False, "error": "未知账号或页面"}
        removed = False
        with self._lock:
            timers_map = self._persistent.setdefault("account_timers", {})
            items = timers_map.get(acc_id) or []
            kept = [item for item in items if str(item.get("id")) != str(timer_id)]
            if len(kept) != len(items):
                removed = True
                if kept:
                    timers_map[acc_id] = kept
                else:
                    timers_map.pop(acc_id, None)
                self._save_state()
        if not removed:
            return {"ok": False, "error": "未找到对应倒计时记录"}
        timers_snap, due_count = self._build_timers_snapshot()
        return {"ok": True, "account_timers": timers_snap, "due_timer_count": due_count}

    def get_snapshot(self) -> dict:
        with self._lock:
            channels_copy = {k: dict(v) for k, v in self._snapshots.items()}
            events_copy = list(self._events)
            checked_at = self._last_checked_at
            ip_history_copy = list(self._persistent.get("ip_history", []))
            notes_copy = dict(self._persistent.get("account_notes", {}))
        timers_snap, due_count = self._build_timers_snapshot()

        overall = "ok"
        alerts = []
        for cid, ch in self.channels.items():
            c = channels_copy.get(cid, {})
            if not ch.get("managed"):
                if c.get("status") == "warning" and overall == "ok":
                    overall = "warning"
                continue
            c["batch_probe"] = self.get_batch_probe_status(cid)
            st = c.get("status", "unknown")
            if st in ("alert", "ip_drift"):
                overall = "alert"
                alerts.append({"channel": cid, "level": "alert", "message": c.get("message", "")})
            elif st == "warning":
                if overall != "alert":
                    overall = "warning"
                alerts.append({"channel": cid, "level": "warning", "message": c.get("message", "")})

        return {
            "overall": overall,
            "alerts": alerts,
            "channels": channels_copy,
            "events": events_copy,
            "ip_history": ip_history_copy,
            "account_notes": notes_copy,
            "account_timers": timers_snap,
            "due_timer_count": due_count,
            "last_checked_at": checked_at,
        }

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.run_once()
                except Exception as exc:
                    self._log(f"巡检轮次异常：{exc}")
                self._stop_event.wait(CHECK_INTERVAL_SEC)

        self._thread = threading.Thread(target=_loop, name="GuardLoop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def reload_from_config(self) -> None:
        """从最新原地更新的 CHANNELS / ACCOUNTS 同步守卫快照并异步探测新通道。"""
        has_new_managed = False
        cfg_nodes_map = {
            cid: clash_client.list_nodes_from_config(ch.get("config_path"), ch.get("group", ""))
            for cid, ch in self.channels.items()
            if ch.get("managed")
        }
        default_bp = {
            "running": False,
            "done": 0,
            "total": 0,
            "current_node": "",
            "stopped": False,
            "auto_tag": False,
            "tagged_count": 0,
            "skipped_manual_count": 0,
            "error_count": 0,
            "started_at": "",
            "finished_at": "",
        }
        with self._lock:
            stale_cids = [cid for cid in list(self._snapshots) if cid not in self.channels]
            for cid in stale_cids:
                self._snapshots.pop(cid, None)
                self._fail_counts.pop(cid, None)

            channels_state = self._persistent.setdefault("channels", {})
            for cid, ch in self.channels.items():
                if not ch.get("managed"):
                    snap = self._snapshots.get(cid)
                    if snap is None:
                        self._snapshots[cid] = {
                            "id": cid,
                            "label": ch["label"],
                            "region": ch["region"],
                            "port": ch["port"],
                            "managed": False,
                            "listening": False,
                            "status": "unknown",
                            "message": "等待首轮检测",
                        }
                    else:
                        snap["label"] = ch["label"]
                        snap["region"] = ch["region"]
                        snap["port"] = ch["port"]
                        snap["managed"] = False
                else:
                    saved = channels_state.setdefault(
                        cid,
                        {
                            "locked_ip": ch.get("default_locked_ip") or None,
                            "lock_mode": ch.get("default_lock_mode", "strict_ip"),
                            "last_node": None,
                            "last_ip_info": {},
                        },
                    )
                    lock_mode = saved.get("lock_mode") or ch.get("default_lock_mode", "strict_ip")
                    snap = self._snapshots.get(cid)
                    if snap is None:
                        has_new_managed = True
                        self._fail_counts[cid] = 0
                        bp_job = self._batch_probe_jobs.get(cid)
                        self._snapshots[cid] = {
                            "id": cid,
                            "label": ch["label"],
                            "region": ch["region"],
                            "port": ch["port"],
                            "ctrl_port": ch["ctrl_port"],
                            "group": ch["group"],
                            "managed": True,
                            "listening": False,
                            "current_node": saved.get("last_node") or "",
                            "nodes": list(cfg_nodes_map.get(cid) or []),
                            "node_probes": {
                                k: dict(v) for k, v in (self._node_probe_cache.get(cid) or {}).items()
                            },
                            "batch_probe": dict(bp_job) if bp_job else dict(default_bp),
                            "delay_ms": -1,
                            "actual_ip": None,
                            "ip_info": saved.get("last_ip_info") or {},
                            "locked_ip": saved.get("locked_ip") or ch.get("default_locked_ip"),
                            "lock_mode": lock_mode,
                            "lock_mode_label": "动态真家宽锁区" if lock_mode == "jp_residential" else "严锁单 IP",
                            "supports_residential_mode": bool(ch.get("trusted_country")),
                            "ip_matched": None,
                            "fail_count": 0,
                            "status": "unknown",
                            "message": "等待首轮检测",
                            "updated_at": None,
                        }
                    else:
                        snap["label"] = ch["label"]
                        snap["region"] = ch["region"]
                        snap["port"] = ch["port"]
                        snap["ctrl_port"] = ch["ctrl_port"]
                        snap["group"] = ch["group"]
                        snap["managed"] = True
                        snap["supports_residential_mode"] = bool(ch.get("trusted_country"))
                        snap["kill_switch"] = bool(saved.get("kill_switch", False))
                        snap["killed"] = bool(saved.get("killed", False))
                        if cfg_nodes_map.get(cid) and (snap.get("killed") or not snap.get("listening")):
                            snap["nodes"] = list(cfg_nodes_map[cid])
                        self._fail_counts.setdefault(cid, 0)

            notes = self._persistent.setdefault("account_notes", {})
            for aid in self._chrome_account_ids():
                notes.setdefault(aid, "")
            self._save_state()

        if has_new_managed:
            threading.Thread(target=self.run_once, daemon=True).start()
