# -*- coding: utf-8 -*-
"""macOS 原生顶部菜单栏状态图标（基于 rumps）与置顶穿透顶部彩色身份提示条。"""

import importlib.util
import json
import sys
import threading
import time
import urllib.request
import webbrowser

from .config import PANEL_HOST, PANEL_PORT, RUNTIME_DIR
from .ui.geometry import compute_drawer_badge_rect

BASE_URL = f"http://{PANEL_HOST}:{PANEL_PORT}"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOCK_FP = None


def format_menubar_summary(status_data: dict) -> dict:
    """将 /api/status 响应格式化为苹果顶部菜单栏标题、通道状态行与账号快捷列表。"""
    if not status_data or not isinstance(status_data, dict):
        return {
            "title": "⚪ RD",
            "overall_status": "unknown",
            "channels": [],
            "accounts": [],
        }

    overall = str(status_data.get("overall") or status_data.get("overall_status") or "unknown")
    title_map = {
        "ok": "🟢 RD",
        "warning": "🟡 RD",
        "alert": "🔴 RD",
    }

    channels_out: list[dict] = []
    any_killed = False
    for ch_id, ch in (status_data.get("channels") or {}).items():
        if not isinstance(ch, dict) or not ch.get("managed"):
            continue
        label = ch.get("label") or ch_id
        ip = ch.get("actual_ip") or ch.get("locked_ip") or ch.get("current_ip") or "离线"
        killed = bool(ch.get("killed"))
        if killed:
            any_killed = True
        st = "alert" if killed else (ch.get("status") or "warning")
        badge_txt = "已熔断停流" if killed else {
            "ok": "已锁正常",
            "warning": "波动恢复中",
            "alert": "异常告警",
            "ip_drift": "IP漂移拦截",
        }.get(st, st)
        channels_out.append({
            "id": ch_id,
            "status": st,
            "killed": killed,
            "text": f"{label} · {ip} · {badge_txt}",
        })

    if any_killed:
        overall = "alert"
    due_timer_count = int(status_data.get("due_timer_count") or 0)
    timers_map = status_data.get("account_timers") or {}
    title = title_map.get(overall, "⚪ RD")
    if due_timer_count > 0 and overall != "alert":
        title = f"{title} ⏰"

    accounts_out: list[dict] = []
    timers_out: list[dict] = []
    for acc in status_data.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        kind = acc.get("kind", "chrome")
        if kind != "chrome" and not (kind == "app" and acc.get("executable_path")):
            continue
        aid = acc.get("id")
        running = bool(acc.get("running"))
        flag = acc.get("flag") or "🌐"
        name = acc.get("name") or aid
        region = acc.get("region") or ""
        state_lbl = "切换" if running else "打开"
        if acc.get("app_proxy_state") in ("unsafe_external", "port_mismatch"):
            state_lbl = "需先关闭旧窗"
        acc_timers = [t for t in (timers_map.get(aid) or []) if isinstance(t, dict)]
        timer_suffix = ""
        if acc_timers:
            first_tm = acc_timers[0]
            if first_tm.get("expired"):
                timer_suffix = f" · ⏰{first_tm.get('short_text') or '已到期'}"
            else:
                timer_suffix = f" · ⏳{first_tm.get('short_text') or ''}"
            for tm in acc_timers:
                timers_out.append({
                    "account_id": aid,
                    "account_name": name,
                    "label": str(tm.get("label") or ""),
                    "short_text": str(tm.get("short_text") or ""),
                    "expired": bool(tm.get("expired")),
                    "text": f"{'⏰' if tm.get('expired') else '⏳'} {name} · {tm.get('label', '')}（{tm.get('short_text', '')}）",
                })
        accounts_out.append({
            "id": aid,
            "name": name,
            "running": running,
            "text": f"{flag} {name}（{region}）· {state_lbl}{timer_suffix}",
        })

    upd = status_data.get("update_info") or {}
    update_summary = {
        "has_update": bool(upd.get("has_update")),
        "latest_version": str(upd.get("latest_version") or ""),
        "release_url": str(upd.get("release_url") or ""),
    }

    return {
        "title": title,
        "overall_status": overall,
        "channels": channels_out,
        "accounts": accounts_out,
        "timers": timers_out,
        "due_timer_count": due_timer_count,
        "update_info": update_summary,
    }


def _http_get(path: str, timeout: float = 2.5) -> dict:
    with _DIRECT_OPENER.open(BASE_URL + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post(path: str, timeout: float = 4.5) -> dict:
    req = urllib.request.Request(BASE_URL + path, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _acquire_single_instance_lock() -> bool:
    global _LOCK_FP
    if sys.platform == "win32":
        return True
    try:
        import fcntl

        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        fp = (RUNTIME_DIR / ".mac_menubar.lock").open("w", encoding="utf-8")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_FP = fp
        return True
    except OSError:
        return False
    except Exception:
        return True


def _hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    s = (hex_color or "#0369a1").lstrip("#")
    if len(s) != 6:
        return (0.01, 0.41, 0.63)
    try:
        return (
            int(s[0:2], 16) / 255.0,
            int(s[2:4], 16) / 255.0,
            int(s[4:6], 16) / 255.0,
        )
    except ValueError:
        return (0.01, 0.41, 0.63)


def compute_mac_drawer_frame(
    win_rect: list[int] | tuple[int, int, int, int],
    primary_screen_h: float,
    expanded: bool,
    expanded_w: int,
    right_reserve: int = 132,
    collapsed_w: int = 14,
    height: int = 26,
) -> tuple[int, int, int, int]:
    """将屏幕左上原点坐标转换为 macOS AppKit 左下原点矩形 (ns_x, ns_y, w, h)。"""
    bx, by, bw, bh = compute_drawer_badge_rect(
        win_rect,
        expanded=expanded,
        expanded_w=expanded_w,
        platform_name="macos",
        right_reserve=right_reserve,
        collapsed_w=collapsed_w,
        height=height,
    )
    ns_y = int(round(float(primary_screen_h) - by - bh))
    return bx, max(0, ns_y), bw, bh


class MacIdentityBanner:
    """基于 AppKit NSPanel 的贴边伸缩隐藏身份竖条（紧贴 Chrome 问问 Gemini 左侧，收起时不挡内容）。"""

    def __init__(self) -> None:
        self._available = False
        self._panel = None
        self._label = None
        self._grip = None
        self._last_text = ""
        self._last_color = ""
        self._last_rect: list[int] | None = None
        self._visible = False
        self._expanded = False
        self._leave_ts = 0.0
        self._cur_frame = (400, 700, 14, 26)
        self._last_drawn_state: tuple | None = None
        if sys.platform != "darwin":
            return
        try:
            import AppKit  # type: ignore

            self._AppKit = AppKit
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                AppKit.NSMakeRect(400, 700, 14, 26),
                AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
                AppKit.NSBackingStoreBuffered,
                False,
            )
            panel.setLevel_(AppKit.NSStatusWindowLevel)
            panel.setOpaque_(False)
            panel.setHasShadow_(True)
            panel.setIgnoresMouseEvents_(False)
            panel.setHidesOnDeactivate_(False)
            panel.setCollectionBehavior_(
                AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                | AppKit.NSWindowCollectionBehaviorStationary
                | AppKit.NSWindowCollectionBehaviorIgnoresCycle
            )
            content = panel.contentView()
            content.setWantsLayer_(True)
            content.layer().setCornerRadius_(8.0)

            tf = AppKit.NSTextField.labelWithString_("")
            tf.setAlignment_(AppKit.NSTextAlignmentLeft)
            tf.setTextColor_(AppKit.NSColor.whiteColor())
            tf.setFont_(AppKit.NSFont.boldSystemFontOfSize_(11.5))
            tf.setFrame_(AppKit.NSMakeRect(10, 4, 200, 18))
            tf.setHidden_(True)
            content.addSubview_(tf)

            grip = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(6, 7, 2, 12))
            grip.setWantsLayer_(True)
            grip.layer().setCornerRadius_(1.0)
            grip.layer().setBackgroundColor_(AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.92).CGColor())
            content.addSubview_(grip)

            self._panel = panel
            self._label = tf
            self._grip = grip
            self._available = True
        except Exception:
            self._available = False

    def _pointer_inside_panel(self, pad: float = 5.0) -> bool:
        if not self._available or not self._visible:
            return False
        try:
            pt = self._AppKit.NSEvent.mouseLocation()
            x, y, w, h = self._cur_frame
            return (x - pad) <= pt.x <= (x + w + pad) and (y - pad) <= pt.y <= (y + h + pad)
        except Exception:
            return False

    def refresh_hover(self) -> None:
        if not self._available or not self._visible:
            return
        inside = self._pointer_inside_panel()
        now = time.monotonic()
        if inside:
            self._leave_ts = 0.0
            if not self._expanded:
                self._expanded = True
                self._apply_banner_layout(animate=True)
        else:
            if self._expanded:
                if self._leave_ts == 0.0:
                    self._leave_ts = now
                elif (now - self._leave_ts) >= 0.35:
                    self._expanded = False
                    self._leave_ts = 0.0
                    self._apply_banner_layout(animate=True)

    def _apply_banner_layout(self, animate: bool = False) -> None:
        if not self._available or self._panel is None or self._label is None:
            return
        try:
            AppKit = self._AppKit
            text = self._last_text
            hex_color = self._last_color or "#0369a1"
            win_rect = self._last_rect
            if not win_rect or len(win_rect) != 4:
                screen = AppKit.NSScreen.mainScreen()
                if screen is None:
                    return
                vf = screen.visibleFrame()
                # 回退为可见区右上角坐标
                screens = AppKit.NSScreen.screens()
                prim_h = screens[0].frame().size.height if screens else (vf.origin.y + vf.size.height + 30)
                top_y = int(prim_h - (vf.origin.y + vf.size.height))
                win_rect = [int(vf.origin.x), top_y, int(vf.origin.x + vf.size.width), int(prim_h - vf.origin.y)]
            else:
                screens = AppKit.NSScreen.screens()
                prim_h = screens[0].frame().size.height if screens else 900.0

            full_w = max(210, min(420, len(text) * 11 + 36))
            x, ns_y, w, h = compute_mac_drawer_frame(
                win_rect,
                primary_screen_h=prim_h,
                expanded=self._expanded,
                expanded_w=full_w,
                right_reserve=132,
                collapsed_w=14,
                height=26,
            )
            state_key = (x, ns_y, w, h, self._expanded, text, hex_color)
            if state_key == self._last_drawn_state and self._visible:
                return
            self._last_drawn_state = state_key
            self._cur_frame = (x, ns_y, w, h)

            r, g, b = _hex_to_rgb01(hex_color)
            alpha = 0.93 if self._expanded else 0.86
            color = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, alpha)
            self._panel.contentView().layer().setBackgroundColor_(color.CGColor())

            if self._expanded:
                self._label.setStringValue_(text)
                self._label.setFrame_(AppKit.NSMakeRect(10, 3, max(20, w - 24), 18))
                self._label.setHidden_(False)
            else:
                self._label.setHidden_(True)

            if self._grip is not None:
                self._grip.setFrame_(AppKit.NSMakeRect(w - 8, 7, 2, 12))

            target_rect = AppKit.NSMakeRect(x, ns_y, w, h)
            self._panel.setFrame_display_animate_(target_rect, True, bool(animate))
            self._panel.orderFrontRegardless()
            self._visible = True
        except Exception:
            pass

    def update_for_window(self, text: str, hex_color: str, win_rect: list[int] | None = None) -> None:
        if not self._available:
            return
        self._last_text = text
        self._last_color = hex_color
        self._last_rect = [int(v) for v in win_rect] if (win_rect and len(win_rect) == 4) else None
        self.refresh_hover()
        self._apply_banner_layout(animate=False)

    def show_text(self, text: str, hex_color: str) -> None:
        self.update_for_window(text, hex_color, None)

    def hide(self) -> None:
        if not self._available or self._panel is None or not self._visible:
            return
        try:
            self._panel.orderOut_(None)
            self._visible = False
            self._expanded = False
            self._leave_ts = 0.0
            self._last_drawn_state = None
        except Exception:
            pass


def main() -> None:
    if sys.platform != "darwin":
        print("src.mac_menubar 仅用于 macOS，Windows 请运行 python -m src.floating_dock。")
        return

    if importlib.util.find_spec("rumps") is None:
        print("尚未安装 macOS 菜单栏组件 rumps（可执行：pip3 install rumps）。网页总控台仍可正常使用。")
        return

    if not _acquire_single_instance_lock():
        print("macOS 顶部菜单栏已在运行，跳过重复启动。")
        return

    import rumps  # type: ignore

    class RouteDeckMenuBarApp(rumps.App):
        def __init__(self) -> None:
            super().__init__("⚪ RD", quit_button=None)
            self._lock = threading.Lock()
            self._status_data: dict = {}
            self._fg_data: dict = {}
            self._banner_enabled = True
            self._banner = MacIdentityBanner()
            self._stop_evt = threading.Event()
            self._last_sig = ""

            self.menu = [
                rumps.MenuItem("正在连接总控服务..."),
                None,
                rumps.MenuItem("打开网页总控台", callback=self._on_open_dashboard),
                rumps.MenuItem("退出菜单栏", callback=self._on_quit),
            ]
            threading.Thread(target=self._bg_poller, daemon=True).start()
            self._ui_timer = rumps.Timer(self._on_tick, 0.8)
            self._ui_timer.start()
            self._hover_timer = rumps.Timer(self._on_hover_tick, 0.14)
            self._hover_timer.start()

        def _on_hover_tick(self, _sender) -> None:
            if self._banner_enabled:
                self._banner.refresh_hover()

        def _bg_poller(self) -> None:
            tick = 0
            while not self._stop_evt.is_set():
                try:
                    fg = _http_get("/api/active-window", timeout=1.5)
                    with self._lock:
                        self._fg_data = fg
                except Exception:
                    with self._lock:
                        self._fg_data = {}
                if tick % 4 == 0:
                    try:
                        st = _http_get("/api/status", timeout=2.5)
                        with self._lock:
                            self._status_data = st
                    except Exception:
                        pass
                tick += 1
                self._stop_evt.wait(0.75)

        def _on_tick(self, _sender) -> None:
            with self._lock:
                st = dict(self._status_data) if self._status_data else {}
                fg = dict(self._fg_data) if self._fg_data else {}

            summary = format_menubar_summary(st)
            if self.title != summary["title"]:
                self.title = summary["title"]

            sig = json.dumps(
                {"s": summary, "b": self._banner_enabled},
                ensure_ascii=False,
                sort_keys=True,
            )
            if sig != self._last_sig:
                self._last_sig = sig
                self._rebuild_menu(summary)

            self._sync_banner(st, fg)

        def _rebuild_menu(self, summary: dict) -> None:
            self.menu.clear()
            upd = summary.get("update_info") or {}
            if upd.get("has_update") and upd.get("latest_version"):
                rel_url = upd.get("release_url") or BASE_URL
                self.menu.add(
                    rumps.MenuItem(
                        f"⬆ 发现新版本 v{upd['latest_version']}（点击前往更新）",
                        callback=lambda _s, u=rel_url: webbrowser.open(u),
                    )
                )
                self.menu.add(None)
            if summary["channels"]:
                for ch in summary["channels"]:
                    self.menu.add(rumps.MenuItem(ch["text"]))
            else:
                self.menu.add(rumps.MenuItem("正在等待总控服务响应..."))
            self.menu.add(None)

            for acc in summary["accounts"]:
                aid = acc["id"]
                item = rumps.MenuItem(
                    acc["text"],
                    callback=lambda _s, target_id=aid: self._on_open_account(target_id),
                )
                self.menu.add(item)

            if summary["accounts"]:
                self.menu.add(None)

            self.menu.add(rumps.MenuItem("一键并排分开窗口", callback=self._on_separate))
            self.menu.add(rumps.MenuItem("立即巡检通道", callback=self._on_check_now))
            self.menu.add(rumps.MenuItem("＋ 新增页面（管理台）", callback=self._on_open_add_page))
            self.menu.add(rumps.MenuItem("＋ 新增节点（管理台）", callback=self._on_open_add_node))
            self.menu.add(rumps.MenuItem("检查软件更新", callback=self._on_check_update))
            self.menu.add(rumps.MenuItem("打开网页总控台", callback=self._on_open_dashboard))
            banner_lbl = "✓ 显示顶部彩色身份提示条" if self._banner_enabled else "  显示顶部彩色身份提示条"
            self.menu.add(rumps.MenuItem(banner_lbl, callback=self._on_toggle_banner))
            self.menu.add(None)
            self.menu.add(rumps.MenuItem("退出菜单栏", callback=self._on_quit))

        def _sync_banner(self, st: dict, fg: dict) -> None:
            if not self._banner_enabled or not fg.get("active") or not fg.get("acc_id"):
                self._banner.hide()
                return
            aid = fg.get("acc_id")
            acc = next((a for a in (st.get("accounts") or []) if a.get("id") == aid), None)
            if not acc:
                self._banner.hide()
                return
            ch = (st.get("channels") or {}).get(acc.get("channel", ""), {})
            ip_txt = ch.get("actual_ip") or ch.get("locked_ip") or ch.get("current_ip") or "离线"
            suffix = "（已熔断停流）" if ch.get("killed") else ""
            banner_txt = f"{acc.get('flag', '')} {acc.get('name', aid)} · {ip_txt}{suffix}"
            color = "#b91c1c" if (ch.get("killed") or ch.get("status") in ("alert", "ip_drift")) else (acc.get("badge_color") or "#0369a1")
            self._banner.update_for_window(banner_txt, color, fg.get("rect"))

        def _run_async(self, fn) -> None:
            threading.Thread(target=fn, daemon=True).start()

        def _on_open_account(self, acc_id: str) -> None:
            def _do():
                try:
                    res = _http_post(f"/api/window/{acc_id}/open")
                    if not res.get("ok"):
                        rumps.notification("RouteDeck", "打开窗口提示", str(res.get("error") or "操作失败"))
                except Exception as exc:
                    rumps.notification("RouteDeck", "打开窗口失败", str(exc))

            self._run_async(_do)

        def _on_separate(self, _sender) -> None:
            def _do():
                try:
                    res = _http_post("/api/windows/separate")
                    if not res.get("ok"):
                        rumps.notification("RouteDeck", "分屏提示", str(res.get("error") or "分屏失败"))
                except Exception as exc:
                    rumps.notification("RouteDeck", "分屏失败", str(exc))

            self._run_async(_do)

        def _on_check_now(self, _sender) -> None:
            def _do():
                try:
                    st = _http_post("/api/check-now", timeout=15.0)
                    with self._lock:
                        self._status_data = st
                except Exception:
                    pass

            self._run_async(_do)

        def _on_open_dashboard(self, _sender) -> None:
            webbrowser.open(BASE_URL)

        def _on_open_add_page(self, _sender) -> None:
            webbrowser.open(BASE_URL + "/#add-page")

        def _on_open_add_node(self, _sender) -> None:
            webbrowser.open(BASE_URL + "/#add-node")

        def _on_check_update(self, _sender) -> None:
            def _do():
                try:
                    res = _http_post("/api/update/check", timeout=10.0)
                    st = _http_get("/api/status", timeout=2.5)
                    with self._lock:
                        self._status_data = st
                    if res.get("error"):
                        rumps.notification("RouteDeck", "检查更新提示", str(res["error"]))
                    elif res.get("has_update"):
                        rumps.notification(
                            "RouteDeck",
                            "发现新版本",
                            f"最新版本 v{res.get('latest_version')} 已发布，请从菜单前往更新",
                        )
                    else:
                        rumps.notification(
                            "RouteDeck",
                            "版本检查",
                            f"当前已是最新版本（v{res.get('current_version', '')}）",
                        )
                except Exception as exc:
                    rumps.notification("RouteDeck", "检查更新失败", str(exc))

            self._run_async(_do)

        def _on_toggle_banner(self, _sender) -> None:
            self._banner_enabled = not self._banner_enabled
            if not self._banner_enabled:
                self._banner.hide()
            self._last_sig = ""

        def _on_quit(self, _sender) -> None:
            self._stop_evt.set()
            self._banner.hide()
            rumps.quit_application()

    RouteDeckMenuBarApp().run()


if __name__ == "__main__":
    main()
