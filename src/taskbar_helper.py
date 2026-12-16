# -*- coding: utf-8 -*-
"""Windows 任务栏独立分组（AppUserModelID）与高辨识度专属彩色图标管理。"""

import ctypes
from pathlib import Path
import sys
import threading
from PIL import Image, ImageDraw, ImageFont

from .config import ACCOUNTS, IS_WINDOWS, RUNTIME_DIR

ICONS_DIR = RUNTIME_DIR / "icons"

_FALLBACK_PALETTE = [
    ("#0284c7", "#7dd3fc"),
    ("#16a34a", "#86efac"),
    ("#ea580c", "#fdba74"),
    ("#7c3aed", "#c4b5fd"),
    ("#db2777", "#f9a8d4"),
]

_TAGGED_HWNDS: dict[int, str] = {}
_HICON_CACHE: dict[tuple[str, int], int] = {}
_TAG_LOCK = threading.Lock()

if IS_WINDOWS:
    from ctypes import wintypes

    _shell32 = ctypes.windll.shell32
    _ole32 = ctypes.windll.ole32
    _user32 = ctypes.windll.user32

    WM_SETICON = 0x0080
    ICON_SMALL = 0
    ICON_BIG = 1
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    SMTO_ABORTIFHUNG = 0x0002
    VT_LPWSTR = 31

    _ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
    _ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
    _ole32.PropVariantClear.argtypes = [ctypes.c_void_p]
    _ole32.PropVariantClear.restype = ctypes.c_long
    _shell32.SHGetPropertyStoreForWindow.argtypes = [
        wintypes.HWND,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long
    _user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.LoadImageW.restype = wintypes.HANDLE
    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = wintypes.LPARAM

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class PROPERTYKEY(ctypes.Structure):
        _pack_ = 4
        _fields_ = [
            ("fmtid", GUID),
            ("pid", wintypes.DWORD),
        ]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", wintypes.USHORT),
            ("wReserved1", wintypes.WORD),
            ("wReserved2", wintypes.WORD),
            ("wReserved3", wintypes.WORD),
            ("pwszVal", ctypes.c_void_p),
            ("padding", ctypes.c_void_p),
        ]

    IID_IPROPERTYSTORE = GUID(
        0x886D8EEB,
        0x8CF2,
        0x4446,
        (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99),
    )

    FMTID_APPUSERMODEL = GUID(
        0x9F4C2855,
        0x9F79,
        0x4B39,
        (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3),
    )

    PKEY_APPUSERMODEL_ID = PROPERTYKEY(FMTID_APPUSERMODEL, 5)
    PKEY_APPUSERMODEL_RELAUNCH_DISPLAYNAME = PROPERTYKEY(FMTID_APPUSERMODEL, 4)
    PKEY_APPUSERMODEL_RELAUNCH_ICON = PROPERTYKEY(FMTID_APPUSERMODEL, 3)
else:
    _shell32 = None
    _ole32 = None
    _user32 = None


def build_icon_specs(accounts: list[dict] = ACCOUNTS) -> dict[str, dict]:
    """根据账号配置动态生成任务栏分组与角标渲染规格。"""
    specs: dict[str, dict] = {}
    chrome_accs = [a for a in accounts if a.get("kind") == "chrome"]
    for idx, acc in enumerate(chrome_accs):
        aid = acc["id"]
        bg, border = _FALLBACK_PALETTE[idx % len(_FALLBACK_PALETTE)]
        short_id = aid.replace("acc_", "").upper()
        specs[aid] = {
            "aumid": f"AryProxyMax.Chrome.{aid}",
            "title": f"{acc.get('name', aid)} ({acc.get('region', '')})",
            "bg": acc.get("taskbar_color") or bg,
            "border": acc.get("taskbar_border") or border,
            "num": str(acc.get("taskbar_num") or short_id[:4]),
            "sub": str(acc.get("taskbar_sub") or str(acc.get("channel") or "").upper()[:4]),
        }
    return specs


def _pick_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fp in (
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ):
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_account_icon(spec: dict, out_path: Path) -> None:
    """绘制 256x256 高清圆角彩色角标并导出多尺寸 .ico 文件。"""
    canvas_size = 256
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        [(6, 6), (250, 250)],
        radius=52,
        fill=spec["bg"],
        outline=spec["border"],
        width=10,
    )

    num_txt = spec["num"]
    sub_txt = spec["sub"]
    num_font = _pick_font(94 if len(num_txt) >= 4 else 112)
    sub_font = _pick_font(48)

    nb = draw.textbbox((0, 0), num_txt, font=num_font)
    nw = nb[2] - nb[0]
    draw.text(
        ((canvas_size - nw) / 2 - nb[0], 44 - nb[1]),
        num_txt,
        font=num_font,
        fill="#ffffff",
    )

    draw.rounded_rectangle([(38, 166), (218, 228)], radius=18, fill=(15, 23, 42, 160))
    sb = draw.textbbox((0, 0), sub_txt, font=sub_font)
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    draw.text(
        ((canvas_size - sw) / 2 - sb[0], 197 - sh / 2 - sb[1]),
        sub_txt,
        font=sub_font,
        fill="#f8fafc",
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(
        out_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128)],
    )


def ensure_account_icons(
    icons_dir: Path = ICONS_DIR,
    accounts: list[dict] = ACCOUNTS,
) -> dict[str, Path]:
    """确保各配置账号的专属彩色 .ico 图标存在并返回路径字典。"""
    specs = build_icon_specs(accounts)
    paths: dict[str, Path] = {}
    for acc_id, spec in specs.items():
        p = icons_dir / f"{acc_id}.ico"
        if not p.exists() or p.stat().st_size == 0:
            _render_account_icon(spec, p)
        paths[acc_id] = p
    return paths


def _get_hicon(ico_path: Path, size: int) -> int:
    key = (str(ico_path), size)
    if key in _HICON_CACHE:
        return _HICON_CACHE[key]
    h = _user32.LoadImageW(None, str(ico_path), IMAGE_ICON, size, size, LR_LOADFROMFILE)
    if h:
        _HICON_CACHE[key] = int(h)
        return int(h)
    return 0


def _set_prop_str(store_ptr: ctypes.c_void_p, set_value_fn, pkey: PROPERTYKEY, text: str) -> int:
    raw = (text + "\x00").encode("utf-16-le")
    buf = _ole32.CoTaskMemAlloc(len(raw))
    if not buf:
        return -1
    ctypes.memmove(buf, raw, len(raw))
    pv = PROPVARIANT()
    pv.vt = VT_LPWSTR
    pv.pwszVal = buf
    try:
        return int(set_value_fn(store_ptr, ctypes.byref(pkey), ctypes.byref(pv)))
    finally:
        _ole32.PropVariantClear(ctypes.byref(pv))


def set_window_aumid(hwnd: int, aumid: str, display_name: str = "", icon_path: str = "") -> bool:
    """使用 Win32 IPropertyStore 为指定 HWND 设置独立任务栏分组 ID。"""
    if not IS_WINDOWS or _ole32 is None or _shell32 is None:
        return False
    co_hr = _ole32.CoInitializeEx(None, 0x2)
    store_ptr = ctypes.c_void_p()
    try:
        hr = _shell32.SHGetPropertyStoreForWindow(
            wintypes.HWND(hwnd),
            ctypes.byref(IID_IPROPERTYSTORE),
            ctypes.byref(store_ptr),
        )
        if hr != 0 or not store_ptr.value:
            return False

        vtable = ctypes.cast(store_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
        set_value_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)
        )(vtable[6])
        commit_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])

        try:
            hr1 = _set_prop_str(store_ptr, set_value_fn, PKEY_APPUSERMODEL_ID, aumid)
            if display_name:
                _set_prop_str(store_ptr, set_value_fn, PKEY_APPUSERMODEL_RELAUNCH_DISPLAYNAME, display_name)
            if icon_path:
                _set_prop_str(store_ptr, set_value_fn, PKEY_APPUSERMODEL_RELAUNCH_ICON, icon_path)
            hr2 = int(commit_fn(store_ptr))
            return hr1 == 0 and hr2 == 0
        finally:
            release_fn(store_ptr)
    finally:
        if co_hr in (0, 1):
            _ole32.CoUninitialize()


def set_window_icons(hwnd: int, ico_path: Path) -> None:
    """向指定窗口发送大/小图标句柄以实时更新任务栏图标外观。"""
    if not IS_WINDOWS or _user32 is None:
        return
    big = _get_hicon(ico_path, 32)
    small = _get_hicon(ico_path, 16)
    res = ctypes.c_size_t()
    if big:
        _user32.SendMessageTimeoutW(hwnd, WM_SETICON, ICON_BIG, big, SMTO_ABORTIFHUNG, 400, ctypes.byref(res))
    if small:
        _user32.SendMessageTimeoutW(hwnd, WM_SETICON, ICON_SMALL, small, SMTO_ABORTIFHUNG, 400, ctypes.byref(res))


def apply_window_identity(hwnd: int, acc_id: str, force: bool = False) -> bool:
    """为指定账号窗口应用独立任务栏分组 ID 和专属彩色图标（带缓存防闪烁）。"""
    if not IS_WINDOWS or _user32 is None:
        return False
    specs = build_icon_specs(ACCOUNTS)
    spec = specs.get(acc_id)
    if not spec or not hwnd or not _user32.IsWindow(hwnd):
        return False

    with _TAG_LOCK:
        for old in [h for h in _TAGGED_HWNDS if not _user32.IsWindow(h)]:
            _TAGGED_HWNDS.pop(old, None)
        if not force and _TAGGED_HWNDS.get(hwnd) == acc_id:
            return True

    icons = ensure_account_icons()
    ico_path = icons[acc_id]
    ok = set_window_aumid(
        hwnd,
        spec["aumid"],
        display_name=spec["title"],
        icon_path=str(ico_path),
    )
    set_window_icons(hwnd, ico_path)
    if ok:
        with _TAG_LOCK:
            _TAGGED_HWNDS[hwnd] = acc_id
    return ok
