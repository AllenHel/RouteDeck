# -*- coding: utf-8 -*-
"""方案 A 养号安全守卫核心逻辑（严锁出口 IP、仅同出口线路互备、绝不偷换新 IP）。"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from . import clash_client
from .config import (
    ACCOUNTS,
    CHANNELS,
    CHECK_INTERVAL_SEC,
    MAX_FAILS_BEFORE_RESCUE,
    MIHOMO_EXE,
    RUNTIME_DIR,
    STATE_FILE,
    append_log,
)


def normalize_node_family(node_name: str) -> str:
    """剥离线路前缀（如【8x】透传专线|）与尾部修饰，提取家宽基础家族名。"""
    s = (node_name or "").strip()
    s = re.sub(r"^【[^】]+】[^|]*\|", "", s)
    s = re.sub(r"\|(优秀|不可直连|稳定|备用|推荐|直连)$", "", s)
    return s.strip()


def is_trusted_residential(ip_info: dict, ch_cfg: dict) -> tuple[bool, str]:
    """校验出口 IP 是否满足可信真家宽锁区条件（国家匹配 + 非机房黑名单 + 家宽运营商白名单）。"""
    country = (ip_info.get("country") or "").strip().upper()
    org = (ip_info.get("org") or "").strip()
    trusted_country = (ch_cfg.get("trusted_country") or "").strip().upper()

    if trusted_country and country != trusted_country:
        return False, f"归属国家异常（当前为 {country or '未知'}，非 {trusted_country}）"
    if not org:
        return False, "缺少运营商信息，保守按异常处理"

    org_low = org.lower()
    for blk in ch_cfg.get("blocked_isp_keywords") or ():
        if blk in org_low:
            return False, f"命中非家宽机房/云商黑名单（{org}）"
    for ok_kw in ch_cfg.get("trusted_isp_keywords") or ():
        if ok_kw in org_low:
            return True, f"真家宽白名单验证通过（{org}）"
    return False, f"运营商不在真家宽白名单内（{org}）"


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


def is_port_listening(port: int, timeout: float = 0.5) -> bool:
    """毫秒级检测本机 TCP 端口是否正在监听。"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def default_respawn_mihomo(ch_id: str, last_node: Optional[str] = None) -> bool:
    """脱离父进程静默拉起指定区域的 Mihomo 代理引擎，并尽量恢复原节点。"""
    ch = CHANNELS[ch_id]
    cfg_path: Path = ch["config_path"]
    runtime_dir: Path = ch["runtime_dir"]
    if not MIHOMO_EXE.exists() or not cfg_path.exists():
        append_log(f"{ch['label']}拉起失败：缺少引擎或配置文件")
        return False
    clash_client.ensure_mihomo_config_file_stability(cfg_path)
    popen_kwargs: dict = {
        "cwd": str(runtime_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(
            [str(MIHOMO_EXE), "-d", str(runtime_dir), "-f", str(cfg_path)],
            **popen_kwargs,
        )
    except Exception as exc:
        append_log(f"{ch['label']}进程启动失败：{exc}")
        return False

    for _ in range(10):
        if is_port_listening(ch["port"]) and is_port_listening(ch["ctrl_port"]):
            break
        time.sleep(0.3)

    if last_node and is_port_listening(ch["ctrl_port"]):
        try:
            clash_client.switch_node(ch["ctrl_port"], ch["group"], last_node)
        except Exception:
            pass
    return is_port_listening(ch["port"])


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
        self._events: list[dict] = []
        self._last_checked_at: Optional[str] = None
        self._init_default_snapshots()

    def _chrome_account_ids(self) -> list[str]:
        return [a["id"] for a in self.accounts if a.get("kind") == "chrome"]

    def _channel_accounts_label(self, ch_id: str) -> str:
        names = [a["name"] for a in self.accounts if a.get("channel") == ch_id]
        if names:
            return " / ".join(names)
        return self.channels.get(ch_id, {}).get("label", ch_id)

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
                    "nodes": [],
                    "delay_ms": -1,
                    "actual_ip": None,
                    "ip_info": saved.get("last_ip_info") or {},
                    "locked_ip": saved.get("locked_ip") or ch.get("default_locked_ip"),
                    "lock_mode": lock_mode,
                    "lock_mode_label": "动态真家宽锁区" if lock_mode == "jp_residential" else "严锁单 IP",
                    "supports_residential_mode": bool(ch.get("trusted_country")),
                    "kill_switch": bool(saved.get("kill_switch", False)),
                    "killed": bool(saved.get("killed", False)),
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
        from . import config_manager

        return bool(config_manager.stop_channel_mihomo(ch_id, cfg_path))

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
                "nodes": [],
                "delay_ms": -1,
                "actual_ip": None,
                "ip_info": ch_state.get("last_ip_info") or {},
                "locked_ip": locked_ip,
                "lock_mode": lock_mode,
                "lock_mode_label": lock_mode_label,
                "supports_residential_mode": bool(ch.get("trusted_country")),
                "kill_switch": kill_switch,
                "killed": True,
                "ip_matched": False,
                "fail_count": self._fail_counts.get(ch_id, 0),
                "status": "alert",
                "message": f"{label}已触发熔断断流，核实安全后请在总控台点击「恢复通道」。",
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
                    "nodes": [],
                    "delay_ms": -1,
                    "actual_ip": None,
                    "ip_info": {},
                    "locked_ip": locked_ip,
                    "lock_mode": lock_mode,
                    "lock_mode_label": lock_mode_label,
                    "supports_residential_mode": bool(ch.get("trusted_country")),
                    "kill_switch": kill_switch,
                    "killed": False,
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
                if actual_ip == locked_ip and not ip_info.get("country"):
                    trusted, reason = True, "保持原已验证真家宽 IP"
                else:
                    trusted, reason = is_trusted_residential(ip_info, ch)
                if trusted:
                    ip_matched = True
                    old_ip = locked_ip
                    if actual_ip != old_ip:
                        locked_ip = actual_ip
                        with self._lock:
                            ch_state["locked_ip"] = actual_ip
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
            "delay_ms": delay_ms,
            "actual_ip": actual_ip,
            "ip_info": ip_info,
            "locked_ip": locked_ip,
            "lock_mode": lock_mode,
            "lock_mode_label": lock_mode_label,
            "supports_residential_mode": bool(ch.get("trusted_country")),
            "kill_switch": kill_switch,
            "killed": killed_now,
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

    def manual_switch(self, ch_id: str, node_name: str, lock_new_ip: bool = False) -> dict:
        """人工手动切换节点；若 lock_new_ip=True，则同步把新出口 IP 设为锁定基准。"""
        ch = self.channels[ch_id]
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            was_killed = bool(ch_state.get("killed"))
            if was_killed:
                ch_state["killed"] = False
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
            ch_state["last_node"] = node_name
            if lock_new_ip and new_ip:
                ch_state["locked_ip"] = new_ip
                ch_state["last_ip_info"] = ip_info
            self._save_state()
            self._fail_counts[ch_id] = 0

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
            ch_state["locked_ip"] = cur_ip
            ch_state["last_ip_info"] = ip_info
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
            self._save_state()
        label = self.channels[ch_id]["label"]
        self._add_event("alert", ch_id, f"已手动熔断停止 {label}（端口 {self.channels[ch_id]['port']}）")
        snap = self.check_channel(ch_id)
        return {"ok": True, "killed": True, "snapshot": snap}

    def resume_channel(self, ch_id: str) -> dict:
        """解除通道熔断锁定并重新拉起代理内核。"""
        if ch_id not in self.channels or not self.channels[ch_id].get("managed"):
            return {"ok": False, "error": "未知或不可控通道"}
        with self._lock:
            ch_state = self._persistent.setdefault("channels", {}).setdefault(ch_id, {})
            ch_state["killed"] = False
            last_node = ch_state.get("last_node")
            self._fail_counts[ch_id] = 0
            self._save_state()
        ok = self._respawn(ch_id, last_node)
        label = self.channels[ch_id]["label"]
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

    def get_snapshot(self) -> dict:
        with self._lock:
            channels_copy = {k: dict(v) for k, v in self._snapshots.items()}
            events_copy = list(self._events)
            checked_at = self._last_checked_at
            ip_history_copy = list(self._persistent.get("ip_history", []))
            notes_copy = dict(self._persistent.get("account_notes", {}))

        overall = "ok"
        alerts = []
        for cid, ch in self.channels.items():
            c = channels_copy.get(cid, {})
            if not ch.get("managed"):
                if c.get("status") == "warning" and overall == "ok":
                    overall = "warning"
                continue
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
                            "nodes": [],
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
                        self._fail_counts.setdefault(cid, 0)

            notes = self._persistent.setdefault("account_notes", {})
            for aid in self._chrome_account_ids():
                notes.setdefault(aid, "")
            self._save_state()

        if has_new_managed:
            threading.Thread(target=self.run_once, daemon=True).start()
