# -*- coding: utf-8 -*-
"""悬浮面板与 Chrome 顶部身份竖条的纯几何坐标计算（L0 纯底座）。"""

import sys

_DEFAULT_PLATFORM = "windows" if sys.platform == "win32" else ("macos" if sys.platform == "darwin" else sys.platform)


def compute_drawer_badge_rect(
    win_rect: list[int] | tuple[int, int, int, int],
    expanded: bool,
    expanded_w: int,
    platform_name: str = _DEFAULT_PLATFORM,
    right_reserve: int | None = None,
    collapsed_w: int = 14,
    height: int = 28,
) -> tuple[int, int, int, int]:
    """计算贴合 Chrome「问问 Gemini」左侧的伸缩隐藏竖条屏幕坐标 (x, y, w, h)。"""
    left, top, right, _bottom = [int(v) for v in win_rect[:4]]
    reserve = int(right_reserve) if right_reserve is not None else (132 if platform_name == "macos" else 280)
    cw = max(10, int(collapsed_w))
    h = max(20, int(height))

    anchor_right = max(left + cw + 20, min(right - 16, right - reserve))
    if expanded:
        max_avail = max(cw, anchor_right - left - 16)
        w = min(max(cw, int(expanded_w)), max_avail)
    else:
        w = cw

    x = anchor_right - w
    # Windows 最大化窗口 top 通常为 -8px 隐形边框，向下 14px 正好与 Gemini 药丸按钮垂直齐平
    y = max(6, top + 14) if (platform_name != "macos" and top < 0) else max(4, top + 7)
    return int(x), int(y), int(w), int(h)


def compute_dock_rect(
    anchor_x: int,
    anchor_y: int,
    expanded: bool,
    screen_w: int,
    screen_h: int,
    collapsed_w: int = 32,
    collapsed_h: int = 138,
    expanded_w: int = 314,
    expanded_h: int = 320,
    margin: int = 4,
) -> tuple[int, int, int, int]:
    """计算可自由拖动悬浮窗在收起/展开态的屏幕坐标 (x, y, w, h)，自动防越界并向屏幕内侧展开。"""
    sw = max(320, int(screen_w))
    sh = max(240, int(screen_h))
    cw = max(24, int(collapsed_w))
    ch = max(60, int(collapsed_h))
    ew = min(max(200, int(expanded_w)), sw - 12)
    eh = min(max(180, int(expanded_h)), sh - 12)
    m = max(0, int(margin))

    cx = max(m, min(int(anchor_x), max(m, sw - cw - m)))
    cy = max(m, min(int(anchor_y), max(m, sh - ch - m)))
    if not expanded:
        return cx, cy, cw, ch

    is_right = (cx + cw / 2.0) >= (sw / 2.0)
    raw_ex = (cx + cw - ew) if is_right else cx
    ex = max(6, min(raw_ex, max(6, sw - ew - 6)))
    ey = max(6, min(cy, max(6, sh - eh - 6)))
    return int(ex), int(ey), int(ew), int(eh)


def compute_hover_card_rect(
    panel_rect: list[int] | tuple[int, int, int, int],
    anchor_y: int,
    card_w: int,
    card_h: int,
    screen_w: int,
    screen_h: int,
    gap: int = 8,
) -> tuple[int, int, int, int]:
    """计算鼠标悬停账号信息卡位置：严格放在悬浮面板外侧，确保与面板零重叠且不越界。"""
    px, _py, pw, _ph = [int(v) for v in panel_rect[:4]]
    sw = max(320, int(screen_w))
    sh = max(240, int(screen_h))
    cw = min(max(120, int(card_w)), sw - 16)
    ch = min(max(60, int(card_h)), sh - 16)
    g = max(4, int(gap))

    left_x = px - cw - g
    right_x = px + pw + g
    panel_on_right = (px + pw / 2.0) >= (sw / 2.0)
    if panel_on_right:
        if left_x >= 8:
            x = left_x
        elif right_x + cw <= sw - 8:
            x = right_x
        else:
            x = max(8, min(left_x, sw - cw - 8))
    else:
        if right_x + cw <= sw - 8:
            x = right_x
        elif left_x >= 8:
            x = left_x
        else:
            x = max(8, min(right_x, sw - cw - 8))

    y = max(8, min(int(anchor_y), max(8, sh - ch - 8)))
    return int(x), int(y), int(cw), int(ch)
