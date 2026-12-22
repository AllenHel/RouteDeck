# -*- coding: utf-8 -*-
"""屏幕边缘半透明 DWM 圆角悬浮总控面板 + 紧贴 Chrome「问问 Gemini」左侧的伸缩隐藏身份竖条。"""

import ctypes
import json
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
import urllib.error
import urllib.request
import webbrowser

from PIL import Image, ImageDraw, ImageTk

from .config import PANEL_HOST, PANEL_PORT, RUNTIME_DIR
from .ui.geometry import compute_dock_rect, compute_drawer_badge_rect, compute_hover_card_rect

API_BASE = f"http://{PANEL_HOST}:{PANEL_PORT}"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MUTEX_HANDLE = None
_DOCK_POS_FILE = RUNTIME_DIR / "dock_pos.json"

COLLAPSED_W = 32
COLLAPSED_H = 138
EXPANDED_W = 314

ALPHA_COLLAPSED = 0.86
ALPHA_EXPANDED = 0.92
ALPHA_BADGE_COLLAPSED = 0.90
ALPHA_BADGE_EXPANDED = 0.95

BADGE_COLLAPSED_W = 14
BADGE_HEIGHT = 28
BADGE_DEFAULT_RESERVE = 280

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000

HOVER_DELAY_MS = 350
HOVER_CARD_W = 264

# Windows 11 DWM 圆角与边框属性
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
DWMWCP_ROUNDSMALL = 3
DWMWA_COLOR_NONE = 0xFFFFFFFE

COLORS = {
    "bg": "#0f172a",
    "card": "#17233a",
    "card_border": "#2a3b58",
    "border": "#334155",
    "text": "#f1f5f9",
    "muted": "#94a3b8",
    "ok": "#22c55e",
    "warning": "#f59e0b",
    "alert": "#ef4444",
    "alert_dim": "#7f1d1d",
    "btn": "#1f2e4a",
    "btn_hover": "#2c4166",
    "btn_primary": "#0284c7",
    "btn_primary_hover": "#0ea5e9",
    "btn_danger": "#3b1822",
    "btn_danger_hover": "#5b2131",
}

_AA_IMAGE_CACHE: dict[tuple, ImageTk.PhotoImage] = {}
_RESAMPLE_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _acquire_single_instance_mutex(name: str = "Global\\RouteDeckDock") -> bool:
    global _MUTEX_HANDLE
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        err = ctypes.windll.kernel32.GetLastError()
        _MUTEX_HANDLE = handle
        return err != 183
    except Exception:
        return True


def _hex_to_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    s = (hex_color or "#0f172a").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return (15, 23, 42, alpha)
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16), alpha)


def _hex_to_colorref(hex_color: str) -> int:
    r, g, b, _ = _hex_to_rgba(hex_color)
    return (b << 16) | (g << 8) | r


def _get_toplevel_hwnd(win: tk.Misc) -> tuple[int, bool]:
    """返回窗口真正的外层 Win32 HWND 以及是否已挂载外层父容器。"""
    wid = int(win.winfo_id())
    parent = int(ctypes.windll.user32.GetParent(wid) or 0)
    return (parent if parent else wid), bool(parent)


def _apply_dwm_round_style(
    win: tk.Misc,
    corner_pref: int = DWMWCP_ROUND,
    border_color: str | int | None = None,
) -> None:
    """启用 Windows 11 原生 DWM 抗锯齿圆角与柔和边框（彻底消除 1-bit 锯齿缺角）。"""
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        hwnd, _ = _get_toplevel_hwnd(win)
        dwm = ctypes.windll.dwmapi
        pref_val = ctypes.c_int(int(corner_pref))
        dwm.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref_val), ctypes.sizeof(pref_val)
        )
        if border_color is not None:
            col_val = (
                int(border_color)
                if isinstance(border_color, int)
                else _hex_to_colorref(border_color)
            )
            c_col = ctypes.c_uint32(col_val)
            dwm.DwmSetWindowAttribute(
                hwnd, DWMWA_BORDER_COLOR, ctypes.byref(c_col), ctypes.sizeof(c_col)
            )
    except Exception:
        pass


def _render_aa_rounded_rect(
    w: int,
    h: int,
    radius: int,
    bg_parent: str,
    fill: str,
    border: str = "",
    border_w: int = 1,
    scale: int = 4,
) -> ImageTk.PhotoImage:
    """使用 Pillow 4x 超采样生成丝滑抗锯齿圆角底图。"""
    iw = max(8, int(w))
    ih = max(8, int(h))
    r = max(1, min(int(radius), iw // 2, ih // 2))
    key = ("rect", iw, ih, r, bg_parent, fill, border, int(border_w))
    cached = _AA_IMAGE_CACHE.get(key)
    if cached is not None:
        return cached

    s = max(2, int(scale))
    img = Image.new("RGBA", (iw * s, ih * s), _hex_to_rgba(bg_parent, 255))
    draw = ImageDraw.Draw(img)
    outline_rgba = _hex_to_rgba(border, 255) if border else None
    bw = max(1, int(border_w) * s) if border else 0
    draw.rounded_rectangle(
        [0, 0, iw * s - 1, ih * s - 1],
        radius=r * s,
        fill=_hex_to_rgba(fill, 255),
        outline=outline_rgba,
        width=bw,
    )
    resized = img.resize((iw, ih), _RESAMPLE_LANCZOS)
    photo = ImageTk.PhotoImage(resized)
    if len(_AA_IMAGE_CACHE) > 256:
        _AA_IMAGE_CACHE.clear()
    _AA_IMAGE_CACHE[key] = photo
    return photo


def _render_aa_status_dot(
    size: int,
    bg_parent: str,
    dot_color: str,
    glow_alpha: int = 68,
    scale: int = 4,
) -> ImageTk.PhotoImage:
    """使用 Pillow 4x 超采样绘制带柔和微光晕的状态灯珠。"""
    sz = max(12, int(size))
    key = ("dot", sz, bg_parent, dot_color, glow_alpha)
    cached = _AA_IMAGE_CACHE.get(key)
    if cached is not None:
        return cached

    s = max(2, int(scale))
    img = Image.new("RGBA", (sz * s, sz * s), _hex_to_rgba(bg_parent, 255))
    overlay = Image.new("RGBA", (sz * s, sz * s), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    pad_outer = 1 * s
    odraw.ellipse(
        [pad_outer, pad_outer, sz * s - pad_outer - 1, sz * s - pad_outer - 1],
        fill=_hex_to_rgba(dot_color, glow_alpha),
    )
    pad_inner = max(3, sz // 4) * s
    odraw.ellipse(
        [pad_inner, pad_inner, sz * s - pad_inner - 1, sz * s - pad_inner - 1],
        fill=_hex_to_rgba(dot_color, 255),
    )
    composed = Image.alpha_composite(img, overlay).resize((sz, sz), _RESAMPLE_LANCZOS)
    photo = ImageTk.PhotoImage(composed)
    if len(_AA_IMAGE_CACHE) > 256:
        _AA_IMAGE_CACHE.clear()
    _AA_IMAGE_CACHE[key] = photo
    return photo


class RoundButton(tk.Canvas):
    """4x 超采样抗锯齿圆角画布按钮，支持悬停高亮与动态更新。"""

    def __init__(
        self,
        parent: tk.Misc,
        text: str = "",
        command=None,
        bg_parent: str = COLORS["bg"],
        fill: str = COLORS["btn"],
        hover_fill: str = COLORS["btn_hover"],
        fg: str = COLORS["text"],
        border: str = "",
        radius: int = 8,
        font=("Microsoft YaHei UI", 8, "bold"),
        height: int = 26,
        width: int = 72,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=bg_parent,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._text = text
        self._command = command
        self._bg_parent = bg_parent
        self._fill = fill
        self._hover_fill = hover_fill
        self._fg = fg
        self._border = border
        self._radius = radius
        self._font = font
        self._hovered = False
        self._pressed = False
        self._photo_ref = None

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _e=None) -> None:
        self._pressed = True
        self._redraw()

    def _on_release(self, event=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._redraw()
        if was_pressed and callable(self._command):
            w = self.winfo_width()
            h = self.winfo_height()
            if event is None or (0 <= event.x <= w and 0 <= event.y <= h):
                self._command()

    def configure(self, cnf=None, **kw):
        changed = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            changed = True
        if "fg" in kw:
            self._fg = str(kw.pop("fg"))
            changed = True
        if "bg" in kw:
            self._fill = str(kw.pop("bg"))
            changed = True
        if "hover_bg" in kw:
            self._hover_fill = str(kw.pop("hover_bg"))
            changed = True
        if "border" in kw:
            self._border = str(kw.pop("border"))
            changed = True
        if kw or cnf:
            super().configure(cnf or {}, **kw)
        if changed:
            self._redraw()

    config = configure

    def _redraw(self) -> None:
        w = max(self.winfo_width(), int(self["width"]) if str(self["width"]).isdigit() else 24)
        h = max(self.winfo_height(), int(self["height"]) if str(self["height"]).isdigit() else 24)
        self.delete("all")
        fill_col = self._hover_fill if (self._hovered or self._pressed) else self._fill
        photo = _render_aa_rounded_rect(
            w, h, self._radius, self._bg_parent, fill_col, border=self._border, border_w=1
        )
        self._photo_ref = photo
        self.create_image(0, 0, image=photo, anchor="nw")
        self.create_text(
            w / 2.0,
            h / 2.0,
            text=self._text,
            fill=self._fg,
            font=self._font,
            anchor="center",
        )


def _make_round_card(
    parent: tk.Misc,
    parent_bg: str = COLORS["bg"],
    fill: str = COLORS["card"],
    border: str = COLORS["card_border"],
    radius: int = 12,
    padx: int = 10,
    pady: int = 7,
) -> tuple[tk.Canvas, tk.Frame]:
    """创建带 4x 超采样平滑圆角底板的分区卡片容器。"""
    canvas = tk.Canvas(parent, bg=parent_bg, highlightthickness=0, bd=0)
    inner = tk.Frame(canvas, bg=fill)
    win_id = canvas.create_window(padx, pady, window=inner, anchor="nw")

    def _sync_layout(_evt=None) -> None:
        inner.update_idletasks()
        cw = max(canvas.winfo_width(), 60)
        ih = inner.winfo_reqheight() + pady * 2
        if int(canvas.cget("height") or 0) != ih:
            canvas.configure(height=ih)
        canvas.itemconfigure(win_id, width=max(20, cw - padx * 2))
        canvas.delete("card_bg")
        photo = _render_aa_rounded_rect(cw, ih, radius, parent_bg, fill, border=border, border_w=1)
        canvas._card_photo_ref = photo  # type: ignore[attr-defined]
        canvas.create_image(0, 0, image=photo, anchor="nw", tags="card_bg")
        canvas.tag_lower("card_bg")

    inner.bind("<Configure>", _sync_layout)
    canvas.bind("<Configure>", _sync_layout)
    return canvas, inner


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
        self.root.attributes("-alpha", ALPHA_EXPANDED)
        try:
            self.root.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        self.root.configure(bg=COLORS["bg"])

        self.pinned = False
        self.expanded = False
        self.blink_on = True
        self.badge_enabled = True
        self.latest_data: dict | None = None
        self.toast_msg: str = ""
        self._stop_event = threading.Event()
        self._drag_start_x = 0
        self._drag_start_y = 0
        self._drag_orig_x = 0
        self._drag_orig_y = 0
        self._dragging = False
        self._panel_dragging = False
        self._panel_pos = (0, 0)
        self._expand_ts = 0.0
        self._badge_styled_hwnd: int = 0
        self._dialog_open = False
        self._menu_open = False
        self._has_update = False
        self._update_url = API_BASE
        self._add_dialog: tk.Toplevel | None = None
        self._popup_menu: tk.Toplevel | None = None

        # 顶部贴近 Chrome「问问 Gemini」左侧的伸缩隐藏竖条状态
        self._badge_expanded = False
        self._badge_anim_w = BADGE_COLLAPSED_W
        self._badge_target_w = BADGE_COLLAPSED_W
        self._badge_full_w = 240
        self._badge_anim_job = None
        self._badge_collapse_job = None
        self._badge_right_reserve = BADGE_DEFAULT_RESERVE
        self._badge_last_rect: list[int] | None = None
        self._badge_color = "#0369a1"
        self._badge_text = ""
        self._badge_drag_x = 0
        self._badge_drag_reserve = BADGE_DEFAULT_RESERVE
        self._badge_dragging = False
        self._badge_photo_ref = None
        self._strip_dot_ref = None

        self._layout_signature: tuple | None = None
        self._ch_widgets: dict[str, dict] = {}
        self._acc_buttons: dict[str, RoundButton] = {}
        self._expanded_h = 310
        self._hover_win: tk.Toplevel | None = None
        self._hover_styled_hwnd: int = 0
        self._hover_job = None
        self._hover_acc_id: str | None = None

        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        self.anchor_x, self.anchor_y = self._load_dock_pos()
        self.side = "right" if (self.anchor_x + COLLAPSED_W / 2.0) >= (self.screen_w / 2.0) else "left"

        self._build_ui()
        self._build_badge_window()
        self._apply_geometry(expanded=False)
        self._bind_events()
        self._ensure_topmost()
        self._start_poller()
        self._start_active_watcher()
        self._blink_tick()
        self._topmost_tick()

    def _load_dock_pos(self) -> tuple[int, int]:
        default_x = max(4, self.screen_w - COLLAPSED_W - 4)
        default_y = max(4, int(self.screen_h * 0.26))
        try:
            if _DOCK_POS_FILE.exists():
                raw = json.loads(_DOCK_POS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    x = int(raw.get("x", default_x))
                    y = int(raw.get("y", default_y))
                    cx = max(4, min(x, max(4, self.screen_w - COLLAPSED_W - 4)))
                    cy = max(4, min(y, max(4, self.screen_h - COLLAPSED_H - 4)))
                    return cx, cy
        except Exception:
            pass
        return default_x, default_y

    def _save_dock_pos(self) -> None:
        try:
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            payload = {"x": int(self.anchor_x), "y": int(self.anchor_y)}
            _DOCK_POS_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _build_ui(self) -> None:
        # 1. 收起态：极简深蓝灰半透明小竖条（无粗黄外框）
        self.strip_frame = tk.Frame(self.root, bg=COLORS["bg"])
        self.strip_canvas = tk.Canvas(
            self.strip_frame, width=COLLAPSED_W, height=COLLAPSED_H,
            bg=COLORS["bg"], highlightthickness=0, bd=0, cursor="hand2",
        )
        self.strip_canvas.pack(fill="both", expand=True)
        self._strip_accent = COLORS["ok"]
        self._draw_strip_canvas()

        # 2. 展开态：DWM 原生圆角 + 半透明玻璃感面板（全功能面板直出，免右键，顶栏可拖动并带收起按钮）
        self.panel_frame = tk.Frame(self.root, bg=COLORS["bg"], highlightthickness=0, bd=0)

        hdr = tk.Frame(self.panel_frame, bg=COLORS["bg"], cursor="fleur")
        hdr.pack(fill="x", padx=11, pady=(10, 5))
        self.hdr_frame = hdr
        self.hdr_dot = tk.Label(
            hdr, text="●", bg=COLORS["bg"], fg=COLORS["ok"], font=("Microsoft YaHei UI", 10), cursor="fleur"
        )
        self.hdr_dot.pack(side="left")
        self.hdr_title = tk.Label(
            hdr, text="RouteDeck", bg=COLORS["bg"], fg=COLORS["text"],
            font=("Microsoft YaHei UI", 10, "bold"), cursor="fleur",
        )
        self.hdr_title.pack(side="left", padx=(4, 0))

        self.btn_collapse = RoundButton(
            hdr, text="—", command=self._collapse,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["muted"], radius=7, font=("Microsoft YaHei UI", 8, "bold"), width=24, height=23,
        )
        self.btn_collapse.pack(side="right")

        self.btn_open_dash = RoundButton(
            hdr, text="总控台", command=self.open_dashboard,
            bg_parent=COLORS["bg"], fill=COLORS["btn_primary"], hover_fill=COLORS["btn_primary_hover"],
            fg="#ffffff", radius=7, font=("Microsoft YaHei UI", 8, "bold"), width=52, height=23,
        )
        self.btn_open_dash.pack(side="right", padx=(0, 4))

        self.btn_side = RoundButton(
            hdr, text="⇄", command=self.toggle_side,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["muted"], radius=7, font=("Microsoft YaHei UI", 9, "bold"), width=24, height=23,
        )
        self.btn_side.pack(side="right", padx=(0, 4))

        self.btn_pin = RoundButton(
            hdr, text="📌", command=self.toggle_pin,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["muted"], radius=7, font=("Segoe UI Emoji", 8), width=24, height=23,
        )
        self.btn_pin.pack(side="right", padx=(0, 4))

        # 更新提醒圆角横条（默认隐藏）
        self.update_bar = RoundButton(
            self.panel_frame, text="", command=lambda: webbrowser.open(self._update_url),
            bg_parent=COLORS["bg"], fill="#0c4a6e", hover_fill="#0369a1",
            fg="#bae6fd", border="#38bdf8", radius=8, font=("Microsoft YaHei UI", 8, "bold"),
            width=292, height=24,
        )

        # 动态受控通道与账号卡片区
        self.cards_container = tk.Frame(self.panel_frame, bg=COLORS["bg"])
        self.cards_container.pack(fill="x")

        # 主快捷操作行（圆角按钮）
        quick_row = tk.Frame(self.panel_frame, bg=COLORS["bg"])
        quick_row.pack(fill="x", padx=10, pady=(5, 4))
        quick_row.columnconfigure(0, weight=1)
        quick_row.columnconfigure(1, weight=1)
        self.btn_add_page = RoundButton(
            quick_row, text="＋ 新增页面", command=self.open_add_page_dialog,
            bg_parent=COLORS["bg"], fill=COLORS["btn_primary"], hover_fill=COLORS["btn_primary_hover"],
            fg="#ffffff", radius=9, font=("Microsoft YaHei UI", 8, "bold"), width=140, height=27,
        )
        self.btn_add_page.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.btn_clash = RoundButton(
            quick_row, text="简易 Clash", command=self.open_clash_workbench,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg="#7dd3fc", border=COLORS["card_border"], radius=9, font=("Microsoft YaHei UI", 8, "bold"),
            width=140, height=27,
        )
        self.btn_clash.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        # 常用功能工具格（圆角工具区卡片：2 行 × 3 列全部直出）
        tools_card, tools_inner = _make_round_card(
            self.panel_frame,
            parent_bg=COLORS["bg"],
            fill=COLORS["card"],
            border=COLORS["card_border"],
            radius=11,
            padx=8,
            pady=7,
        )
        tools_card.pack(fill="x", padx=10, pady=(2, 4))
        for col in range(3):
            tools_inner.columnconfigure(col, weight=1)

        self.btn_sep = RoundButton(
            tools_inner, text="分开窗口", command=self.separate_windows,
            bg_parent=COLORS["card"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["text"], radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_sep.grid(row=0, column=0, sticky="ew", padx=2, pady=(0, 4))

        self.btn_check = RoundButton(
            tools_inner, text="立即巡检", command=self.trigger_check_now,
            bg_parent=COLORS["card"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["text"], radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_check.grid(row=0, column=1, sticky="ew", padx=2, pady=(0, 4))

        self.btn_sync = RoundButton(
            tools_inner, text="同步订阅", command=self.sync_subscription,
            bg_parent=COLORS["card"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["text"], radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_sync.grid(row=0, column=2, sticky="ew", padx=2, pady=(0, 4))

        self.btn_update = RoundButton(
            tools_inner, text="检查更新", command=self.check_update_now,
            bg_parent=COLORS["card"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["text"], radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_update.grid(row=1, column=0, sticky="ew", padx=2)

        self.btn_badge_toggle = RoundButton(
            tools_inner, text="铭牌:开", command=self.toggle_badge,
            bg_parent=COLORS["card"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg="#86efac", radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_badge_toggle.grid(row=1, column=1, sticky="ew", padx=2)

        self.btn_quit = RoundButton(
            tools_inner, text="退出", command=self.quit_app,
            bg_parent=COLORS["card"], fill=COLORS["btn_danger"], hover_fill=COLORS["btn_danger_hover"],
            fg="#fca5a5", radius=7, font=("Microsoft YaHei UI", 8), width=84, height=24,
        )
        self.btn_quit.grid(row=1, column=2, sticky="ew", padx=2)

        self.footer_lbl = tk.Label(
            self.panel_frame, text="正在连接本地总控服务...", bg=COLORS["bg"], fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8), anchor="w", wraplength=290, justify="left",
        )
        self.footer_lbl.pack(fill="x", padx=12, pady=(2, 8))

    def _draw_strip_canvas(self) -> None:
        c = self.strip_canvas
        c.delete("all")
        accent = self._strip_accent
        dot_img = _render_aa_status_dot(14, COLORS["bg"], accent, glow_alpha=75)
        self._strip_dot_ref = dot_img
        cx = COLLAPSED_W / 2.0
        c.create_image(cx, 20, image=dot_img, anchor="center")
        for idx, ch in enumerate(("代", "理", "总", "控")):
            c.create_text(
                cx, 46 + idx * 23, text=ch, fill="#e2e8f0",
                font=("Microsoft YaHei UI", 9, "bold"),
            )

    def _rebuild_dynamic_cards(self, data: dict) -> None:
        """按服务下发的受控通道与 Chrome 页面动态构建圆角卡片与按钮。"""
        channels = data.get("channels") or {}
        accounts = [
            a for a in (data.get("accounts") or [])
            if a.get("kind") == "chrome" or (a.get("kind") == "app" and a.get("executable_path"))
        ]
        bound_unmanaged = {a.get("channel") for a in accounts if a.get("channel")}
        visible_cids = [
            cid for cid, c in channels.items()
            if c.get("managed") or cid in bound_unmanaged
        ]
        timers_map = data.get("account_timers") or {}
        ch_timer_counts = []
        for cid in visible_cids:
            cnt = sum(len(timers_map.get(a["id"]) or []) for a in accounts if a.get("channel") == cid)
            ch_timer_counts.append((cid, min(cnt, 3)))
        sig = (
            tuple((cid, channels[cid].get("label"), channels[cid].get("port")) for cid in visible_cids),
            tuple((a["id"], a.get("name"), a.get("channel")) for a in accounts),
            tuple(ch_timer_counts),
        )
        if sig == self._layout_signature:
            return
        self._layout_signature = sig
        self._hide_hover_card()

        for child in self.cards_container.winfo_children():
            child.destroy()
        self._ch_widgets.clear()
        self._acc_buttons.clear()

        total_btn_rows = 0
        total_timer_lines = 0
        for cid in visible_cids:
            ch = channels[cid]
            card_canvas, card = _make_round_card(
                self.cards_container,
                parent_bg=COLORS["bg"],
                fill=COLORS["card"],
                border=COLORS["card_border"],
                radius=12,
                padx=10,
                pady=7,
            )
            card_canvas.pack(fill="x", padx=10, pady=3)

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
            ip_lbl.pack(fill="x", pady=(2, 5))

            ch_accs = [a for a in accounts if a.get("channel") == cid]
            if ch_accs:
                for row_start in range(0, len(ch_accs), 2):
                    chunk = ch_accs[row_start:row_start + 2]
                    total_btn_rows += 1
                    btns_row = tk.Frame(card, bg=COLORS["card"])
                    btns_row.pack(fill="x", pady=(0, 4 if row_start + 2 < len(ch_accs) else 0))
                    btns_row.columnconfigure(0, weight=1)
                    if len(chunk) > 1:
                        btns_row.columnconfigure(1, weight=1)
                    for i, acc in enumerate(chunk):
                        aid = acc["id"]
                        btn = RoundButton(
                            btns_row,
                            text=acc.get("name", aid),
                            command=lambda x=aid: self.open_win(x),
                            bg_parent=COLORS["card"],
                            fill=COLORS["btn"],
                            hover_fill=COLORS["btn_hover"],
                            fg=COLORS["text"],
                            radius=7,
                            font=("Microsoft YaHei UI", 8, "bold"),
                            width=128,
                            height=24,
                        )
                        btn.grid(row=0, column=i, sticky="ew", padx=(0, 4 if i == 0 and len(chunk) > 1 else 0))
                        btn.bind("<Enter>", lambda _e, x=aid, w=btn: self._schedule_hover_card(x, w), add="+")
                        btn.bind("<Leave>", lambda _e: self._hide_hover_card(), add="+")
                        btn.bind("<ButtonPress-1>", lambda _e: self._hide_hover_card(), add="+")
                        self._acc_buttons[aid] = btn
            else:
                total_btn_rows += 1

            ch_timer_cnt = sum(len(timers_map.get(a["id"]) or []) for a in ch_accs)
            timer_lbl = None
            if ch_timer_cnt > 0:
                show_lines = min(ch_timer_cnt, 3)
                total_timer_lines += show_lines
                timer_lbl = tk.Label(
                    card,
                    text="",
                    bg=COLORS["card"],
                    fg="#7dd3fc",
                    font=("Microsoft YaHei UI", 7),
                    anchor="w",
                    justify="left",
                    wraplength=272,
                )
                timer_lbl.pack(fill="x", pady=(4, 0))

            self._ch_widgets[cid] = {
                "dot": dot,
                "ip": ip_lbl,
                "delay": delay_lbl,
                "timer": timer_lbl,
                "managed": bool(ch.get("managed")),
            }

        calc_h = 188 + len(visible_cids) * 60 + total_btn_rows * 30 + total_timer_lines * 16 + (30 if self._has_update else 0)
        self._expanded_h = min(max(265, calc_h), int(self.screen_h * 0.84))
        if self.expanded:
            self._apply_geometry(expanded=True)

    def _ensure_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", True)
            self.root.lift()
            hwnd, _ = _get_toplevel_hwnd(self.root)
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
        x, y, w, h = compute_dock_rect(
            self.anchor_x,
            self.anchor_y,
            expanded,
            self.screen_w,
            self.screen_h,
            collapsed_w=COLLAPSED_W,
            collapsed_h=COLLAPSED_H,
            expanded_w=EXPANDED_W,
            expanded_h=self._expanded_h,
        )
        if expanded:
            self._panel_pos = (x, y)
            self.strip_frame.pack_forget()
            self.panel_frame.pack(fill="both", expand=True)
            self.root.attributes("-alpha", ALPHA_EXPANDED)
            border_col = COLORS["card_border"]
        else:
            self.anchor_x, self.anchor_y = x, y
            self.panel_frame.pack_forget()
            self.strip_frame.pack(fill="both", expand=True)
            self._draw_strip_canvas()
            self.root.attributes("-alpha", ALPHA_COLLAPSED)
            border_col = COLORS["border"]
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.update_idletasks()
        try:
            hwnd, _ = _get_toplevel_hwnd(self.root)
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, int(x), int(y), int(w), int(h), SWP_NOACTIVATE
            )
            _apply_dwm_round_style(self.root, corner_pref=DWMWCP_ROUND, border_color=border_col)
        except Exception:
            pass

    def _bind_strip_recursive(self, widget) -> None:
        widget.bind("<ButtonPress-1>", self._on_strip_press)
        widget.bind("<B1-Motion>", self._on_strip_drag)
        widget.bind("<ButtonRelease-1>", self._on_strip_release)
        widget.bind("<Button-3>", self._show_menu)
        for child in widget.winfo_children():
            self._bind_strip_recursive(child)

    def _bind_events(self) -> None:
        for drag_w in (self.hdr_frame, self.hdr_dot, self.hdr_title):
            drag_w.bind("<ButtonPress-1>", self._on_panel_press)
            drag_w.bind("<B1-Motion>", self._on_panel_drag)
            drag_w.bind("<ButtonRelease-1>", self._on_panel_release)
        self.root.bind("<FocusOut>", self._on_panel_focus_out)
        self.root.bind("<Escape>", lambda _e: self._collapse())
        self.root.bind("<Button-3>", self._show_menu)
        self.root.bind_all("<Button-3>", self._on_global_right_click)
        self._bind_strip_recursive(self.strip_frame)

    def _on_strip_press(self, event) -> None:
        self._hide_hover_card()
        self._drag_start_x = event.x_root
        self._drag_start_y = event.y_root
        self._drag_orig_x = self.anchor_x
        self._drag_orig_y = self.anchor_y
        self._dragging = False

    def _on_strip_drag(self, event) -> None:
        dx = event.x_root - self._drag_start_x
        dy = event.y_root - self._drag_start_y
        if abs(dx) > 4 or abs(dy) > 4 or self._dragging:
            self._dragging = True
            nx = max(4, min(self._drag_orig_x + dx, max(4, self.screen_w - COLLAPSED_W - 4)))
            ny = max(4, min(self._drag_orig_y + dy, max(4, self.screen_h - COLLAPSED_H - 4)))
            self.anchor_x = int(nx)
            self.anchor_y = int(ny)
            self.root.geometry(f"{COLLAPSED_W}x{COLLAPSED_H}+{self.anchor_x}+{self.anchor_y}")

    def _on_strip_release(self, _event) -> None:
        if self._dragging:
            self.side = "right" if (self.anchor_x + COLLAPSED_W / 2.0) >= (self.screen_w / 2.0) else "left"
            self._save_dock_pos()
        elif not self.expanded:
            self._expand()
        self._dragging = False

    def _on_panel_press(self, event) -> None:
        self._hide_hover_card()
        self._drag_start_x = event.x_root
        self._drag_start_y = event.y_root
        self._drag_orig_x = self.root.winfo_x()
        self._drag_orig_y = self.root.winfo_y()
        self._panel_dragging = False

    def _on_panel_drag(self, event) -> None:
        dx = event.x_root - self._drag_start_x
        dy = event.y_root - self._drag_start_y
        if abs(dx) > 3 or abs(dy) > 3 or self._panel_dragging:
            self._panel_dragging = True
            nx = max(6, min(self._drag_orig_x + dx, max(6, self.screen_w - EXPANDED_W - 6)))
            ny = max(6, min(self._drag_orig_y + dy, max(6, self.screen_h - self._expanded_h - 6)))
            self._panel_pos = (int(nx), int(ny))
            self.root.geometry(f"{EXPANDED_W}x{self._expanded_h}+{int(nx)}+{int(ny)}")

    def _on_panel_release(self, _event) -> None:
        if self._panel_dragging:
            nx, ny = self._panel_pos
            self.side = "right" if (nx + EXPANDED_W / 2.0) >= (self.screen_w / 2.0) else "left"
            raw_ax = (nx + EXPANDED_W - COLLAPSED_W) if self.side == "right" else nx
            self.anchor_x = max(4, min(int(raw_ax), max(4, self.screen_w - COLLAPSED_W - 4)))
            self.anchor_y = max(4, min(int(ny), max(4, self.screen_h - COLLAPSED_H - 4)))
            self._save_dock_pos()
        self._panel_dragging = False

    def _focus_panel_safely(self) -> None:
        if not self.expanded:
            return
        try:
            self.root.focus_force()
        except Exception:
            pass

    def _on_panel_focus_out(self, _e=None) -> None:
        def _chk() -> None:
            if (
                not self.expanded
                or self.pinned
                or self._dialog_open
                or self._menu_open
                or self._panel_dragging
            ):
                return
            if (time.monotonic() - self._expand_ts) <= 0.3:
                return
            try:
                focused = self.root.focus_get()
                if focused is not None and focused.winfo_toplevel() == self.root:
                    return
            except Exception:
                pass
            self._collapse()

        try:
            self.root.after(90, _chk)
        except Exception:
            pass

    def _expand(self) -> None:
        self._expand_ts = time.monotonic()
        self._apply_geometry(expanded=True)
        self.root.after(20, self._focus_panel_safely)

    def _collapse(self) -> None:
        self._hide_hover_card()
        if self.expanded:
            self._apply_geometry(expanded=False)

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

    def _show_menu(self, event) -> None:
        self._hide_hover_card()
        self._close_popup_menu()
        self._menu_open = True

        menu_win = tk.Toplevel(self.root)
        self._popup_menu = menu_win
        menu_win.overrideredirect(True)
        menu_win.attributes("-topmost", True)
        menu_win.attributes("-alpha", 0.94)
        try:
            menu_win.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        menu_win.configure(bg=COLORS["card"])

        box = tk.Frame(menu_win, bg=COLORS["card"], padx=5, pady=5)
        box.pack(fill="both", expand=True)

        items = [
            ("＋ 新增页面", self.open_add_page_dialog, False),
            ("简易 Clash 工作台", self.open_clash_workbench, False),
            ("打开完整总控面板", self.open_dashboard, False),
            ("同步最新订阅节点", self.sync_subscription, False),
            ("检查软件更新", self.check_update_now, False),
            ("一键分开账号窗口", self.separate_windows, False),
            ("立即巡检刷新", self.trigger_check_now, False),
            ("开启/关闭窗口身份竖条", self.toggle_badge, False),
            ("切换左/右侧停靠", self.toggle_side, False),
            None,
            ("退出悬浮条", self.quit_app, True),
        ]

        def _invoke(cb):
            self._close_popup_menu()
            cb()

        for item in items:
            if item is None:
                tk.Frame(box, bg=COLORS["card_border"], height=1).pack(fill="x", padx=6, pady=4)
                continue
            label, cb, is_danger = item
            fg_col = "#fca5a5" if is_danger else COLORS["text"]
            btn = tk.Label(
                box, text=label, bg=COLORS["card"], fg=fg_col,
                font=("Microsoft YaHei UI", 9), anchor="w", padx=12, pady=5, cursor="hand2",
            )
            btn.pack(fill="x")
            btn.bind("<Enter>", lambda _e, w=btn: w.configure(bg="#1e3a5f"))
            btn.bind("<Leave>", lambda _e, w=btn: w.configure(bg=COLORS["card"]))
            btn.bind("<Button-1>", lambda _e, fn=cb: _invoke(fn))

        menu_win.update_idletasks()
        mw = max(176, menu_win.winfo_reqwidth())
        mh = menu_win.winfo_reqheight()
        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        px = min(max(8, int(event.x_root)), max(8, self.screen_w - mw - 8))
        py = min(max(8, int(event.y_root)), max(8, self.screen_h - mh - 8))
        menu_win.geometry(f"{mw}x{mh}+{px}+{py}")
        menu_win.update_idletasks()
        _apply_dwm_round_style(menu_win, corner_pref=DWMWCP_ROUND, border_color=COLORS["card_border"])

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

    def sync_subscription(self) -> None:
        def _run():
            try:
                res = _http_post("/api/sync-subscription", timeout=15.0)
                st = _http_get("/api/status", timeout=3.0)
                msg = str(res.get("message") or "订阅同步完成")

                def _ok():
                    self.latest_data = st
                    self._set_toast(msg)

                self.root.after(0, _ok)
            except Exception as exc:
                self.root.after(0, lambda m=f"同步失败：{exc}": self._set_toast(m))

        threading.Thread(target=_run, daemon=True).start()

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
        self.anchor_x = (self.screen_w - COLLAPSED_W - 4) if self.side == "right" else 4
        self._save_dock_pos()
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
        dlg.attributes("-alpha", 0.96)
        dlg.resizable(False, False)

        w, h = 348, 398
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

        RoundButton(
            ch_row, text="＋ 新节点", command=_goto_add_node,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg="#7dd3fc", radius=7, font=("Microsoft YaHei UI", 8, "bold"), width=74, height=25,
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
                dlg.geometry(f"{w}x442+{sx}+{sy}")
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

        submit_busy = [False]
        submit_btn = RoundButton(
            btn_row, text="创建页面", command=lambda: _do_submit(),
            bg_parent=COLORS["bg"], fill=COLORS["btn_primary"], hover_fill=COLORS["btn_primary_hover"],
            fg="#ffffff", radius=8, font=("Microsoft YaHei UI", 9, "bold"), width=88, height=28,
        )
        RoundButton(
            btn_row, text="取消", command=_close_dlg,
            bg_parent=COLORS["bg"], fill=COLORS["btn"], hover_fill=COLORS["btn_hover"],
            fg=COLORS["text"], radius=8, font=("Microsoft YaHei UI", 9), width=68, height=28,
        ).pack(side="right")
        submit_btn.pack(side="right", padx=(0, 8))

        def _do_submit():
            if submit_busy[0]:
                return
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

            submit_busy[0] = True
            submit_btn.configure(text="创建中...")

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
                        submit_busy[0] = False
                        if dlg.winfo_exists():
                            err_lbl.configure(text=f"⚠️ {msg}")
                            submit_btn.configure(text="创建页面")

                    self.root.after(0, _fail)

            threading.Thread(target=_post, daemon=True).start()

        dlg.after(80, name_entry.focus_force)

    def trigger_check_now(self) -> None:
        def _run():
            try:
                _http_post("/api/check-now")
                self.root.after(0, lambda: self._set_toast("巡检刷新已完成"))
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
        self.btn_badge_toggle.configure(
            text="铭牌:开" if self.badge_enabled else "铭牌:关",
            fg="#86efac" if self.badge_enabled else COLORS["muted"],
        )
        self._set_toast("已开启窗口身份竖条" if self.badge_enabled else "已关闭窗口身份竖条")

    def _build_badge_window(self) -> None:
        self.badge_win = tk.Toplevel(self.root)
        self.badge_win.overrideredirect(True)
        self.badge_win.attributes("-topmost", True)
        self.badge_win.attributes("-alpha", ALPHA_BADGE_COLLAPSED)
        try:
            self.badge_win.wm_attributes("-toolwindow", True)
        except Exception:
            pass
        self.badge_canvas = tk.Canvas(
            self.badge_win,
            width=BADGE_COLLAPSED_W,
            height=BADGE_HEIGHT,
            bg="#0369a1",
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.badge_canvas.pack(fill="both", expand=True)
        self.badge_canvas.bind("<Enter>", self._on_badge_enter)
        self.badge_canvas.bind("<Leave>", self._on_badge_leave)
        self.badge_canvas.bind("<ButtonPress-1>", self._on_badge_press)
        self.badge_canvas.bind("<B1-Motion>", self._on_badge_drag)
        self.badge_canvas.bind("<ButtonRelease-1>", self._on_badge_release)
        self.badge_win.withdraw()

    def _apply_badge_nonactivate_style(self) -> int:
        self.badge_win.update_idletasks()
        hwnd, has_parent = _get_toplevel_hwnd(self.badge_win)
        if has_parent and hwnd != self._badge_styled_hwnd:
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_ex = ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
            self._badge_styled_hwnd = hwnd
        return hwnd

    def _draw_badge_canvas(self, w: int, h: int) -> None:
        c = self.badge_canvas
        c.configure(width=w, height=h, bg=self._badge_color)
        c.delete("all")
        photo = _render_aa_rounded_rect(
            w, h, 7, self._badge_color, self._badge_color, border="#cbd5e1", border_w=1
        )
        self._badge_photo_ref = photo
        c.create_image(0, 0, image=photo, anchor="nw")
        # 右端保留极细居中竖纹手柄，贴合问问 Gemini 按钮左侧弧边
        grip_x = w - max(5, BADGE_COLLAPSED_W // 2)
        c.create_line(grip_x, 8, grip_x, h - 8, fill="#f8fafc", width=2, capstyle="round")
        if w > BADGE_COLLAPSED_W + 28 and self._badge_text:
            c.create_text(
                10,
                h / 2.0,
                text=self._badge_text,
                fill="#ffffff",
                font=("Microsoft YaHei UI", 9, "bold"),
                anchor="w",
            )

    def _position_badge(self, width: int) -> None:
        if not self._badge_last_rect:
            return
        bx, by, bw, bh = compute_drawer_badge_rect(
            self._badge_last_rect,
            expanded=(width > BADGE_COLLAPSED_W),
            expanded_w=width,
            platform_name="windows",
            right_reserve=self._badge_right_reserve,
            collapsed_w=BADGE_COLLAPSED_W,
            height=BADGE_HEIGHT,
        )
        if width <= BADGE_COLLAPSED_W:
            bw = BADGE_COLLAPSED_W
        self._draw_badge_canvas(bw, bh)
        self.badge_win.geometry(f"{bw}x{bh}+{bx}+{by}")
        self.badge_win.update_idletasks()
        try:
            hwnd = self._apply_badge_nonactivate_style()
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, int(bx), int(by), int(bw), int(bh),
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            _apply_dwm_round_style(self.badge_win, corner_pref=DWMWCP_ROUNDSMALL, border_color=DWMWA_COLOR_NONE)
        except Exception:
            pass

    def _step_badge_anim(self) -> None:
        self._badge_anim_job = None
        diff = self._badge_target_w - self._badge_anim_w
        if abs(diff) <= 3:
            self._badge_anim_w = self._badge_target_w
            self.badge_win.attributes(
                "-alpha", ALPHA_BADGE_EXPANDED if self._badge_expanded else ALPHA_BADGE_COLLAPSED
            )
            self._position_badge(self._badge_anim_w)
            return
        step = max(4, int(abs(diff) * 0.36))
        self._badge_anim_w += step if diff > 0 else -step
        self._position_badge(self._badge_anim_w)
        self._badge_anim_job = self.root.after(16, self._step_badge_anim)

    def _animate_badge_to(self, expand: bool) -> None:
        self._badge_expanded = expand
        self._badge_target_w = self._badge_full_w if expand else BADGE_COLLAPSED_W
        if self._badge_anim_job:
            self.root.after_cancel(self._badge_anim_job)
            self._badge_anim_job = None
        self._step_badge_anim()

    def _on_badge_enter(self, _e=None) -> None:
        if self._badge_collapse_job:
            self.root.after_cancel(self._badge_collapse_job)
            self._badge_collapse_job = None
        if not self._badge_expanded:
            self._animate_badge_to(True)

    def _on_badge_leave(self, _e=None) -> None:
        if self._badge_dragging:
            return
        if self._badge_collapse_job:
            self.root.after_cancel(self._badge_collapse_job)
        self._badge_collapse_job = self.root.after(360, self._check_badge_pointer_and_collapse)

    def _pointer_in_badge(self, pad: int = 4) -> bool:
        try:
            px, py = self.root.winfo_pointerxy()
            bx = self.badge_win.winfo_rootx() - pad
            by = self.badge_win.winfo_rooty() - pad
            bw = self.badge_win.winfo_width() + pad * 2
            bh = self.badge_win.winfo_height() + pad * 2
            return bx <= px <= bx + bw and by <= py <= by + bh
        except Exception:
            return False

    def _check_badge_pointer_and_collapse(self) -> None:
        self._badge_collapse_job = None
        if self._badge_dragging:
            return
        if self._pointer_in_badge():
            self._badge_collapse_job = self.root.after(360, self._check_badge_pointer_and_collapse)
            return
        if self._badge_expanded:
            self._animate_badge_to(False)

    def _on_badge_press(self, event) -> None:
        self._badge_drag_x = event.x_root
        self._badge_drag_reserve = self._badge_right_reserve
        self._badge_dragging = False

    def _on_badge_drag(self, event) -> None:
        dx = event.x_root - self._badge_drag_x
        if abs(dx) > 3:
            self._badge_dragging = True
            self._badge_right_reserve = max(80, min(560, self._badge_drag_reserve - dx))
            self._position_badge(self._badge_anim_w)

    def _on_badge_release(self, _event) -> None:
        self._badge_dragging = False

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
            self._badge_expanded = False
            self._badge_anim_w = BADGE_COLLAPSED_W
            self.badge_win.withdraw()
            return
        acc_id = info.get("acc_id")
        rect = info.get("rect") or []
        if len(rect) != 4:
            self.badge_win.withdraw()
            return
        left, _top, right, _bottom = rect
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
        if ch.get("killed") or ch.get("status") in ("alert", "ip_drift"):
            bg = "#b91c1c"
        flag = acc.get("flag") or "🌐"
        txt = f"{flag} {acc.get('name', acc_id)} · {ip} {lock}"

        note = ((d.get("account_notes") or {}).get(acc_id) or "").strip()
        if note:
            txt += f" · {note[:16]}"

        self._badge_color = bg
        self._badge_text = txt
        self._badge_last_rect = [int(v) for v in rect]
        self._badge_full_w = max(210, min(420, len(txt) * 11 + 38))
        if self._badge_expanded:
            self._badge_target_w = self._badge_full_w
            if not self._badge_anim_job:
                self._badge_anim_w = self._badge_full_w
        self.badge_win.deiconify()
        self._position_badge(self._badge_anim_w)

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

    def _schedule_hover_card(self, acc_id: str, widget: tk.Misc) -> None:
        self._cancel_hover_job()
        if not self.expanded or self._panel_dragging or self._menu_open:
            return
        try:
            self._hover_job = self.root.after(
                HOVER_DELAY_MS, lambda aid=acc_id, w=widget: self._show_hover_card(aid, w)
            )
        except Exception:
            self._hover_job = None

    def _cancel_hover_job(self) -> None:
        job = getattr(self, "_hover_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            self._hover_job = None

    def _hide_hover_card(self) -> None:
        self._cancel_hover_job()
        self._hover_acc_id = None
        win = getattr(self, "_hover_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.withdraw()
            except Exception:
                pass

    def _apply_hover_passthrough_style(self, win: tk.Toplevel) -> int:
        win.update_idletasks()
        hwnd, has_parent = _get_toplevel_hwnd(win)
        if has_parent and hwnd != self._hover_styled_hwnd:
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_ex = ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
            self._hover_styled_hwnd = hwnd
        return hwnd

    def _show_hover_card(self, acc_id: str, widget: tk.Misc) -> None:
        self._hover_job = None
        if not self.expanded or self._panel_dragging or self._menu_open or not self.latest_data:
            return
        try:
            if not widget.winfo_exists():
                return
        except Exception:
            return

        d = self.latest_data
        acc = next((a for a in (d.get("accounts") or []) if a.get("id") == acc_id), None)
        if not acc:
            return
        ch = (d.get("channels") or {}).get(acc.get("channel")) or {}
        note = str((d.get("account_notes") or {}).get(acc_id) or "").strip()
        timers = [t for t in ((d.get("account_timers") or {}).get(acc_id) or []) if isinstance(t, dict)]

        if self._hover_win is None or not self._hover_win.winfo_exists():
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.96)
            win.configure(bg=COLORS["card"])
            try:
                win.wm_attributes("-toolwindow", True)
            except Exception:
                pass
            self._hover_win = win
            self._hover_styled_hwnd = 0
            self._hover_body = tk.Frame(win, bg=COLORS["card"], padx=11, pady=9)
            self._hover_body.pack(fill="both", expand=True)

        for child in self._hover_body.winfo_children():
            child.destroy()

        title_txt = f"{acc.get('flag', '🌐')} {acc.get('name', acc_id)}"
        badge_txt = str(acc.get("badge") or "")
        st_txt = "● 窗口已打开" if acc.get("running") else "○ 当前未打开"
        st_col = COLORS["ok"] if acc.get("running") else COLORS["muted"]
        tk.Label(
            self._hover_body, text=title_txt, bg=COLORS["card"], fg=COLORS["text"],
            font=("Microsoft YaHei UI", 9, "bold"), anchor="w",
        ).pack(fill="x")
        if badge_txt or acc.get("subtitle"):
            tk.Label(
                self._hover_body, text=" · ".join(x for x in (badge_txt, str(acc.get("subtitle") or "")) if x),
                bg=COLORS["card"], fg="#7dd3fc", font=("Microsoft YaHei UI", 8), anchor="w", wraplength=HOVER_CARD_W - 24,
            ).pack(fill="x", pady=(1, 4))
        tk.Label(
            self._hover_body, text=st_txt, bg=COLORS["card"], fg=st_col, font=("Microsoft YaHei UI", 8), anchor="w",
        ).pack(fill="x")
        ip_show = ch.get("actual_ip") or ch.get("locked_ip") or "未知"
        tk.Label(
            self._hover_body,
            text=f"通道：{ch.get('label', acc.get('region', ''))} ({acc.get('port', '')})\n出口：{ip_show}",
            bg=COLORS["card"], fg=COLORS["muted"], font=("Consolas", 8), anchor="w", justify="left",
        ).pack(fill="x", pady=(2, 0))
        if note:
            tk.Label(
                self._hover_body, text=f"备注：{note}", bg=COLORS["card"], fg="#fde68a",
                font=("Microsoft YaHei UI", 8), anchor="w", justify="left", wraplength=HOVER_CARD_W - 24,
            ).pack(fill="x", pady=(4, 0))
        if timers:
            tk.Frame(self._hover_body, bg=COLORS["card_border"], height=1).pack(fill="x", pady=5)
            for tm in timers[:4]:
                exp = bool(tm.get("expired"))
                fg_c = "#fca5a5" if exp else "#7dd3fc"
                icon = "⏰" if exp else "⏳"
                tk.Label(
                    self._hover_body,
                    text=f"{icon} {tm.get('label', '')}\n   {tm.get('full_text', tm.get('short_text', ''))}（{str(tm.get('target_at') or '')[:16]}）",
                    bg=COLORS["card"], fg=fg_c, font=("Microsoft YaHei UI", 8),
                    anchor="w", justify="left", wraplength=HOVER_CARD_W - 24,
                ).pack(fill="x", pady=(1, 2))

        self._hover_win.update_idletasks()
        card_h = max(84, self._hover_win.winfo_reqheight())
        panel_rect = (self.root.winfo_x(), self.root.winfo_y(), self.root.winfo_width(), self.root.winfo_height())
        anchor_y = widget.winfo_rooty() - 6
        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        hx, hy, hw, hh = compute_hover_card_rect(
            panel_rect, anchor_y, HOVER_CARD_W, card_h, self.screen_w, self.screen_h, gap=8
        )
        self._hover_win.geometry(f"{hw}x{hh}+{hx}+{hy}")
        self._hover_win.deiconify()
        self._hover_acc_id = acc_id
        try:
            hwnd = self._apply_hover_passthrough_style(self._hover_win)
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, int(hx), int(hy), int(hw), int(hh), SWP_NOACTIVATE | SWP_SHOWWINDOW
            )
            _apply_dwm_round_style(self._hover_win, corner_pref=DWMWCP_ROUND, border_color=COLORS["card_border"])
        except Exception:
            pass

    def _blink_tick(self) -> None:
        self.blink_on = not self.blink_on
        d = self.latest_data or {}
        overall = d.get("overall", "warning")
        due_cnt = int(d.get("due_timer_count") or 0)
        if overall == "alert":
            color = COLORS["alert"] if self.blink_on else COLORS["alert_dim"]
            self._paint_strip(color)
        elif due_cnt > 0:
            color = COLORS["warning"] if self.blink_on else "#92400e"
            self._paint_strip(color)
        self.root.after(650, self._blink_tick)

    def _paint_strip(self, accent_color: str) -> None:
        self._strip_accent = accent_color
        if not self.expanded:
            self._draw_strip_canvas()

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
                self.update_bar.pack(fill="x", padx=10, pady=(2, 3), before=self.cards_container)
            else:
                self.update_bar.pack_forget()
            self._layout_signature = None
        elif has_upd:
            self._update_url = str(upd.get("release_url") or API_BASE)
            self.update_bar.configure(text=f"⬆ 发现新版本 v{upd.get('latest_version')} · 点击前往更新")

        self._rebuild_dynamic_cards(d)

        overall = d.get("overall", "warning")
        due_timer_count = int(d.get("due_timer_count") or 0)
        timers_map = d.get("account_timers") or {}
        ov_color = self._status_color(overall)
        if overall != "alert" and due_timer_count == 0:
            self._paint_strip(ov_color)
        elif overall != "alert" and due_timer_count > 0:
            self._paint_strip(COLORS["warning"])
        self.hdr_dot.configure(fg=ov_color)

        channels = d.get("channels") or {}
        accs_list = d.get("accounts") or []
        for cid, widgets in self._ch_widgets.items():
            ch = channels.get(cid) or {}
            if not widgets.get("managed", True):
                listening = bool(ch.get("listening"))
                widgets["dot"].configure(fg=COLORS["ok"] if listening else COLORS["warning"])
                widgets["ip"].configure(text="本机端口在线" if listening else "端口未检测到")
                widgets["delay"].configure(text="--")
            else:
                widgets["dot"].configure(fg=self._status_color(ch.get("status", "unknown")))
                ip = ch.get("actual_ip") or ch.get("locked_ip") or "未知"
                tag = "🔒家宽" if ch.get("lock_mode") == "jp_residential" else "🔒"
                lock = "🛑熔断" if ch.get("killed") else (tag if ch.get("ip_matched") else "⚠️")
                widgets["ip"].configure(text=f"出口 {ip} {lock}")
                delay_val = ch.get("delay_ms")
                widgets["delay"].configure(
                    text=f"{delay_val}ms" if isinstance(delay_val, int) and delay_val > 0 else "--"
                )
            t_lbl = widgets.get("timer")
            if t_lbl is not None:
                lines = []
                any_due = False
                for a in accs_list:
                    if a.get("channel") != cid:
                        continue
                    short_n = str(a.get("name") or a["id"]).split(" ")[0]
                    for tm in (timers_map.get(a["id"]) or []):
                        if not isinstance(tm, dict):
                            continue
                        exp = bool(tm.get("expired"))
                        if exp:
                            any_due = True
                        lines.append(f"{'⏰' if exp else '⏳'} {short_n} {tm.get('label', '')} · {tm.get('short_text', '')}")
                t_lbl.configure(
                    text="\n".join(lines[:3]),
                    fg="#fca5a5" if any_due else "#7dd3fc",
                )

        accs = {a["id"]: a for a in accs_list}
        for aid, btn in self._acc_buttons.items():
            a = accs.get(aid, {})
            short_name = a.get("name", aid).split(" ")[0]
            acc_tms = [t for t in (timers_map.get(aid) or []) if isinstance(t, dict)]
            has_due = any(t.get("expired") for t in acc_tms)
            t_mark = " ⏰" if has_due else (" ⏳" if acc_tms else "")
            fg_col = "#fca5a5" if has_due else ("#86efac" if a.get("running") else ("#bae6fd" if acc_tms else COLORS["text"]))
            btn.configure(
                text=(f"● {short_name}{t_mark}" if a.get("running") else f"○ {short_name}{t_mark}"),
                fg=fg_col,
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
        elif due_timer_count > 0:
            self.footer_lbl.configure(text=f"⏰ 有 {due_timer_count} 条账号倒计时已到期，请及时处理", fg="#fde68a")
        else:
            self.footer_lbl.configure(text=f"{unmanaged_txt} · 出口严锁正常", fg=COLORS["muted"])

    def quit_app(self) -> None:
        self._hide_hover_card()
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
