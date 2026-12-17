# -*- coding: utf-8 -*-
"""屏幕边缘自动隐藏悬浮状态小条 + 顶部彩色身份铭牌（完全根据总控配置动态渲染）。"""

import ctypes
import json
import sys
import threading
import tkinter as tk
from tkinter import ttk
import urllib.error
import urllib.request
import webbrowser

from .config import PANEL_HOST, PANEL_PORT

API_BASE = f"http://{PANEL_HOST}:{PANEL_PORT}"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MUTEX_HANDLE = None

COLLAPSED_W = 28
COLLAPSED_H = 132
EXPANDED_W = 294

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

COLORS = {
    "bg": "#0f172a",
    "card": "#182238",
    "border": "#334155",
    "text": "#f1f5f9",
    "muted": "#94a3b8",
    "ok": "#22c55e",
    "warning": "#f59e0b",
    "alert": "#ef4444",
    "alert_dim": "#7f1d1d",
    "btn": "#1e293b",
    "btn_primary": "#0284c7",
}


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _acquire_single_instance_mutex(name: str = "Global\\AryProxyMaxDock") -> bool:
    global _MUTEX_HANDLE
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        err = ctypes.windll.kernel32.GetLastError()
        _MUTEX_HANDLE = handle
        return err != 183
    except Exception:
        return True


def _http_get(path: str, timeout: float = 2.5) -> dict:
    req = urllib.request.Request(API_BASE + path, method="GET")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post(path: str, payload: dict | None = None, timeout: float = 4.0) -> dict:
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        API_BASE + path,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        try:
            err_obj = json.loads(raw)
            msg = err_obj.get("error") or raw or str(exc)
        except Exception:
            msg = raw or str(exc)
        raise RuntimeError(msg)


class FloatingDock:
    def __init__(self) -> None:
        _enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.title("代理总控悬浮条")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.96)
        try:
            self.root.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        self.root.configure(bg=COLORS["bg"])

        self.side = "right"
        self.pinned = False
        self.expanded = False
        self.blink_on = True
        self.badge_enabled = True
        self.latest_data: dict | None = None
        self.toast_msg: str = ""
        self._stop_event = threading.Event()
        self._collapse_job = None
        self._drag_start_y = 0
        self._drag_orig_y = 0
        self._dragging = False
        self._badge_click_through_done = False
        self._dialog_open = False
        self._menu_open = False
        self._has_update = False
        self._update_url = API_BASE
        self._add_dialog: tk.Toplevel | None = None
        self._popup_menu: tk.Toplevel | None = None

        self._layout_signature: tuple | None = None
        self._ch_widgets: dict[str, dict] = {}
        self._acc_buttons: dict[str, tk.Button] = {}
        self._expanded_h = 240

        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        self.y_pos = int(self.screen_h * 0.28)

        self._build_ui()
        self._build_badge_window()
        self._apply_geometry(expanded=True)
        self._bind_events()
        self._ensure_topmost()
        self._start_poller()
        self._start_active_watcher()
        self._blink_tick()
        self._pointer_watch_tick()
        self._topmost_tick()
        self.root.after(2500, self._auto_collapse_after_boot)

    def _build_ui(self) -> None:
        self.strip_frame = tk.Frame(
            self.root, bg=COLORS["bg"],
            highlightthickness=1, highlightbackground=COLORS["ok"],
        )
        self.strip_bar = tk.Frame(self.strip_frame, bg=COLORS["ok"], width=5)
        self.strip_bar.pack(side="left", fill="y")

        self.strip_body = tk.Frame(self.strip_frame, bg=COLORS["bg"])
        self.strip_body.pack(side="left", fill="both", expand=True)

        self.strip_dot = tk.Label(
            self.strip_body, text="●", bg=COLORS["bg"], fg=COLORS["ok"],
            font=("Microsoft YaHei UI", 10),
        )
        self.strip_dot.pack(pady=(12, 4))

        for ch in ("代", "理", "控"):
            tk.Label(
                self.strip_body, text=ch, bg=COLORS["bg"], fg=COLORS["text"],
                font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(pady=2)

        self.panel_frame = tk.Frame(
            self.root, bg=COLORS["bg"],
            highlightthickness=1, highlightbackground=COLORS["border"],
        )

        hdr = tk.Frame(self.panel_frame, bg=COLORS["bg"])
        hdr.pack(fill="x", padx=10, pady=(8, 4))
        self.hdr_dot = tk.Label(
            hdr, text="●", bg=COLORS["bg"], fg=COLORS["ok"], font=("Microsoft YaHei UI", 10)
        )
        self.hdr_dot.pack(side="left")
        tk.Label(
            hdr, text="ary-ProxyMax", bg=COLORS["bg"], fg=COLORS["text"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left", padx=(4, 0))

        self.btn_open_dash = tk.Button(
            hdr, text="总控台", command=self.open_dashboard,
            bg=COLORS["btn_primary"], fg="#ffffff", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2, cursor="hand2",
        )
        self.btn_open_dash.pack(side="right")

        self.btn_pin = tk.Button(
            hdr, text="📌", command=self.toggle_pin,
            bg=COLORS["btn"], fg=COLORS["muted"], relief="flat", bd=0,
            font=("Segoe UI Emoji", 8), padx=5, pady=2, cursor="hand2",
        )
        self.btn_pin.pack(side="right", padx=(0, 5))

        # 更新提醒横条（默认隐藏，发现新版本时展示）
        self.update_bar = tk.Label(
            self.panel_frame, text="", bg="#0c4a6e", fg="#bae6fd",
            font=("Microsoft YaHei UI", 8, "bold"), anchor="w", padx=10, pady=4, cursor="hand2",
        )
        self.update_bar.bind("<Button-1>", lambda _e: webbrowser.open(self._update_url))

        # 动态受控通道与账号按钮容器
        self.cards_container = tk.Frame(self.panel_frame, bg=COLORS["bg"])
        self.cards_container.pack(fill="x")

        quick_row = tk.Frame(self.panel_frame, bg=COLORS["bg"])
        quick_row.pack(fill="x", padx=10, pady=(4, 2))
        self.btn_add_page = tk.Button(
            quick_row, text="＋ 新增页面", command=self.open_add_page_dialog,
            bg=COLORS["btn_primary"], fg="#ffffff", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=3, cursor="hand2",
        )
        self.btn_add_page.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_sep = tk.Button(
            quick_row, text="分开窗口", command=self.separate_windows,
            bg="#1e293b", fg="#7dd3fc", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=3, cursor="hand2",
        )
        self.btn_sep.pack(side="left", fill="x", expand=True)

        self.footer_lbl = tk.Label(
            self.panel_frame, text="正在连接本地总控服务...", bg=COLORS["bg"], fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8), anchor="w", wraplength=270, justify="left",
        )
        self.footer_lbl.pack(fill="x", padx=10, pady=(2, 6))

    def _rebuild_dynamic_cards(self, data: dict) -> None:
        """按服务下发的受控通道与 Chrome 页面动态构建卡片与按钮。"""
        channels = data.get("channels") or {}
        accounts = [a for a in (data.get("accounts") or []) if a.get("kind") == "chrome"]
        bound_unmanaged = {a.get("channel") for a in accounts if a.get("channel")}
        visible_cids = [
            cid for cid, c in channels.items()
            if c.get("managed") or cid in bound_unmanaged
        ]
        sig = (
            tuple((cid, channels[cid].get("label"), channels[cid].get("port")) for cid in visible_cids),
            tuple((a["id"], a.get("name"), a.get("channel")) for a in accounts),
        )
        if sig == self._layout_signature:
            return
        self._layout_signature = sig

        for child in self.cards_container.winfo_children():
            child.destroy()
        self._ch_widgets.clear()
        self._acc_buttons.clear()

        total_btn_rows = 0
        for cid in visible_cids:
            ch = channels[cid]
            card = tk.Frame(self.cards_container, bg=COLORS["card"], padx=9, pady=6)
            card.pack(fill="x", padx=10, pady=3)

            top = tk.Frame(card, bg=COLORS["card"])
            top.pack(fill="x")
            dot = tk.Label(top, text="●", bg=COLORS["card"], fg=COLORS["ok"], font=("Microsoft YaHei UI", 9))
            dot.pack(side="left")
            tk.Label(
                top, text=f"{ch.get('label', cid)} · {ch.get('port', '')}",
                bg=COLORS["card"], fg=COLORS["text"], font=("Microsoft YaHei UI", 9, "bold"),
            ).pack(side="left", padx=4)
            delay_lbl = tk.Label(
                top, text="--", bg=COLORS["card"], fg=COLORS["muted"], font=("Consolas", 8),
            )
            delay_lbl.pack(side="right")

            ip_lbl = tk.Label(
                card, text="出口 IP：检测中..." if ch.get("managed") else "本机端口通道",
                bg=COLORS["card"], fg=COLORS["muted"], font=("Consolas", 8), anchor="w",
            )
            ip_lbl.pack(fill="x", pady=(2, 4))

            ch_accs = [a for a in accounts if a.get("channel") == cid]
            if ch_accs:
                for row_start in range(0, len(ch_accs), 2):
                    chunk = ch_accs[row_start:row_start + 2]
                    total_btn_rows += 1
                    btns_row = tk.Frame(card, bg=COLORS["card"])
                    btns_row.pack(fill="x", pady=(0, 3 if row_start + 2 < len(ch_accs) else 0))
                    for i, acc in enumerate(chunk):
                        aid = acc["id"]
                        btn = tk.Button(
                            btns_row,
                            text=acc.get("name", aid),
                            command=lambda x=aid: self.open_win(x),
                            bg=COLORS["btn"], fg=COLORS["text"], relief="flat", bd=0,
                            font=("Microsoft YaHei UI", 8, "bold"), padx=6, pady=3, cursor="hand2",
                        )
                        pad_r = 4 if i < len(chunk) - 1 else 0
                        btn.pack(side="left", fill="x", expand=True, padx=(0, pad_r))
                        self._acc_buttons[aid] = btn
            else:
                total_btn_rows += 1

            self._ch_widgets[cid] = {"dot": dot, "ip": ip_lbl, "delay": delay_lbl, "managed": bool(ch.get("managed"))}

        calc_h = 114 + len(visible_cids) * 56 + total_btn_rows * 32 + (26 if self._has_update else 0)
        self._expanded_h = min(max(210, calc_h), int(self.screen_h * 0.78))
        if self.expanded:
            self._apply_geometry(expanded=True)

    def _ensure_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", True)
            self.root.lift()
            wid = self.root.winfo_id()
            hwnd = ctypes.windll.user32.GetParent(wid) or wid
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            )
        except Exception:
            pass

    def _topmost_tick(self) -> None:
        if not self._menu_open and not self._dialog_open:
            self._ensure_topmost()
        self.root.after(2500, self._topmost_tick)

    def _apply_geometry(self, expanded: bool) -> None:
        self.expanded = expanded
        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        self.y_pos = max(40, min(self.y_pos, self.screen_h - self._expanded_h - 40))
        if expanded:
            w, h = EXPANDED_W, self._expanded_h
            x = (self.screen_w - w) if self.side == "right" else 0
            self.strip_frame.pack_forget()
            self.panel_frame.pack(fill="both", expand=True)
        else:
            w, h = COLLAPSED_W, COLLAPSED_H
            x = (self.screen_w - w) if self.side == "right" else 0
            self.panel_frame.pack_forget()
            self.strip_frame.pack(fill="both", expand=True)
        self.root.geometry(f"{w}x{h}+{x}+{self.y_pos}")
        self.root.update_idletasks()
        try:
            wid = self.root.winfo_id()
            hwnd = ctypes.windll.user32.GetParent(wid) or wid
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, int(x), int(self.y_pos), int(w), int(h), SWP_NOACTIVATE
            )
        except Exception:
            pass

    def _bind_strip_recursive(self, widget) -> None:
        widget.bind("<Enter>", self._on_enter)
        widget.bind("<ButtonPress-1>", self._on_strip_press)
        widget.bind("<B1-Motion>", self._on_strip_drag)
        widget.bind("<ButtonRelease-1>", self._on_strip_release)
        widget.bind("<Button-3>", self._show_menu)
        for child in widget.winfo_children():
            self._bind_strip_recursive(child)

    def _bind_events(self) -> None:
        self.root.bind("<Enter>", self._on_enter)
        self.root.bind("<Leave>", self._on_leave)
        self.root.bind("<Button-3>", self._show_menu)
        self.root.bind_all("<Button-3>", self._on_global_right_click)
        self._bind_strip_recursive(self.strip_frame)

    def _on_strip_press(self, event) -> None:
        self._drag_start_y = event.y_root
        self._drag_orig_y = self.y_pos
        self._dragging = False

    def _on_strip_drag(self, event) -> None:
        dy = event.y_root - self._drag_start_y
        if abs(dy) > 4:
            self._dragging = True
            self.y_pos = max(40, min(self._drag_orig_y + dy, self.screen_h - self._expanded_h - 40))
            w = COLLAPSED_W if not self.expanded else EXPANDED_W
            x = (self.screen_w - w) if self.side == "right" else 0
            self.root.geometry(f"+{x}+{self.y_pos}")

    def _on_strip_release(self, _event) -> None:
        if not self._dragging and not self.expanded:
            self._expand()
        self._dragging = False

    def _on_enter(self, _e=None) -> None:
        if self._collapse_job:
            self.root.after_cancel(self._collapse_job)
            self._collapse_job = None
        if not self.expanded:
            self._expand()

    def _on_leave(self, _e=None) -> None:
        if self.pinned or self._dialog_open or self._menu_open or not self.expanded:
            return
        if self._collapse_job:
            self.root.after_cancel(self._collapse_job)
        self._collapse_job = self.root.after(450, self._check_pointer_and_collapse)

    def _pointer_in_dock(self, pad: int = 2) -> bool:
        try:
            px, py = self.root.winfo_pointerxy()
            rx = self.root.winfo_rootx() - pad
            ry = self.root.winfo_rooty() - pad
            rw = self.root.winfo_width() + pad * 2
            rh = self.root.winfo_height() + pad * 2
            return rx <= px <= rx + rw and ry <= py <= ry + rh
        except Exception:
            return False

    def _pointer_watch_tick(self) -> None:
        if not self.expanded and not self._dragging and self._pointer_in_dock(pad=4):
            self._expand()
        self.root.after(220, self._pointer_watch_tick)

    def _auto_collapse_after_boot(self) -> None:
        if not self.pinned and not self._dialog_open and not self._menu_open and self.expanded and not self._pointer_in_dock(pad=4):
            self._apply_geometry(expanded=False)

    def _check_pointer_and_collapse(self) -> None:
        self._collapse_job = None
        if self.pinned or self._dialog_open or self._menu_open or not self.expanded:
            return
        if self._pointer_in_dock(pad=4):
            self._collapse_job = self.root.after(450, self._check_pointer_and_collapse)
            return
        self._apply_geometry(expanded=False)

    def _expand(self) -> None:
        self._apply_geometry(expanded=True)

    def _on_global_right_click(self, event) -> str | None:
        try:
            if event.widget.winfo_toplevel() == self.root:
                self._show_menu(event)
                return "break"
        except Exception:
            pass
        return None

    def _close_popup_menu(self) -> None:
        self._menu_open = False
        if self._popup_menu is not None:
            try:
                if self._popup_menu.winfo_exists():
                    self._popup_menu.destroy()
            except Exception:
                pass
            self._popup_menu = None
        if self.expanded and not self.pinned and not self._dialog_open and not self._pointer_in_dock(pad=4):
            if self._collapse_job:
                self.root.after_cancel(self._collapse_job)
            self._collapse_job = self.root.after(450, self._check_pointer_and_collapse)

    def _show_menu(self, event) -> None:
        self._close_popup_menu()
        if self._collapse_job:
            self.root.after_cancel(self._collapse_job)
            self._collapse_job = None
        self._menu_open = True

        menu_win = tk.Toplevel(self.root)
        self._popup_menu = menu_win
        menu_win.overrideredirect(True)
        menu_win.attributes("-topmost", True)
        try:
            menu_win.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        menu_win.configure(bg=COLORS["border"], padx=1, pady=1)

        box = tk.Frame(menu_win, bg=COLORS["card"], padx=4, pady=4)
        box.pack(fill="both", expand=True)

        items = [
            ("＋ 新增页面", self.open_add_page_dialog, False),
            ("简易 Clash 工作台", self.open_clash_workbench, False),
            ("打开完整总控面板", self.open_dashboard, False),
            ("检查软件更新", self.check_update_now, False),
            ("一键分开账号窗口", self.separate_windows, False),
            ("立即巡检刷新", self.trigger_check_now, False),
            ("开启/关闭窗口身份铭牌", self.toggle_badge, False),
            ("切换左/右侧停靠", self.toggle_side, False),
            None,
            ("退出悬浮条", self.quit_app, True),
        ]

        def _invoke(cb):
            self._close_popup_menu()
            cb()

        for item in items:
            if item is None:
                tk.Frame(box, bg=COLORS["border"], height=1).pack(fill="x", padx=6, pady=4)
                continue
            label, cb, is_danger = item
            fg_col = "#fca5a5" if is_danger else COLORS["text"]
            btn = tk.Label(
                box, text=label, bg=COLORS["card"], fg=fg_col,
                font=("Microsoft YaHei UI", 9), anchor="w", padx=12, pady=6, cursor="hand2",
            )
            btn.pack(fill="x")
            btn.bind("<Enter>", lambda _e, w=btn: w.configure(bg="#1e3a5f"))
            btn.bind("<Leave>", lambda _e, w=btn: w.configure(bg=COLORS["card"]))
            btn.bind("<Button-1>", lambda _e, fn=cb: _invoke(fn))

        menu_win.update_idletasks()
        mw = max(172, menu_win.winfo_reqwidth())
        mh = menu_win.winfo_reqheight()
        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        px = min(max(8, int(event.x_root)), max(8, self.screen_w - mw - 8))
        py = min(max(8, int(event.y_root)), max(8, self.screen_h - mh - 8))
        menu_win.geometry(f"{mw}x{mh}+{px}+{py}")

        def _on_focus_out(_e=None):
            def _chk():
                if not self._menu_open or self._popup_menu is not menu_win:
                    return
                try:
                    focused = self.root.focus_get()
                    if focused is not None and focused.winfo_toplevel() == menu_win:
                        return
                except Exception:
                    pass
                self._close_popup_menu()

            try:
                if menu_win.winfo_exists():
                    menu_win.after(60, _chk)
            except Exception:
                self._close_popup_menu()

        menu_win.bind("<FocusOut>", _on_focus_out)
        menu_win.bind("<Escape>", lambda _e: self._close_popup_menu())
        menu_win.after(10, menu_win.focus_force)

    def open_clash_workbench(self) -> None:
        webbrowser.open(API_BASE + "/#clash")

    def check_update_now(self) -> None:
        def _run():
            try:
                res = _http_post("/api/update/check", timeout=10.0)
                st = _http_get("/api/status", timeout=3.0)
                if res.get("error"):
                    msg = str(res["error"])
                elif res.get("has_update"):
                    msg = f"发现新版本 v{res.get('latest_version')}，请点击上方更新条前往"
                else:
                    msg = f"当前已是最新版本（v{res.get('current_version', '')}）"

                def _ok():
                    self.latest_data = st
                    self._set_toast(msg)

                self.root.after(0, _ok)
            except Exception as exc:
                self.root.after(0, lambda m=f"检查更新失败：{exc}": self._set_toast(m))

        threading.Thread(target=_run, daemon=True).start()

    def toggle_pin(self) -> None:
        self.pinned = not self.pinned
        self.btn_pin.configure(
            fg=COLORS["ok"] if self.pinned else COLORS["muted"],
            bg="#1e3a5f" if self.pinned else COLORS["btn"],
        )

    def toggle_side(self) -> None:
        self.side = "left" if self.side == "right" else "right"
        self._apply_geometry(expanded=self.expanded)

    def open_dashboard(self) -> None:
        webbrowser.open(API_BASE)

    def open_add_page_dialog(self) -> None:
        if self._add_dialog and self._add_dialog.winfo_exists():
            self._add_dialog.lift()
            self._add_dialog.focus_force()
            return

        if not self.expanded:
            self._expand()
        self._dialog_open = True

        dlg = tk.Toplevel(self.root)
        self._add_dialog = dlg
        dlg.title("快捷新增页面")
        dlg.configure(bg=COLORS["bg"])
        dlg.attributes("-topmost", True)
        dlg.resizable(False, False)

        w, h = 340, 390
        sx = max(40, (self.screen_w - w) // 2)
        sy = max(40, (self.screen_h - h) // 2)
        dlg.geometry(f"{w}x{h}+{sx}+{sy}")

        def _close_dlg():
            self._dialog_open = False
            self._add_dialog = None
            try:
                dlg.destroy()
            except Exception:
                pass

        dlg.protocol("WM_DELETE_WINDOW", _close_dlg)

        wrap = tk.Frame(dlg, bg=COLORS["bg"], padx=14, pady=12)
        wrap.pack(fill="both", expand=True)

        tk.Label(wrap, text="＋ 快捷新增页面", bg=COLORS["bg"], fg=COLORS["text"], font=("Microsoft YaHei UI", 11, "bold"), anchor="w").pack(fill="x", pady=(0, 8))

        tk.Label(wrap, text="页面名称 *", bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
        name_var = tk.StringVar()
        name_entry = tk.Entry(wrap, textvariable=name_var, bg=COLORS["card"], fg=COLORS["text"], insertbackground=COLORS["text"], relief="flat", font=("Microsoft YaHei UI", 9))
        name_entry.pack(fill="x", ipady=5, pady=(2, 8))

        tk.Label(wrap, text="指定节点通道 *", bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
        ch_row = tk.Frame(wrap, bg=COLORS["bg"])
        ch_row.pack(fill="x", pady=(2, 8))
        ch_var = tk.StringVar()
        ch_combo = ttk.Combobox(ch_row, textvariable=ch_var, state="readonly", font=("Microsoft YaHei UI", 9))
        ch_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))

        def _goto_add_node():
            webbrowser.open(API_BASE + "/#add-node")
            _close_dlg()

        tk.Button(
            ch_row, text="＋ 新节点", command=_goto_add_node,
            bg=COLORS["btn"], fg="#7dd3fc", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=4, cursor="hand2",
        ).pack(side="right")

        tk.Label(wrap, text="运行环境模式", bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
        env_var = tk.StringVar(value="isolated")
        radio_row = tk.Frame(wrap, bg=COLORS["bg"])
        radio_row.pack(fill="x", pady=(2, 6))
        tk.Radiobutton(
            radio_row, text="全新隔离环境（防串号）", variable=env_var, value="isolated",
            bg=COLORS["bg"], fg=COLORS["text"], selectcolor=COLORS["card"], activebackground=COLORS["bg"],
            activeforeground=COLORS["text"], font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(0, 10))
        tk.Radiobutton(
            radio_row, text="复用已有环境", variable=env_var, value="reuse_account",
            bg=COLORS["bg"], fg=COLORS["text"], selectcolor=COLORS["card"], activebackground=COLORS["bg"],
            activeforeground=COLORS["text"], font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        reuse_wrap = tk.Frame(wrap, bg=COLORS["bg"])
        tk.Label(reuse_wrap, text="选择要复用的已有页面 *", bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
        reuse_var = tk.StringVar()
        reuse_combo = ttk.Combobox(reuse_wrap, textvariable=reuse_var, state="readonly", font=("Microsoft YaHei UI", 9))
        reuse_combo.pack(fill="x", pady=(2, 8))

        url_lbl = tk.Label(wrap, text="默认打开网址（选填）", bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), anchor="w")
        url_lbl.pack(fill="x")
        url_var = tk.StringVar()
        url_entry = tk.Entry(wrap, textvariable=url_var, bg=COLORS["card"], fg=COLORS["text"], insertbackground=COLORS["text"], relief="flat", font=("Microsoft YaHei UI", 9))
        url_entry.pack(fill="x", ipady=5, pady=(2, 8))

        err_lbl = tk.Label(wrap, text="", bg=COLORS["bg"], fg="#fca5a5", font=("Microsoft YaHei UI", 8), anchor="w", wraplength=310, justify="left")
        err_lbl.pack(fill="x", pady=(0, 6))

        btn_row = tk.Frame(wrap, bg=COLORS["bg"])
        btn_row.pack(fill="x", side="bottom", pady=(4, 0))
        channels_map: dict[str, str] = {}
        reuse_map: dict[str, tuple[str, str]] = {}

        def _toggle_reuse(*_args):
            if env_var.get() == "reuse_account":
                reuse_wrap.pack(fill="x", before=url_lbl)
                dlg.geometry(f"{w}x435+{sx}+{sy}")
            else:
                reuse_wrap.pack_forget()
                dlg.geometry(f"{w}x{h}+{sx}+{sy}")

        def _on_reuse_selected(_evt=None):
            meta = reuse_map.get(reuse_var.get())
            if meta:
                _, ch_id = meta
                for disp, cid in channels_map.items():
                    if cid == ch_id:
                        ch_var.set(disp)
                        break

        env_var.trace_add("write", _toggle_reuse)
        reuse_combo.bind("<<ComboboxSelected>>", _on_reuse_selected)

        def _load_opts():
            try:
                opts = _http_get("/api/config/options", timeout=3.0)
            except Exception as exc:
                dlg.after(0, lambda: err_lbl.configure(text=f"读取节点列表失败：{exc}"))
                return

            def _apply():
                if not dlg.winfo_exists():
                    return
                ch_labels = []
                for c in opts.get("channels") or []:
                    disp = f"{c.get('label', c['id'])} ({c.get('port', '')})"
                    channels_map[disp] = c["id"]
                    ch_labels.append(disp)
                ch_combo["values"] = ch_labels
                if ch_labels and not ch_var.get():
                    ch_var.set(ch_labels[0])

                r_labels = []
                for e in opts.get("reusable_environments") or []:
                    disp = f"{e.get('name', e['id'])} ({e.get('channel_label', '')})"
                    reuse_map[disp] = (e["id"], e.get("channel", ""))
                    r_labels.append(disp)
                reuse_combo["values"] = r_labels
                if r_labels and not reuse_var.get():
                    reuse_var.set(r_labels[0])

            dlg.after(0, _apply)

        threading.Thread(target=_load_opts, daemon=True).start()

        submit_btn = tk.Button(
            btn_row, text="创建页面",
            bg=COLORS["btn_primary"], fg="#ffffff", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 9, "bold"), padx=14, pady=5, cursor="hand2",
        )
        tk.Button(
            btn_row, text="取消", command=_close_dlg,
            bg=COLORS["btn"], fg=COLORS["text"], relief="flat", bd=0,
            font=("Microsoft YaHei UI", 9), padx=12, pady=5, cursor="hand2",
        ).pack(side="right")
        submit_btn.pack(side="right", padx=(0, 8))

        def _do_submit():
            err_lbl.configure(text="")
            nm = name_var.get().strip()
            if not nm:
                err_lbl.configure(text="⚠️ 请填写页面名称")
                return
            cid = channels_map.get(ch_var.get())
            if not cid:
                err_lbl.configure(text="⚠️ 请选择节点通道")
                return
            mode = env_var.get()
            payload = {
                "name": nm,
                "channel": cid,
                "env_mode": mode,
                "start_url": url_var.get().strip(),
            }
            if mode == "reuse_account":
                meta = reuse_map.get(reuse_var.get())
                if not meta:
                    err_lbl.configure(text="⚠️ 请选择要复用的已有页面")
                    return
                payload["reuse_account_id"] = meta[0]

            submit_btn.configure(state="disabled", text="创建中...")

            def _post():
                try:
                    _http_post("/api/accounts", payload=payload, timeout=5.0)
                    st = _http_get("/api/status", timeout=3.0)

                    def _ok():
                        self.latest_data = st
                        self._render()
                        self._set_toast(f"已创建页面：{nm}")
                        _close_dlg()

                    self.root.after(0, _ok)
                except Exception as exc:
                    msg = str(exc)

                    def _fail():
                        if dlg.winfo_exists():
                            err_lbl.configure(text=f"⚠️ {msg}")
                            submit_btn.configure(state="normal", text="创建页面")

                    self.root.after(0, _fail)

            threading.Thread(target=_post, daemon=True).start()

        submit_btn.configure(command=_do_submit)
        dlg.after(80, name_entry.focus_force)

    def trigger_check_now(self) -> None:
        def _run():
            try:
                _http_post("/api/check-now")
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def open_win(self, acc_id: str) -> None:
        def _run():
            try:
                res = _http_post(f"/api/window/{acc_id}/open")
                msg = res.get("message") or "操作已执行"
            except Exception as exc:
                msg = f"操作失败：{exc}"
            self.root.after(0, lambda: self._set_toast(msg))

        threading.Thread(target=_run, daemon=True).start()

    def separate_windows(self) -> None:
        def _run():
            try:
                res = _http_post("/api/windows/separate")
                msg = res.get("message") or "已分开账号窗口"
            except Exception as exc:
                msg = f"操作失败：{exc}"
            self.root.after(0, lambda: self._set_toast(msg))

        threading.Thread(target=_run, daemon=True).start()

    def toggle_badge(self) -> None:
        self.badge_enabled = not self.badge_enabled
        if not self.badge_enabled:
            self.badge_win.withdraw()
        self._set_toast("已开启窗口身份铭牌" if self.badge_enabled else "已关闭窗口身份铭牌")

    def _build_badge_window(self) -> None:
        self.badge_win = tk.Toplevel(self.root)
        self.badge_win.overrideredirect(True)
        self.badge_win.attributes("-topmost", True)
        self.badge_win.attributes("-alpha", 0.93)
        try:
            self.badge_win.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        self.badge_label = tk.Label(
            self.badge_win,
            text="",
            bg="#0369a1",
            fg="#ffffff",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=3,
        )
        self.badge_label.pack()
        self.badge_win.withdraw()

    def _apply_badge_click_through(self) -> int:
        wid = self.badge_win.winfo_id()
        hwnd = ctypes.windll.user32.GetParent(wid) or wid
        if not self._badge_click_through_done:
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_ex = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
            self._badge_click_through_done = True
        return hwnd

    def _start_active_watcher(self) -> None:
        def _watch():
            while not self._stop_event.is_set():
                info = None
                if self.badge_enabled:
                    try:
                        info = _http_get("/api/active-window", timeout=1.5)
                    except Exception:
                        info = None
                self.root.after(0, lambda res=info: self._update_badge(res))
                self._stop_event.wait(0.45)

        threading.Thread(target=_watch, daemon=True).start()

    def _update_badge(self, info: dict | None) -> None:
        if not self.badge_enabled or not info or not info.get("active"):
            self.badge_win.withdraw()
            return
        acc_id = info.get("acc_id")
        rect = info.get("rect") or []
        if len(rect) != 4:
            self.badge_win.withdraw()
            return
        left, top, right, _bottom = rect
        win_w = right - left
        if win_w < 380:
            self.badge_win.withdraw()
            return

        d = self.latest_data or {}
        accounts = {a["id"]: a for a in (d.get("accounts") or [])}
        acc = accounts.get(acc_id)
        if not acc:
            self.badge_win.withdraw()
            return

        channels = d.get("channels") or {}
        ch = channels.get(acc.get("channel", ""), {})
        ip = ch.get("actual_ip") or ch.get("locked_ip") or "--"
        lock = "🔒" if ch.get("ip_matched") else "⚠️"
        bg = acc.get("badge_color") or "#0369a1"
        flag = acc.get("flag") or "🌐"
        txt = f"{flag} {acc.get('name', acc_id)} · {acc.get('region', '')} {ip} {lock}"

        note = ((d.get("account_notes") or {}).get(acc_id) or "").strip()
        if note:
            txt += f" · {note[:24]}"

        self.badge_win.configure(bg=bg)
        self.badge_label.configure(text=txt, bg=bg)
        self.badge_win.deiconify()
        self.badge_win.update_idletasks()
        bw = self.badge_win.winfo_reqwidth()
        bh = self.badge_win.winfo_reqheight()
        bx = max(left + 16, min(left + (win_w - bw) // 2, right - bw - 200))
        by = max(2, top + 6)
        self.badge_win.geometry(f"{bw}x{bh}+{bx}+{by}")
        try:
            hwnd = self._apply_badge_click_through()
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, int(bx), int(by), int(bw), int(bh),
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        except Exception:
            pass

    def _set_toast(self, msg: str) -> None:
        self.toast_msg = msg
        self._render()
        self.root.after(3000, self._clear_toast)

    def _clear_toast(self) -> None:
        self.toast_msg = ""
        self._render()

    def _start_poller(self) -> None:
        def _poll():
            while not self._stop_event.is_set():
                try:
                    data = _http_get("/api/status")
                    self.latest_data = data
                except Exception:
                    self.latest_data = None
                self.root.after(0, self._render)
                self._stop_event.wait(3.0)

        threading.Thread(target=_poll, daemon=True).start()

    def _blink_tick(self) -> None:
        self.blink_on = not self.blink_on
        overall = (self.latest_data or {}).get("overall", "warning")
        if overall == "alert":
            color = COLORS["alert"] if self.blink_on else COLORS["alert_dim"]
            self._paint_strip(color)
        self.root.after(650, self._blink_tick)

    def _paint_strip(self, accent_color: str) -> None:
        self.strip_frame.configure(highlightbackground=accent_color)
        self.strip_bar.configure(bg=accent_color)
        self.strip_dot.configure(fg=accent_color)

    def _status_color(self, st: str) -> str:
        if st == "ok":
            return COLORS["ok"]
        if st in ("alert", "ip_drift"):
            return COLORS["alert"]
        return COLORS["warning"]

    def _render(self) -> None:
        d = self.latest_data
        if not d:
            self._paint_strip(COLORS["warning"])
            self.hdr_dot.configure(fg=COLORS["warning"])
            self.footer_lbl.configure(
                text=self.toast_msg or "正在连接本地总控服务...",
                fg=COLORS["warning"],
            )
            return

        upd = d.get("update_info") or {}
        has_upd = bool(upd.get("has_update") and upd.get("latest_version"))
        if has_upd != self._has_update:
            self._has_update = has_upd
            if has_upd:
                self._update_url = str(upd.get("release_url") or API_BASE)
                self.update_bar.configure(text=f"⬆ 发现新版本 v{upd.get('latest_version')} · 点击前往更新")
                self.update_bar.pack(fill="x", padx=10, pady=(2, 2), before=self.cards_container)
            else:
                self.update_bar.pack_forget()
            self._layout_signature = None
        elif has_upd:
            self._update_url = str(upd.get("release_url") or API_BASE)
            self.update_bar.configure(text=f"⬆ 发现新版本 v{upd.get('latest_version')} · 点击前往更新")

        self._rebuild_dynamic_cards(d)

        overall = d.get("overall", "warning")
        ov_color = self._status_color(overall)
        if overall != "alert":
            self._paint_strip(ov_color)
        self.hdr_dot.configure(fg=ov_color)

        channels = d.get("channels") or {}
        for cid, widgets in self._ch_widgets.items():
            ch = channels.get(cid) or {}
            if not widgets.get("managed", True):
                listening = bool(ch.get("listening"))
                widgets["dot"].configure(fg=COLORS["ok"] if listening else COLORS["warning"])
                widgets["ip"].configure(text="本机端口在线" if listening else "端口未检测到")
                widgets["delay"].configure(text="--")
                continue
            widgets["dot"].configure(fg=self._status_color(ch.get("status", "unknown")))
            ip = ch.get("actual_ip") or ch.get("locked_ip") or "未知"
            tag = "🔒家宽" if ch.get("lock_mode") == "jp_residential" else "🔒"
            lock = tag if ch.get("ip_matched") else "⚠️"
            widgets["ip"].configure(text=f"出口 {ip} {lock}")
            delay_val = ch.get("delay_ms")
            widgets["delay"].configure(
                text=f"{delay_val}ms" if isinstance(delay_val, int) and delay_val > 0 else "--"
            )

        accs = {a["id"]: a for a in (d.get("accounts") or [])}
        for aid, btn in self._acc_buttons.items():
            a = accs.get(aid, {})
            short_name = a.get("name", aid).split(" ")[0]
            btn.configure(
                text=f"● {short_name}" if a.get("running") else f"○ {short_name}",
                fg="#86efac" if a.get("running") else COLORS["text"],
            )

        unmanaged = [c for c in channels.values() if not c.get("managed")]
        unmanaged_txt = (
            f"{unmanaged[0].get('label')}：{'在线' if unmanaged[0].get('listening') else '离线'}"
            if unmanaged
            else "家宽出口严锁正常"
        )

        alerts = d.get("alerts") or []
        if self.toast_msg:
            self.footer_lbl.configure(text=self.toast_msg, fg="#7dd3fc")
        elif alerts:
            self.footer_lbl.configure(text="⚠️ " + alerts[0].get("message", ""), fg="#fca5a5")
        else:
            self.footer_lbl.configure(text=f"{unmanaged_txt} · 出口严锁正常", fg=COLORS["muted"])

    def quit_app(self) -> None:
        self._stop_event.set()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    if not _acquire_single_instance_mutex():
        sys.exit(0)
    FloatingDock().run()


if __name__ == "__main__":
    main()
