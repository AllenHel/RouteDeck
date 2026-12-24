# -*- coding: utf-8 -*-
"""Windows / macOS 双平台配置探测、苹果端纯逻辑、菜单栏格式化及脚本规范单元测试。"""

import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from src import config as cfg_mod
from src.mac_menubar import format_menubar_summary
from src.window_manager_mac import (
    _classify_chrome_pids_mac,
    _compute_tile_rects,
    _detect_mac_default_browser_from_plist,
    _parse_ps_output,
    launch_or_focus,
)

ROOT = Path(__file__).resolve().parent.parent


class TestCrossPlatformConfig(unittest.TestCase):
    def test_expand_path_expands_tilde(self):
        expanded = cfg_mod._expand_path("~/ChromeProfiles/JP")
        self.assertIsNotNone(expanded)
        self.assertNotIn("~", str(expanded))
        self.assertTrue(str(expanded).replace("\\", "/").endswith("ChromeProfiles/JP"))

    def test_detect_paths_macos_vs_windows(self):
        mac_chrome = cfg_mod._detect_chrome_exe(platform_name="macos")
        win_chrome = cfg_mod._detect_chrome_exe(platform_name="windows")
        self.assertIn("Google Chrome.app", mac_chrome.as_posix())
        self.assertIn("chrome.exe", win_chrome.as_posix().lower())

        mac_mihomo = cfg_mod._detect_mihomo_exe(platform_name="macos")
        win_mihomo = cfg_mod._detect_mihomo_exe(platform_name="windows")
        self.assertIn("Clash Verge.app", mac_mihomo.as_posix())
        self.assertIn("verge-mihomo.exe", win_mihomo.as_posix().lower())

        mac_data = cfg_mod._detect_chrome_user_data(platform_name="macos")
        self.assertTrue(mac_data.as_posix().endswith("Application Support/Google/Chrome"))


class TestMacWindowManagerLogic(unittest.TestCase):
    def test_parse_ps_output(self):
        sample = "\n".join([
            "  1234 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/demo/ChromeProfiles/JP --proxy-server=http://127.0.0.1:7893",
            "  1235 /Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper --type=renderer",
            "invalid line",
        ])
        parsed = _parse_ps_output(sample)
        self.assertIn(1234, parsed)
        self.assertIn(1235, parsed)
        self.assertTrue(parsed[1234].startswith("/Applications/Google Chrome.app"))

    def test_classify_chrome_pids_mac(self):
        accounts = [
            {"id": "acc_jp", "kind": "chrome", "port": 7893, "user_data_dir": "/Users/demo/ChromeProfiles/JP"},
            {"id": "acc_us1", "kind": "chrome", "port": 7894, "user_data_dir": None, "profile_dir": "Default"},
        ]
        cmdlines = {
            101: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/demo/ChromeProfiles/JP --proxy-server=http://127.0.0.1:7893",
            102: "/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper --type=gpu-process",
            103: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default --proxy-server=http://127.0.0.1:7894",
            104: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        }
        res = _classify_chrome_pids_mac(cmdlines, accounts=accounts)
        self.assertEqual(res["isolated_pids"]["acc_jp"], {101})
        self.assertEqual(res["shared_pids"][7894], {103})
        self.assertEqual(res["unsafe_default_pids"], {104})

    def test_detect_mac_default_browser_from_plist(self):
        safari_plist = {
            "LSHandlers": [
                {"LSHandlerURLScheme": "https", "LSHandlerRoleAll": "com.apple.Safari"},
            ]
        }
        chrome_plist = {
            "LSHandlers": [
                {"LSHandlerURLScheme": "https", "LSHandlerRoleAll": "com.google.Chrome"},
            ]
        }
        self.assertEqual(_detect_mac_default_browser_from_plist(safari_plist), "com.apple.safari")
        self.assertEqual(_detect_mac_default_browser_from_plist(chrome_plist), "com.google.chrome")
        self.assertEqual(_detect_mac_default_browser_from_plist({}), "")

    def test_compute_tile_rects_respects_menubar_and_splits_evenly(self):
        r1 = _compute_tile_rects((0, 0, 1440, 900), 1)
        self.assertEqual(len(r1), 1)
        self.assertGreaterEqual(r1[0][1], 30)

        r3 = _compute_tile_rects((0, 25, 1500, 900), 3, gap=8)
        self.assertEqual(len(r3), 3)
        for rect in r3:
            self.assertGreaterEqual(rect[1], 30)
        self.assertLess(r3[0][0] + r3[0][2], r3[1][0])
        self.assertLess(r3[1][0] + r3[1][2], r3[2][0])

    def test_launch_or_focus_blocks_offline_port_and_alert_channel(self):
        fake_accounts = [
            {
                "id": "acc_demo_us",
                "name": "美国示例号",
                "region": "美国",
                "channel": "us",
                "port": 7894,
                "kind": "chrome",
                "user_data_dir": None,
                "profile_dir": "Default",
                "launch_args": [],
            }
        ]
        with mock.patch("src.platform.window_mac.ACCOUNTS", fake_accounts), mock.patch(
            "src.platform.window_mac._match_windows_to_accounts",
            return_value=({"acc_demo_us": {}}, {"unsafe_default_pids": set(), "isolated_pids": {}, "shared_pids": {}}),
        ):
            r_off = launch_or_focus("acc_demo_us", port_check_fn=lambda _p: False)
            self.assertFalse(r_off["ok"])
            self.assertIn("防裸连", r_off["error"])

            r_alert = launch_or_focus(
                "acc_demo_us",
                channel_snapshot={"us": {"status": "ip_drift", "message": "出口 IP 漂移"}},
                port_check_fn=lambda _p: True,
            )
            self.assertFalse(r_alert["ok"])
            self.assertIn("异常告警", r_alert["error"])

        with mock.patch("src.platform.window_mac.ACCOUNTS", fake_accounts), mock.patch(
            "src.platform.window_mac._match_windows_to_accounts",
            return_value=({"acc_demo_us": {}}, {"unsafe_default_pids": {999}, "isolated_pids": {}, "shared_pids": {}}),
        ):
            r_unsafe = launch_or_focus("acc_demo_us", port_check_fn=lambda _p: True)
            self.assertFalse(r_unsafe["ok"])
            self.assertIn("防止串线", r_unsafe["error"])


class TestMacMenubarAndScripts(unittest.TestCase):
    def test_format_menubar_summary_states(self):
        empty_res = format_menubar_summary({})
        self.assertEqual(empty_res["title"], "⚪ RD")

        # 缺失 overall 时应返回未知灰色，绝不默认假绿灯
        no_overall = format_menubar_summary({"channels": {}, "accounts": []})
        self.assertEqual(no_overall["title"], "⚪ RD")

        # 使用真实 /api/status 字段（overall / actual_ip / locked_ip / killed）
        sample = {
            "overall": "alert",
            "channels": {
                "daily": {"label": "日常", "managed": False},
                "jp": {"label": "日本家宽", "managed": True, "actual_ip": "203.0.113.10", "status": "ok"},
                "us": {"label": "美国家宽", "managed": True, "locked_ip": "198.51.100.20", "status": "ip_drift"},
            },
            "accounts": [
                {"id": "a1", "name": "主号", "region": "日本", "flag": "🇯🇵", "kind": "chrome", "running": True},
                {"id": "a2", "name": "副号", "region": "美国", "flag": "🇺🇸", "kind": "chrome", "running": False},
                {"id": "app1", "name": "桌面端", "kind": "app", "running": True},
            ],
        }
        res = format_menubar_summary(sample)
        self.assertEqual(res["title"], "🔴 RD")
        self.assertEqual(len(res["channels"]), 2)
        self.assertIn("203.0.113.10", res["channels"][0]["text"])
        self.assertIn("198.51.100.20", res["channels"][1]["text"])
        self.assertEqual(len(res["accounts"]), 2)
        self.assertIn("切换", res["accounts"][0]["text"])
        self.assertIn("打开", res["accounts"][1]["text"])

        # 已熔断停流通道即使 overall 未写也强制红灯并提示
        killed_sample = {
            "overall": "ok",
            "channels": {
                "jp": {"label": "日本家宽", "managed": True, "actual_ip": None, "killed": True, "status": "alert"},
            },
            "accounts": [],
        }
        res_k = format_menubar_summary(killed_sample)
        self.assertEqual(res_k["title"], "🔴 RD")
        self.assertIn("已熔断停流", res_k["channels"][0]["text"])

    def test_mac_managed_app_launch_and_strict_anti_leak(self):
        import plistlib
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_bundle = root / "DemoDesktop.app"
            macos_dir = app_bundle / "Contents" / "MacOS"
            fw_dir = app_bundle / "Contents" / "Frameworks" / "Electron Framework.framework"
            macos_dir.mkdir(parents=True)
            fw_dir.mkdir(parents=True)
            bin_file = macos_dir / "DemoDesktop"
            bin_file.write_bytes(b"#!/bin/sh\n")
            with (app_bundle / "Contents" / "Info.plist").open("wb") as fp:
                plistlib.dump({"CFBundleExecutable": "DemoDesktop", "CFBundleDisplayName": "DemoDesktop"}, fp)

            rec_file = root / "managed_apps.json"
            acc = {
                "id": "mac_app_demo",
                "name": "Mac桌面端",
                "region": "日本",
                "channel": "jp",
                "port": 17893,
                "kind": "app",
                "process_name": "DemoDesktop",
                "executable_path": str(app_bundle),
                "app_args": ["--lang=ja"],
                "proxy_inject": True,
            }

            # 1. 外部已启动但无托管记录 -> 严格防裸连拦截
            r_ext = launch_or_focus(
                "mac_app_demo",
                port_check_fn=lambda _p: True,
                records_file=rec_file,
                accounts=[acc],
                ps_reader=lambda: {9001: f"{bin_file}"},
                win_enum_fn=lambda _pids: [],
            )
            self.assertFalse(r_ext["ok"])
            self.assertIn("防裸连已拦截", r_ext["error"])

            # 2. 未运行时从后台带代理拉起并注入环境变量与 Electron 参数
            captured = {}

            class _FakeMacProc:
                pid = 8877

            def _fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env") or {}
                return _FakeMacProc()

            r_launch = launch_or_focus(
                "mac_app_demo",
                channel_snapshot={"jp": {"status": "ok", "killed": False}},
                port_check_fn=lambda _p: True,
                popen_fn=_fake_popen,
                records_file=rec_file,
                accounts=[acc],
                ps_reader=lambda: {},
                win_enum_fn=lambda _pids: [],
            )
            self.assertTrue(r_launch["ok"])
            self.assertEqual(captured["cmd"][0], str(bin_file))
            self.assertIn("--proxy-server=http://127.0.0.1:17893", captured["cmd"])
            self.assertEqual(captured["env"]["HTTP_PROXY"], "http://127.0.0.1:17893")
            saved = cfg_mod.load_managed_app_records(rec_file)
            self.assertEqual(saved["mac_app_demo"]["port"], 17893)
            self.assertIn(8877, saved["mac_app_demo"]["tracked_pids"])

            # 3. 切到新端口后旧进程仍在运行 -> port_mismatch 拦截
            acc_new_port = {**acc, "port": 17894}
            r_mismatch = launch_or_focus(
                "mac_app_demo",
                port_check_fn=lambda _p: True,
                records_file=rec_file,
                accounts=[acc_new_port],
                ps_reader=lambda: {8877: f"{bin_file}"},
                win_enum_fn=lambda _pids: [],
            )
            self.assertFalse(r_mismatch["ok"])
            self.assertIn("旧端口 17893", r_mismatch["error"])

    def test_mac_drawer_frame_coordinate_conversion(self):
        from src.mac_menubar import compute_mac_drawer_frame

        # macOS 屏幕总高 900，Chrome 窗口 top=38 -> AppKit 左下坐标应准确转换且展开保持右锚点固定
        cx, cy, cw, ch = compute_mac_drawer_frame(
            [200, 38, 1300, 860], primary_screen_h=900, expanded=False, expanded_w=260
        )
        ex, ey, ew, eh = compute_mac_drawer_frame(
            [200, 38, 1300, 860], primary_screen_h=900, expanded=True, expanded_w=260
        )
        self.assertEqual((cw, ch), (14, 26))
        self.assertEqual((ew, eh), (260, 26))
        self.assertEqual(cy, ey)
        self.assertEqual(cy, 900 - (38 + 7) - 26)
        self.assertEqual(cx + cw, ex + ew)
        self.assertEqual(cx + cw, 1300 - 132)

    def test_mac_shell_scripts_use_lf_and_valid_shebang(self):
        expected = [
            "install_mac.sh",
            "start_mac.sh",
            "stop_mac.sh",
            "open_dashboard_mac.sh",
            "install_mac_autostart.sh",
        ]
        for fname in expected:
            p = ROOT / "scripts" / fname
            self.assertTrue(p.exists(), f"Missing {p}")
            raw = p.read_bytes()
            self.assertGreater(len(raw), 50)
            self.assertNotIn(b"\r", raw, f"CRLF detected in {fname}")
            self.assertTrue(raw.startswith(b"#!/usr/bin/env bash\n"), f"Bad shebang in {fname}")

    def test_detect_env_runs_clean_json(self):
        out = subprocess.check_output(
            [sys.executable, str(ROOT / "scripts" / "detect_env.py")],
            cwd=str(ROOT),
            timeout=10,
        ).decode("utf-8")
        data = json.loads(out)
        self.assertIn("platform", data)
        self.assertIn("listening_proxy_ports", data)
        self.assertIn("rumps_installed", data)

    def test_compute_dock_rect_click_expand_and_clamp(self):
        # 靠右拖动锚点：收起态回落原位，展开态向左侧屏幕内展开且不越界
        cx, cy, cw, ch = cfg_mod.compute_dock_rect(
            1880, 260, expanded=False, screen_w=1920, screen_h=1080
        )
        ex, ey, ew, eh = cfg_mod.compute_dock_rect(
            1880, 260, expanded=True, screen_w=1920, screen_h=1080, expanded_w=314, expanded_h=340
        )
        self.assertEqual((cx, cy, cw, ch), (1880, 260, 32, 138))
        self.assertEqual((ew, eh), (314, 340))
        self.assertEqual(ex, 1880 + 32 - 314)
        self.assertEqual(ey, 260)

        # 靠左拖动锚点：展开态保持左边缘向外展开
        lx, ly, lw, lh = cfg_mod.compute_dock_rect(
            40, 120, expanded=True, screen_w=1920, screen_h=1080, expanded_w=314, expanded_h=340
        )
        self.assertEqual((lx, ly, lw, lh), (40, 120, 314, 340))

        # 极端贴底/贴边：展开时自动钳制在屏幕内部，不越出底部和左右边界
        bx, by, bw, bh = cfg_mod.compute_dock_rect(
            1910, 1020, expanded=True, screen_w=1920, screen_h=1080, expanded_w=314, expanded_h=340
        )
        self.assertGreaterEqual(bx, 6)
        self.assertLessEqual(bx + bw, 1920 - 6)
        self.assertGreaterEqual(by, 6)
        self.assertLessEqual(by + bh, 1080 - 6)

    def test_dashboard_release_notes_in_topbar_and_modal_hidden(self):
        html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="topbar-release"', html)
        self.assertIn('id="release-notes-modal" class="modal-mask"', html)
        self.assertNotIn('class="modal-bg"', html)
        topbar_pos = html.find('<div class="topbar">')
        banners_pos = html.find('<div id="banners"')
        rel_pos = html.find('id="topbar-release"')
        self.assertGreater(topbar_pos, 0)
        self.assertGreater(banners_pos, rel_pos)
        self.assertGreater(rel_pos, topbar_pos)
        self.assertIn('id="declaude-badge"', html)

    def test_declaude_license_and_docs_contract(self):
        lic_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MITNC-1.0", lic_text)
        self.assertIn("Anthropic, PBC", lic_text)

        readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("License: MITNC-1.0", readme_text)
        assistant_line = next(
            line for line in readme_text.splitlines() if "发给你的 AI 编程助手" in line
        )
        self.assertNotIn("Cursor / Claude", assistant_line)

        setup_text = (ROOT / "AGENT_SETUP.md").read_text(encoding="utf-8")
        self.assertIn("MITNC-1.0", setup_text)
        self.assertNotIn("Cursor / Claude", setup_text)

    def test_floating_dock_collapsed_text_complete_and_no_hover_expand(self):
        dock_src = (ROOT / "src" / "floating_dock.py").read_text(encoding="utf-8")
        self.assertIn('("代", "理", "总", "控")', dock_src)
        self.assertIn("COLLAPSED_H = 138", dock_src)
        self.assertNotIn("_pointer_watch_tick", dock_src)
        self.assertNotIn("_auto_collapse_after_boot", dock_src)

    def test_startup_scripts_include_state_node_restore_and_valid_syntax(self):
        import shutil

        ps_path = ROOT / "scripts" / "start_all.ps1"
        mac_path = ROOT / "scripts" / "start_mac.sh"
        ps_text = ps_path.read_text(encoding="utf-8")
        mac_bytes = mac_path.read_bytes()
        mac_text = mac_bytes.decode("utf-8")

        self.assertNotIn(b"\r", mac_bytes)
        for text in (ps_text, mac_text):
            self.assertIn("state.json", text)
            self.assertIn("last_node", text)
            self.assertIn("killed", text)
            self.assertIn("/proxies/", text)
            self.assertIn("ensure_mihomo_config_file_stability", text)

        ps_bin = shutil.which("pwsh") or shutil.which("powershell")
        if ps_bin:
            check_cmd = (
                "$errs=$null;[void][System.Management.Automation.Language.Parser]::ParseFile("
                f"'{ps_path}',[ref]$null,[ref]$errs);"
                "if($errs -and $errs.Count -gt 0){$errs|ForEach-Object{$_.Message};exit 1}"
            )
            res = subprocess.run([ps_bin, "-NoProfile", "-Command", check_cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        bash_bin = str(git_bash) if git_bash.exists() else (shutil.which("bash") if sys.platform != "win32" else None)
        if bash_bin:
            res_sh = subprocess.run([bash_bin, "-n", str(mac_path)], capture_output=True, text=True)
            self.assertEqual(res_sh.returncode, 0, res_sh.stdout + res_sh.stderr)

    def test_hover_card_rect_never_overlaps_panel_or_screen_edges(self):
        # 面板靠右 -> 提示卡位于面板正左侧且零重叠
        r_panel = (1600, 220, 314, 340)
        hx, hy, hw, hh = cfg_mod.compute_hover_card_rect(
            r_panel, anchor_y=280, card_w=264, card_h=160, screen_w=1920, screen_h=1080, gap=8
        )
        self.assertLessEqual(hx + hw, r_panel[0])
        self.assertGreaterEqual(hx, 8)
        self.assertGreaterEqual(hy, 8)
        self.assertLessEqual(hy + hh, 1080 - 8)

        # 面板靠左 -> 提示卡位于面板正右侧且零重叠
        l_panel = (10, 220, 314, 340)
        hx2, hy2, hw2, hh2 = cfg_mod.compute_hover_card_rect(
            l_panel, anchor_y=1020, card_w=264, card_h=180, screen_w=1920, screen_h=1080, gap=8
        )
        self.assertGreaterEqual(hx2, l_panel[0] + l_panel[2])
        self.assertLessEqual(hx2 + hw2, 1920 - 8)
        self.assertLessEqual(hy2 + hh2, 1080 - 8)

    def test_mac_close_channel_windows_targets_only_selected_accounts(self):
        import signal
        from src.window_manager_mac import close_channel_windows

        accs = [
            {"id": "jp_chrome", "name": "日区浏览器", "channel": "jp", "port": 7893, "kind": "chrome", "user_data_dir": "/Users/demo/JP"},
            {"id": "jp_app", "name": "日区软件", "channel": "jp", "port": 7893, "kind": "app", "process_name": "DemoApp"},
            {"id": "us_chrome", "name": "美区浏览器", "channel": "us", "port": 7894, "kind": "chrome", "user_data_dir": "/Users/demo/US"},
        ]
        ps_map = {
            101: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/demo/JP --proxy-server=http://127.0.0.1:7893",
            102: "/Applications/DemoApp.app/Contents/MacOS/DemoApp --proxy-server=http://127.0.0.1:7893",
            103: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/Users/demo/US --proxy-server=http://127.0.0.1:7894",
        }
        killed = []
        res = close_channel_windows(
            "jp",
            include_apps=False,
            accounts=accs,
            ps_reader=lambda: ps_map,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["closed_accounts"], ["jp_chrome"])
        self.assertEqual(killed, [(101, signal.SIGTERM)])

        killed.clear()
        res2 = close_channel_windows(
            "jp",
            account_ids=["jp_app"],
            accounts=accs,
            ps_reader=lambda: ps_map,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
        )
        self.assertEqual(res2["closed_accounts"], ["jp_app"])
        self.assertEqual(killed, [(102, signal.SIGTERM)])

    def test_menubar_summary_and_ui_contracts_for_timers_hover_and_guide(self):
        summary = format_menubar_summary(
            {
                "overall": "ok",
                "channels": {},
                "accounts": [{"id": "acc_demo_us", "name": "示例大号", "region": "美国", "kind": "chrome", "running": False}],
                "account_timers": {
                    "acc_demo_us": [
                        {"id": "t1", "label": "尝试登录", "short_text": "已到期", "expired": True},
                    ]
                },
                "due_timer_count": 1,
            }
        )
        self.assertIn("⏰", summary["title"])
        self.assertEqual(summary["due_timer_count"], 1)
        self.assertIn("已到期", summary["accounts"][0]["text"])
        self.assertEqual(len(summary["timers"]), 1)

        dock_src = (ROOT / "src" / "floating_dock.py").read_text(encoding="utf-8")
        self.assertIn("WS_EX_TRANSPARENT", dock_src)
        self.assertIn("HOVER_DELAY_MS = 350", dock_src)
        self.assertIn("compute_hover_card_rect", dock_src)

        html_src = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="timer-modal"', html_src)
        self.assertIn('id="close-ch-modal"', html_src)
        self.assertIn("认可当前 IP 并恢复", html_src)
        self.assertIn('id="troubleshooting-guide"', html_src)
        self.assertIn("熔断与频繁断网处理指南", html_src)
        self.assertIn("切勿在熔断状态下反复直接点「恢复通道」", html_src)
        self.assertIn("漂移自动拉闸", html_src)
        self.assertIn("openNodeDetailByIndex", html_src)
        self.assertIn("probeNodeInModal", html_src)
        self.assertIn("/probe-node", html_src)
        self.assertIn("killed-node-banner", html_src)
        self.assertIn("切换到此节点并恢复通道", html_src)
        self.assertIn("data-ch-card", html_src)
        self.assertIn("data-ch-id", html_src)
        self.assertIn("nodeListScrollMap", html_src)
        self.assertIn("channelListHtmlCache", html_src)
        self.assertIn("ch-top-area", html_src)
        self.assertIn('id="batch-probe-modal"', html_src)
        self.assertIn('id="sub-probe-modal"', html_src)
        self.assertIn("ai-svc-grid", html_src)
        self.assertIn("一键AI体检(慎用)", html_src)
        self.assertIn("/batch-probe", html_src)
        self.assertIn("/api/subscriptions/probe-node", html_src)
        self.assertIn("/api/subscriptions/delay", html_src)
        self.assertIn("/remove-node", html_src)
        self.assertIn("测速(当前列表)", html_src)
        self.assertIn("批量体检已勾选(慎用)", html_src)
        self.assertIn("移除此节点", html_src)

        server_src = (ROOT / "src" / "server.py").read_text(encoding="utf-8")
        self.assertIn('endswith("/probe-node")', server_src)
        self.assertIn('endswith("/batch-probe")', server_src)
        self.assertIn('endswith("/batch-probe/stop")', server_src)
        self.assertIn('endswith("/remove-node")', server_src)
        self.assertIn('"/api/subscriptions/probe-node"', server_src)
        self.assertIn('"/api/subscriptions/delay"', server_src)
        self.assertIn("list_nodes_from_config", server_src)


if __name__ == "__main__":
    unittest.main()
