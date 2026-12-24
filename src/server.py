# -*- coding: utf-8 -*-
"""RouteDeck 一体化总控面板与 API 服务（仅监听本机回环地址）。"""

import http.server
import json
import sys
import threading
import urllib.parse

from . import clash_client, config, config_manager, taskbar_helper, updater, window_manager
from .config import (
    APP_NAME,
    APP_VERSION,
    CHANNELS,
    IS_MACOS,
    IS_WINDOWS,
    PANEL_HOST,
    PANEL_PORT,
    PLATFORM_NAME,
    RUNTIME_DIR,
    STATIC_DIR,
    append_log,
)
from .core.single_instance import acquire_single_instance_lock
from .guard_engine import GuardEngine
from .platform.dock_launcher import show_or_launch_dock


BLOCKED_ANTHROPIC_UA_TOKENS: tuple[str, ...] = (
    "claudebot",
    "claude-web",
    "claude-user",
    "claude-searchbot",
    "anthropic-ai",
    "claude-code",
)

ROBOTS_TXT_BODY = (
    "User-agent: ClaudeBot\nDisallow: /\n\n"
    "User-agent: Claude-Web\nDisallow: /\n\n"
    "User-agent: Claude-User\nDisallow: /\n\n"
    "User-agent: Claude-SearchBot\nDisallow: /\n\n"
    "User-agent: anthropic-ai\nDisallow: /\n"
)


def make_handler(engine: GuardEngine):
    class ControlHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _drain_unread_body(self) -> None:
            """在返回 JSON 前排空小体积未读请求体，避免 Windows 下直接关连接触发 TCP RST。"""
            if getattr(self, "_body_consumed", False):
                return
            self._body_consumed = True
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                return
            if 0 < length <= 65536:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass

        def _send_json(self, obj: dict, code: int = 200) -> None:
            self._drain_unread_body()
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html_text: str) -> None:
            body = html_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _verify_local_request(self, is_write: bool = False) -> str | None:
            """校验 Anthropic UA 封禁、本地 Host（防 DNS rebinding）与写操作跨站 Origin/Referer。"""
            ua_low = str(self.headers.get("User-Agent") or "").strip().lower()
            if ua_low and any(tok in ua_low for tok in BLOCKED_ANTHROPIC_UA_TOKENS):
                return "依据本仓库 MITNC-1.0 协议，已拦截 Anthropic / Claude 客户端访问"
            allowed_hosts = {"127.0.0.1", "localhost", "::1"}
            host_hdr = str(self.headers.get("Host") or "").strip()
            if host_hdr:
                parsed_host = urllib.parse.urlparse(f"http://{host_hdr}").hostname or ""
                if parsed_host.lower() not in allowed_hosts:
                    return "已拦截非本地 Host 访问请求"
            if is_write:
                for hdr_name in ("Origin", "Referer"):
                    val = str(self.headers.get(hdr_name) or "").strip()
                    if not val:
                        continue
                    parsed = urllib.parse.urlparse(val)
                    hname = (parsed.hostname or "").lower()
                    if hname not in allowed_hosts:
                        return "已拦截跨站非法写请求"
            return None

        def _read_body(self) -> dict:
            self._body_consumed = True
            length = int(self.headers.get("Content-Length", 0))
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _build_full_status(self) -> dict:
            snap = engine.get_snapshot()
            snap["app_name"] = APP_NAME
            snap["version"] = APP_VERSION
            snap["update_info"] = updater.get_cached_update_info()
            snap["platform"] = PLATFORM_NAME
            snap["capabilities"] = {
                "taskbar_grouping": IS_WINDOWS,
                "floating_dock": IS_WINDOWS,
                "macos_menubar": IS_MACOS,
            }
            snap["using_example_config"] = config.USING_EXAMPLE_CONFIG
            snap["config_error"] = config.CONFIG_ERROR
            for cid, ch_snap in (snap.get("channels") or {}).items():
                meta = config_manager.get_sanitized_channel_config(cid)
                if meta:
                    ch_snap.setdefault("source_type", meta.get("source_type"))
                    if "profile_file" in meta:
                        ch_snap["profile_file"] = meta["profile_file"]
                    if "rule" in meta:
                        ch_snap["rule"] = meta["rule"]
                    if "manual_proxy_summary" in meta:
                        ch_snap["manual_proxy_summary"] = meta["manual_proxy_summary"]
                    if "node_tags" in meta:
                        ch_snap["node_tags"] = meta["node_tags"]
            snap["accounts"] = window_manager.get_accounts_status()
            snap["health_checks"] = window_manager.run_health_check()
            return snap

        def do_GET(self):
            sec_err = self._verify_local_request(is_write=False)
            if sec_err:
                return self._send_json({"ok": False, "error": sec_err}, 403)
            parsed_url = urllib.parse.urlparse(self.path)
            path = parsed_url.path
            qs = urllib.parse.parse_qs(parsed_url.query)
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
            try:
                if path in ("/", "/index.html"):
                    index_file = STATIC_DIR / "index.html"
                    self._send_html(index_file.read_text(encoding="utf-8"))
                elif path == "/robots.txt":
                    body = ROBOTS_TXT_BODY.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/health":
                    self._send_json({"ok": True, "service": APP_NAME})
                elif path == "/api/status":
                    self._send_json(self._build_full_status())
                elif path == "/api/config/options":
                    self._send_json(config_manager.get_config_options())
                elif path == "/api/apps/scan":
                    res = config_manager.scan_desktop_apps()
                    self._send_json(res, 200 if res.get("ok") else 500)
                elif path == "/api/subscriptions":
                    res = config_manager.list_all_subscriptions()
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/proxies":
                    sub_ref = (qs.get("sub_ref") or [""])[0]
                    q_txt = (qs.get("q") or [""])[0]
                    proto = (qs.get("proto") or [""])[0]
                    res = config_manager.list_subscription_proxies(sub_ref, query=q_txt, proto=proto)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "channels" and parts[3] == "clash-settings":
                    res = config_manager.get_channel_clash_settings(parts[2])
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "channels" and parts[3] == "yaml":
                    res = config_manager.get_channel_raw_yaml(parts[2])
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/active-window":
                    self._send_json(window_manager.get_foreground_account())
                elif path.startswith("/api/channel/") and path.endswith("/nodes"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"error": "未知或不可控通道"}, 404)
                    ch = CHANNELS[ch_id]
                    try:
                        info = clash_client.get_group_info(ch["ctrl_port"], ch["group"])
                        if info.get("all"):
                            return self._send_json({"ok": True, **info})
                    except Exception:
                        pass
                    fallback = clash_client.list_nodes_from_config(ch.get("config_path"), ch.get("group", ""))
                    cur = ((engine.get_snapshot().get("channels") or {}).get(ch_id) or {}).get("current_node") or ""
                    self._send_json({"ok": True, "current": cur, "all": fallback, "from_config": True})
                else:
                    self._send_json({"error": "接口不存在"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def do_POST(self):
            sec_err = self._verify_local_request(is_write=True)
            if sec_err:
                return self._send_json({"ok": False, "error": sec_err}, 403)
            path = urllib.parse.urlparse(self.path).path
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
            try:
                if path == "/api/check-now":
                    engine.run_once()
                    self._send_json({"ok": True, **self._build_full_status()})
                elif path == "/api/sync-subscription":
                    res = clash_client.sync_from_clash_verge()
                    if res.get("ok"):
                        engine.run_once()
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/remote":
                    body = self._read_body()
                    res = config_manager.create_remote_subscription(body)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/refresh":
                    body = self._read_body()
                    res = config_manager.refresh_subscription(str(body.get("sub_ref") or ""))
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/preview":
                    body = self._read_body()
                    res = config_manager.preview_subscription_nodes(
                        profile_file=body.get("sub_ref") or body.get("profile_file"),
                        include_all=body.get("include_all") or [],
                        include_any=body.get("include_any") or [],
                        exclude_any=body.get("exclude_any") or [],
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/probe-node":
                    body = self._read_body()
                    res = config_manager.probe_subscription_proxy(
                        sub_ref=str(body.get("sub_ref") or ""),
                        node_name=str(body.get("name") or ""),
                        include_ai=bool(body.get("include_ai", True)),
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/subscriptions/delay":
                    body = self._read_body()
                    names = body.get("names")
                    if names is not None and not isinstance(names, list):
                        return self._send_json({"ok": False, "error": "names 参数无效"}, 400)
                    res = config_manager.test_subscription_proxies_delay(
                        sub_ref=str(body.get("sub_ref") or ""),
                        node_names=names,
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/proxy/parse":
                    body = self._read_body()
                    try:
                        parsed = config_manager.parse_proxy_uri(str(body.get("uri") or ""))
                        self._send_json({"ok": True, "proxy": parsed})
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 400)
                elif path == "/api/channels":
                    body = self._read_body()
                    res = config_manager.create_channel(body, engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "channels" and parts[3] == "apply-proxies":
                    body = self._read_body()
                    res = config_manager.apply_subscription_proxies_to_channel(
                        parts[2],
                        sub_ref=str(body.get("sub_ref") or ""),
                        selected_names=body.get("selected_names") or [],
                        replace=bool(body.get("replace", False)),
                        engine=engine,
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/accounts":
                    body = self._read_body()
                    res = config_manager.create_account(body, engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/apps/resolve":
                    body = self._read_body()
                    res = config_manager.resolve_desktop_app_path(str(body.get("path") or ""))
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/delay"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"error": "未知通道"}, 404)
                    ch = CHANNELS[ch_id]
                    delays = clash_client.test_all_delays(
                        ch["ctrl_port"], ch["group"], delay_url=ch.get("delay_test_url")
                    )
                    self._send_json({"ok": True, "delays": delays})
                elif path.startswith("/api/channel/") and path.endswith("/probe-node"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"ok": False, "error": "未知或不可控通道"}, 404)
                    body = self._read_body()
                    node_name = str(body.get("name") or "").strip()
                    force_iso = bool(body.get("force_isolated", False))
                    include_ai = bool(body.get("include_ai", False))
                    if not node_name:
                        return self._send_json({"ok": False, "error": "缺少节点名称"}, 400)
                    res = engine.probe_node(
                        ch_id, node_name, force_isolated=force_iso, include_ai=include_ai
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/batch-probe/stop"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"ok": False, "error": "未知或不可控通道"}, 404)
                    res = engine.stop_channel_batch_probe(ch_id)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/batch-probe"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"ok": False, "error": "未知或不可控通道"}, 404)
                    body = self._read_body()
                    auto_tag = bool(body.get("auto_tag", True))
                    overwrite_manual = bool(body.get("overwrite_manual_tags", False))
                    res = engine.start_channel_batch_probe(
                        ch_id,
                        include_ai=True,
                        auto_tag=auto_tag,
                        overwrite_manual_tags=overwrite_manual,
                        interval_sec=1.5,
                        tag_writer_fn=lambda cid, n, text, level, source="auto", skip_if_manual=True: config_manager.set_channel_node_tag(
                            cid,
                            n,
                            text=text,
                            level=level,
                            source=source,
                            skip_if_manual=skip_if_manual,
                            engine=engine,
                        ),
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/switch"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"error": "未知通道"}, 404)
                    body = self._read_body()
                    node_name = body.get("name")
                    lock_new = bool(body.get("lock_ip", False))
                    if not node_name:
                        return self._send_json({"error": "缺少节点名称"}, 400)
                    res = engine.manual_switch(ch_id, node_name, lock_new_ip=lock_new)
                    self._send_json(res)
                elif path.startswith("/api/channel/") and path.endswith("/remove-node"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"ok": False, "error": "未知或不可控通道"}, 404)
                    body = self._read_body()
                    node_name = str(body.get("name") or "").strip()
                    res = config_manager.remove_channel_node(ch_id, node_name, engine=engine)
                    if res.get("ok"):
                        ch_snap = (engine.get_snapshot().get("channels") or {}).get(ch_id) or {}
                        if ch_snap.get("listening") and not ch_snap.get("killed"):
                            try:
                                engine.check_channel(ch_id)
                            except Exception:
                                pass
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/node-tag"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    body = self._read_body()
                    res = config_manager.set_channel_node_tag(
                        ch_id,
                        body.get("name") or "",
                        text=body.get("text") or "",
                        level=body.get("level") or "info",
                        engine=engine,
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/lock-ip"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"error": "未知通道"}, 404)
                    res = engine.lock_current_ip(ch_id)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/lock-mode"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS or not CHANNELS[ch_id].get("managed"):
                        return self._send_json({"error": "未知通道"}, 404)
                    body = self._read_body()
                    mode = body.get("mode") or ""
                    res = engine.set_lock_mode(ch_id, mode)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/kill-switch"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    body = self._read_body()
                    res = engine.set_kill_switch(ch_id, bool(body.get("enabled", False)))
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/kill"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    res = engine.kill_channel(ch_id)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/resume"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    body = self._read_body()
                    accept_cur = bool(body.get("accept_current_ip", False))
                    res = engine.resume_channel(ch_id, accept_current_ip=accept_cur)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/channel/") and path.endswith("/close-windows"):
                    ch_id = urllib.parse.unquote(path.split("/")[3])
                    if ch_id not in CHANNELS:
                        return self._send_json({"ok": False, "error": "未知通道"}, 404)
                    body = self._read_body()
                    inc_apps = bool(body.get("include_apps", False))
                    acc_ids = body.get("account_ids")
                    if acc_ids is not None and not isinstance(acc_ids, list):
                        return self._send_json({"ok": False, "error": "account_ids 参数无效"}, 400)
                    res = window_manager.close_channel_windows(
                        ch_id, include_apps=inc_apps, account_ids=acc_ids
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path.startswith("/api/window/") and path.endswith("/open"):
                    acc_id = path.split("/")[3]
                    snap = engine.get_snapshot()
                    res = window_manager.launch_or_focus(acc_id, snap.get("channels"))
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/windows/separate":
                    res = window_manager.separate_account_windows()
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/windows/sync-taskbar":
                    res = window_manager.sync_taskbar_groups(force=True)
                    self._send_json(res, 200 if res.get("ok") else 500)
                elif path.startswith("/api/account/") and path.endswith("/note"):
                    acc_id = urllib.parse.unquote(path.split("/")[3])
                    body = self._read_body()
                    res = engine.set_account_note(acc_id, str(body.get("note") or ""))
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "account" and parts[3] == "timers":
                    acc_id = parts[2]
                    body = self._read_body()
                    res = engine.add_account_timer(
                        acc_id,
                        label=str(body.get("label") or ""),
                        target_at=str(body.get("target_at") or ""),
                        offset_days=body.get("offset_days"),
                        offset_hours=body.get("offset_hours"),
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif path == "/api/dock/show":
                    res = show_or_launch_dock()
                    self._send_json(res, 200 if res.get("ok") else 500)
                elif path == "/api/update/check":
                    res = updater.check_for_updates(force=True)
                    self._send_json({"ok": True, **res})
                else:
                    self._send_json({"error": "接口不存在"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def do_PUT(self):
            sec_err = self._verify_local_request(is_write=True)
            if sec_err:
                return self._send_json({"ok": False, "error": sec_err}, 403)
            path = urllib.parse.urlparse(self.path).path
            try:
                parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "subscriptions" and parts[2] == "remote":
                    body = self._read_body()
                    res = config_manager.update_remote_subscription(
                        parts[3], body, fetch_now=bool(body.get("fetch_now", False))
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "channels" and parts[3] == "clash-settings":
                    body = self._read_body()
                    res = config_manager.update_channel_clash_settings(parts[2], body, engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "channels" and parts[3] == "yaml":
                    body = self._read_body()
                    res = config_manager.save_channel_raw_yaml(
                        parts[2], str(body.get("yaml_text") or ""), engine=engine
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 3 and parts[0] == "api" and parts[1] == "channels":
                    body = self._read_body()
                    res = config_manager.update_channel(parts[2], body, engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
                    body = self._read_body()
                    res = config_manager.update_account(parts[2], body, engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 5 and parts[0] == "api" and parts[1] == "account" and parts[3] == "timers":
                    body = self._read_body()
                    res = engine.update_account_timer(
                        parts[2],
                        parts[4],
                        label=str(body.get("label") or ""),
                        target_at=str(body.get("target_at") or ""),
                    )
                    self._send_json(res, 200 if res.get("ok") else 400)
                else:
                    self._send_json({"error": "接口不存在"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def do_DELETE(self):
            sec_err = self._verify_local_request(is_write=True)
            if sec_err:
                return self._send_json({"ok": False, "error": sec_err}, 403)
            path = urllib.parse.urlparse(self.path).path
            try:
                parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "subscriptions" and parts[2] == "remote":
                    res = config_manager.delete_remote_subscription(parts[3])
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 3 and parts[0] == "api" and parts[1] == "channels":
                    res = config_manager.delete_channel(parts[2], engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
                    res = config_manager.delete_account(parts[2], engine=engine)
                    self._send_json(res, 200 if res.get("ok") else 400)
                elif len(parts) == 5 and parts[0] == "api" and parts[1] == "account" and parts[3] == "timers":
                    res = engine.delete_account_timer(parts[2], parts[4])
                    self._send_json(res, 200 if res.get("ok") else 400)
                else:
                    self._send_json({"error": "接口不存在"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

    return ControlHandler


def main() -> None:
    if not acquire_single_instance_lock(
        "Global\\RouteDeckServer",
        RUNTIME_DIR / ".server.lock",
        is_windows=IS_WINDOWS,
    ):
        print("总控服务已在运行，跳过重复启动。")
        sys.exit(0)

    engine = GuardEngine()
    engine.start()
    updater.start_background_update_checker()

    stop_taskbar = threading.Event()

    if IS_WINDOWS:
        try:
            taskbar_helper.ensure_account_icons()
            window_manager.sync_taskbar_groups()
        except Exception as exc:
            append_log(f"初始化任务栏分组失败：{exc}")

        def _taskbar_loop() -> None:
            while not stop_taskbar.is_set():
                try:
                    window_manager.sync_taskbar_groups()
                except Exception:
                    pass
                stop_taskbar.wait(3.0)

        threading.Thread(target=_taskbar_loop, name="TaskbarLoop", daemon=True).start()

    append_log(f"{APP_NAME} 总控面板服务已启动：http://{PANEL_HOST}:{PANEL_PORT}")
    srv = http.server.ThreadingHTTPServer((PANEL_HOST, PANEL_PORT), make_handler(engine))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_taskbar.set()
        engine.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
