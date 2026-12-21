# -*- coding: utf-8 -*-
"""核心守卫逻辑（方案 A）、通用订阅清洗、示例配置与图标生成单元测试。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

from src.clash_client import (
    DEFAULT_MIHOMO_STABILITY_OPTIONS,
    _merge_proxies,
    ensure_mihomo_config_file_stability,
    ensure_mihomo_stability_options,
    filter_subscription_proxies,
    switch_node,
    sync_from_clash_verge,
)
from src.config_manager import write_channel_mihomo_config
from src.guard_engine import (
    GuardEngine,
    get_same_family_candidates,
    normalize_node_family,
    rank_same_family_candidates,
)
from src.taskbar_helper import ensure_account_icons


class TestNodeFamily(unittest.TestCase):
    def test_normalize_node_family(self):
        self.assertEqual(
            normalize_node_family("【8x】透传专线|美国Frontier家宽-02🇺🇸"),
            "美国Frontier家宽-02🇺🇸",
        )
        self.assertEqual(
            normalize_node_family("【1.5x】中转|美国Frontier家宽-02🇺🇸"),
            "美国Frontier家宽-02🇺🇸",
        )
        self.assertEqual(
            normalize_node_family("【1.5x】中转|日本biglobe动态家宽🇯🇵|优秀"),
            "日本biglobe动态家宽🇯🇵",
        )
        self.assertEqual(
            normalize_node_family("【8x】透传专线|日本biglobe动态家宽🇯🇵"),
            "日本biglobe动态家宽🇯🇵",
        )

    def test_same_family_candidates_excludes_self_and_unusable(self):
        nodes = [
            "【8x】透传专线|美国Frontier家宽-02🇺🇸",
            "【1.5x】中转|美国Frontier家宽-02🇺🇸",
            "【10x】SS|美国Frontier家宽-02🇺🇸|不可直连",
            "【8x】透传专线|美国备用洛杉矶家宽🇺🇸",
        ]
        cands = get_same_family_candidates("【8x】透传专线|美国Frontier家宽-02🇺🇸", nodes)
        self.assertEqual(cands, ["【1.5x】中转|美国Frontier家宽-02🇺🇸"])


class TestGuardEnginePlanA(unittest.TestCase):
    def _make_channels(self):
        return {
            "daily": {"id": "daily", "label": "日常通用", "region": "日常", "port": 7892, "managed": False},
            "us": {
                "id": "us",
                "label": "美国家宽",
                "region": "美国",
                "port": 7894,
                "ctrl_port": 9094,
                "group": "US",
                "managed": True,
                "default_locked_ip": "198.51.100.20",
            },
        }

    def _make_accounts(self):
        return [
            {"id": "acc_us_main", "name": "美国主号", "channel": "us", "kind": "chrome"},
            {"id": "acc_us_sub", "name": "美国副号", "channel": "us", "kind": "chrome"},
        ]

    def test_ok_when_ip_matches_locked(self):
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_channels(),
                accounts=self._make_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {
                    "current": "【8x】透传专线|美国Frontier家宽-02🇺🇸",
                    "all": ["【8x】透传专线|美国Frontier家宽-02🇺🇸", "【1.5x】中转|美国Frontier家宽-02🇺🇸"],
                },
                switch_node_fn=lambda c, g, n: {},
                get_exit_ip_fn=lambda p: {"ip": "198.51.100.20", "city": "LA"},
                test_delay_fn=lambda c, n: 180,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            snap = eng.check_channel("us")
            self.assertEqual(snap["status"], "ok")
            self.assertTrue(snap["ip_matched"])

    def test_alert_when_ip_drifts_without_auto_switch(self):
        switched = []
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_channels(),
                accounts=self._make_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {
                    "current": "【8x】透传专线|美国Frontier家宽-02🇺🇸",
                    "all": ["【8x】透传专线|美国Frontier家宽-02🇺🇸", "【1.5x】中转|美国Frontier家宽-02🇺🇸"],
                },
                switch_node_fn=lambda c, g, n: switched.append(n) or {},
                get_exit_ip_fn=lambda p: {"ip": "203.0.113.88"},
                test_delay_fn=lambda c, n: 200,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            snap = eng.check_channel("us")
            self.assertEqual(snap["status"], "ip_drift")
            self.assertFalse(snap["ip_matched"])
            self.assertEqual(switched, [])

    def test_rescue_succeeds_only_if_same_family_and_same_ip(self):
        state_holder = {"node": "【8x】透传专线|美国Frontier家宽-02🇺🇸"}

        def get_group(_c, _g):
            return {
                "current": state_holder["node"],
                "all": [
                    "【8x】透传专线|美国Frontier家宽-02🇺🇸",
                    "【1.5x】中转|美国Frontier家宽-02🇺🇸",
                    "【8x】透传专线|美国备用洛杉矶家宽🇺🇸",
                ],
            }

        def switch(_c, _g, name):
            state_holder["node"] = name
            return {}

        def get_ip(_p):
            if state_holder["node"].startswith("【1.5x】"):
                return {"ip": "198.51.100.20"}
            return {"ip": None}

        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_channels(),
                accounts=self._make_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=get_group,
                switch_node_fn=switch,
                get_exit_ip_fn=get_ip,
                test_delay_fn=lambda c, n: 220,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
                max_fails_before_rescue=3,
            )
            self.assertEqual(eng.check_channel("us")["status"], "warning")
            self.assertEqual(eng.check_channel("us")["status"], "warning")
            snap3 = eng.check_channel("us")
            self.assertEqual(snap3["status"], "ok")
            self.assertEqual(snap3["current_node"], "【1.5x】中转|美国Frontier家宽-02🇺🇸")

    def test_rescue_reverts_if_backup_changes_ip_and_alerts(self):
        state_holder = {"node": "【8x】透传专线|美国Frontier家宽-02🇺🇸"}

        def get_group(_c, _g):
            return {
                "current": state_holder["node"],
                "all": [
                    "【8x】透传专线|美国Frontier家宽-02🇺🇸",
                    "【1.5x】中转|美国Frontier家宽-02🇺🇸",
                    "【8x】透传专线|美国备用洛杉矶家宽🇺🇸",
                ],
            }

        def switch(_c, _g, name):
            state_holder["node"] = name
            return {}

        def get_ip(_p):
            if state_holder["node"].startswith("【1.5x】"):
                return {"ip": "198.51.100.99"}
            return {"ip": None}

        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_channels(),
                accounts=self._make_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=get_group,
                switch_node_fn=switch,
                get_exit_ip_fn=get_ip,
                test_delay_fn=lambda c, n: -1,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
                max_fails_before_rescue=3,
            )
            eng.check_channel("us")
            eng.check_channel("us")
            snap3 = eng.check_channel("us")
            self.assertEqual(snap3["status"], "alert")
            self.assertEqual(state_holder["node"], "【8x】透传专线|美国Frontier家宽-02🇺🇸")

    def test_rescue_triggers_at_two_fails_and_ranks_by_delay(self):
        fast_node = "【1.5x】中转|日本biglobe动态家宽🇯🇵|优秀"
        slow_node = "【1x】CF加速|日本biglobe动态家宽🇯🇵|优秀"
        dead_node = "【2x】备用|日本biglobe动态家宽🇯🇵"
        orig_node = "【8x】透传专线|日本biglobe动态家宽🇯🇵"
        delays = {slow_node: 4000, fast_node: 600, dead_node: -1}

        ranked = rank_same_family_candidates(
            9093,
            [slow_node, dead_node, fast_node],
            lambda _c, n: delays[n],
        )
        self.assertEqual(ranked, [fast_node, slow_node, dead_node])

        state_holder = {"node": orig_node}
        switched = []

        def get_group(_c, _g):
            return {"current": state_holder["node"], "all": [orig_node, slow_node, fast_node]}

        def switch(_c, _g, name):
            switched.append(name)
            state_holder["node"] = name
            return {}

        def get_ip(_p):
            if state_holder["node"] in (fast_node, slow_node):
                return {"ip": "203.0.113.20", "country": "JP", "org": "AS2518 BIGLOBE Inc."}
            return {"ip": None}

        jp_channels = {
            "jp": {
                "id": "jp",
                "label": "日本家宽",
                "region": "日本",
                "port": 7893,
                "ctrl_port": 9093,
                "group": "JP",
                "managed": True,
                "default_locked_ip": "203.0.113.20",
                "default_lock_mode": "jp_residential",
                "trusted_country": "JP",
                "trusted_isp_keywords": ["biglobe"],
                "blocked_isp_keywords": ["amazon"],
            }
        }
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=jp_channels,
                accounts=[{"id": "acc_jp", "name": "JP", "channel": "jp", "kind": "chrome"}],
                port_check_fn=lambda _p: True,
                get_group_fn=get_group,
                switch_node_fn=switch,
                get_exit_ip_fn=get_ip,
                test_delay_fn=lambda _c, n: delays.get(n, -1),
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
                max_fails_before_rescue=2,
            )
            snap1 = eng.check_channel("jp")
            self.assertEqual(snap1["status"], "warning")
            self.assertEqual(switched, [])
            snap2 = eng.check_channel("jp")
            self.assertEqual(snap2["status"], "ok")
            self.assertEqual(snap2["current_node"], fast_node)
            self.assertEqual(switched, [fast_node])
            self.assertIn(fast_node, snap2["message"])


class TestResidentialAndLedger(unittest.TestCase):
    def _make_jp_channels(self):
        return {
            "daily": {"id": "daily", "label": "日常通用", "region": "日常", "port": 7892, "managed": False},
            "jp": {
                "id": "jp",
                "label": "日本家宽",
                "region": "日本",
                "port": 7893,
                "ctrl_port": 9093,
                "group": "JP",
                "managed": True,
                "default_locked_ip": "203.0.113.10",
                "default_lock_mode": "jp_residential",
                "trusted_country": "JP",
                "trusted_isp_keywords": ["biglobe", "sony", "nuro", "ntt", "softbank"],
                "blocked_isp_keywords": ["amazon", "aws", "sakura", "digitalocean"],
            },
        }

    def _make_jp_accounts(self):
        return [{"id": "acc_jp_main", "name": "日本主号", "channel": "jp", "kind": "chrome"}]

    def test_jp_residential_allows_trusted_isp_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_jp_channels(),
                accounts=self._make_jp_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {"current": "【8x】透传专线|日本sony家宽🇯🇵", "all": ["【8x】透传专线|日本sony家宽🇯🇵"]},
                switch_node_fn=lambda c, g, n: {},
                get_exit_ip_fn=lambda p: {"ip": "203.0.113.55", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                test_delay_fn=lambda c, n: 290,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            snap = eng.check_channel("jp")
            self.assertEqual(snap["status"], "ok")
            self.assertTrue(snap["ip_matched"])
            self.assertEqual(snap["locked_ip"], "203.0.113.55")
            self.assertEqual(snap["lock_mode"], "jp_residential")

    def test_jp_residential_blocks_datacenter_or_wrong_country(self):
        switched = []
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_jp_channels(),
                accounts=self._make_jp_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {"current": "【8x】透传专线|日本sony家宽🇯🇵", "all": ["【8x】透传专线|日本sony家宽🇯🇵"]},
                switch_node_fn=lambda c, g, n: switched.append(n) or {},
                get_exit_ip_fn=lambda p: {"ip": "153.120.1.1", "country": "JP", "org": "AS9370 SAKURA Internet Inc."},
                test_delay_fn=lambda c, n: 150,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            snap = eng.check_channel("jp")
            self.assertEqual(snap["status"], "ip_drift")
            self.assertFalse(snap["ip_matched"])
            self.assertEqual(switched, [])

            eng._get_exit_ip = lambda p: {"ip": "198.51.100.77", "country": "US", "org": "AS2518 BIGLOBE"}
            snap2 = eng.check_channel("jp")
            self.assertEqual(snap2["status"], "ip_drift")

    def test_event_deduplication(self):
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_jp_channels(),
                accounts=self._make_jp_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {"current": "【8x】透传专线|日本sony家宽🇯🇵", "all": ["【8x】透传专线|日本sony家宽🇯🇵"]},
                switch_node_fn=lambda c, g, n: {},
                get_exit_ip_fn=lambda p: {"ip": "153.120.1.1", "country": "JP", "org": "AS9370 SAKURA Internet Inc."},
                test_delay_fn=lambda c, n: 150,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            eng.check_channel("jp")
            eng.check_channel("jp")
            eng.check_channel("jp")
            events = eng.get_snapshot()["events"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["count"], 3)

    def test_ip_history_records_changes_without_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            cur_ip = {"ip": "203.0.113.10", "country": "JP", "city": "Tokyo", "org": "AS2527 Sony"}
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels=self._make_jp_channels(),
                accounts=self._make_jp_accounts(),
                port_check_fn=lambda p: True,
                get_group_fn=lambda c, g: {"current": "【8x】透传专线|日本sony家宽🇯🇵", "all": ["【8x】透传专线|日本sony家宽🇯🇵"]},
                switch_node_fn=lambda c, g, n: {},
                get_exit_ip_fn=lambda p: cur_ip,
                test_delay_fn=lambda c, n: 150,
                sleep_fn=lambda s: None,
                log_fn=lambda m: None,
            )
            eng.check_channel("jp")
            eng.check_channel("jp")
            self.assertEqual(len(eng.get_snapshot()["ip_history"]), 1)

            cur_ip = {"ip": "203.0.113.55", "country": "JP", "city": "Yokohama", "org": "AS2518 BIGLOBE"}
            eng._get_exit_ip = lambda p: cur_ip
            eng.check_channel("jp")
            hist = eng.get_snapshot()["ip_history"]
            self.assertEqual(len(hist), 2)
            self.assertEqual(hist[0]["ip"], "203.0.113.55")
            self.assertEqual(hist[0]["accounts"], "日本主号")
            self.assertEqual(hist[1]["ip"], "203.0.113.10")

    def test_account_note_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            accs = self._make_jp_accounts()
            eng = GuardEngine(
                state_file=state_path,
                channels=self._make_jp_channels(),
                accounts=accs,
                port_check_fn=lambda p: True,
                log_fn=lambda m: None,
            )
            res = eng.set_account_note("acc_jp_main", "  观察第4天，满7天后再操作  ")
            self.assertTrue(res["ok"])
            self.assertEqual(eng.get_snapshot()["account_notes"]["acc_jp_main"], "观察第4天，满7天后再操作")

            eng2 = GuardEngine(
                state_file=state_path,
                channels=self._make_jp_channels(),
                accounts=accs,
                log_fn=lambda m: None,
            )
            self.assertEqual(eng2.get_snapshot()["account_notes"]["acc_jp_main"], "观察第4天，满7天后再操作")

    def test_kill_switch_auto_stops_and_requires_resume(self):
        stopped = []
        respawned = []
        listening_flag = [True]
        ip_ref = [{"ip": "203.0.113.10", "country": "JP", "org": "AS2527 Sony"}]

        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels={
                    "jp": {
                        "id": "jp",
                        "label": "日本家宽",
                        "region": "日本",
                        "port": 17893,
                        "ctrl_port": 19093,
                        "group": "JP",
                        "managed": True,
                        "default_lock_mode": "strict_ip",
                        "default_locked_ip": "203.0.113.10",
                    }
                },
                accounts=self._make_jp_accounts(),
                port_check_fn=lambda _p: listening_flag[0],
                get_group_fn=lambda _c, _g: {"current": "nodeA", "all": ["nodeA"]},
                switch_node_fn=lambda _c, _g, _n: {},
                get_exit_ip_fn=lambda _p: ip_ref[0],
                test_delay_fn=lambda _c, _n: 120,
                respawn_fn=lambda cid, _n: [respawned.append(cid), listening_flag.__setitem__(0, True), True][2],
                stop_channel_fn=lambda cid, _p: [stopped.append(cid), listening_flag.__setitem__(0, False), True][2],
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )

            self.assertTrue(eng.set_kill_switch("jp", True)["ok"])
            snap1 = eng.check_channel("jp")
            self.assertEqual(snap1["status"], "ok")
            self.assertFalse(snap1["killed"])

            # 发生 IP 漂移应自动拉闸断流并停止通道
            ip_ref[0] = {"ip": "198.51.100.88", "country": "US", "org": "AS99999 Cloud"}
            snap2 = eng.check_channel("jp")
            self.assertEqual(stopped, ["jp"])
            self.assertTrue(snap2["killed"])
            self.assertEqual(snap2["status"], "alert")
            self.assertFalse(snap2["listening"])

            # 后续巡检不得擅自重新拉起已熔断通道
            respawned.clear()
            snap3 = eng.check_channel("jp")
            self.assertTrue(snap3["killed"])
            self.assertEqual(respawned, [])

            # 手动恢复后才重新拉起，且切回正常 IP 后恢复 ok
            ip_ref[0] = {"ip": "203.0.113.10", "country": "JP", "org": "AS2527 Sony"}
            res_res = eng.resume_channel("jp")
            self.assertTrue(res_res["ok"])
            self.assertEqual(respawned, ["jp"])
            self.assertFalse(res_res["snapshot"]["killed"])
            self.assertEqual(res_res["snapshot"]["status"], "ok")

            # 手动熔断与真实 GuardEngine -> mac_menubar 状态契约一致
            from src.mac_menubar import format_menubar_summary

            k_res = eng.kill_channel("jp")
            self.assertTrue(k_res["ok"])
            summary = format_menubar_summary(eng.get_snapshot())
            self.assertEqual(summary["title"], "🔴 RD")
            self.assertIn("已熔断停流", summary["channels"][0]["text"])


class TestSubscriptionAndExample(unittest.TestCase):
    def test_filter_and_merge_proxies(self):
        raw = [
            {"name": "【8x】透传专线|日本sony家宽🇯🇵"},
            {"name": "【8x】透传专线|美国Frontier家宽-02🇺🇸"},
            {"name": "【1x】美国Interserver机房🇺🇸"},
            {"name": "【1.5x】香港家宽🇭🇰"},
            {"name": "【10x】SS|美国Frontier家宽-02🇺🇸|不可直连"},
        ]
        rules = {
            "jp": {"include_all": ["日本"], "include_any": ["家宽", "樱花"], "exclude_any": ["不可直连"]},
            "us": {"include_all": ["美国", "家宽"], "include_any": [], "exclude_any": ["interserver", "honest", "机房", "不可直连"]},
        }
        grouped = filter_subscription_proxies(raw, rules)
        self.assertEqual([x["name"] for x in grouped["jp"]], ["【8x】透传专线|日本sony家宽🇯🇵"])
        self.assertEqual([x["name"] for x in grouped["us"]], ["【8x】透传专线|美国Frontier家宽-02🇺🇸"])

        merged, added = _merge_proxies(
            [{"name": "旧节点", "port": 1}, {"name": "【8x】透传专线|美国Frontier家宽-02🇺🇸", "port": 2}],
            [{"name": "【8x】透传专线|美国Frontier家宽-02🇺🇸", "port": 443}, {"name": "新增家宽", "port": 443}],
        )
        self.assertEqual(len(merged), 3)
        self.assertEqual(added, ["新增家宽"])
        self.assertEqual(merged[1]["port"], 443)

    def test_sync_from_clash_verge_prunes_dirty_nodes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            clash_dir = root / "clash"
            profiles_dir = clash_dir / "profiles"
            profiles_dir.mkdir(parents=True)
            (clash_dir / "profiles.yaml").write_text(
                yaml.safe_dump({
                    "current": "u1",
                    "items": [{"uid": "u1", "name": "测试家宽订阅", "file": "sub.yaml"}],
                }, allow_unicode=True),
                encoding="utf-8",
            )
            (profiles_dir / "sub.yaml").write_text(
                yaml.safe_dump({
                    "proxies": [
                        {"name": "【1.5x】中转|日本NTT家宽🇯🇵", "type": "vless", "server": "1.1.1.1", "port": 443},
                        {"name": "【1.5x】中转|日本樱花🇯🇵", "type": "vless", "server": "2.2.2.2", "port": 443},
                        {"name": "【1.5x】中转|美国Frontier家宽-02🇺🇸", "type": "vless", "server": "3.3.3.3", "port": 443},
                        {"name": "【1.5x】中转|美国一🇺🇸", "type": "vless", "server": "4.4.4.4", "port": 443},
                    ]
                }, allow_unicode=True),
                encoding="utf-8",
            )

            jp_cfg = root / "rt" / "jp" / "config.yaml"
            us_cfg = root / "rt" / "us" / "config.yaml"
            jp_cfg.parent.mkdir(parents=True)
            us_cfg.parent.mkdir(parents=True)
            jp_cfg.write_text(
                yaml.safe_dump({
                    "mixed-port": 7893,
                    "proxies": [
                        {"name": "【1.5x】中转|日本樱花🇯🇵", "type": "vless", "server": "2.2.2.2", "port": 443},
                        {"name": "【1.5x】中转|日本sony家宽🇯🇵", "type": "vless", "server": "5.5.5.5", "port": 443},
                    ],
                    "proxy-groups": [{"name": "JP", "type": "select", "proxies": ["【1.5x】中转|日本樱花🇯🇵", "【1.5x】中转|日本sony家宽🇯🇵"]}],
                }, allow_unicode=True),
                encoding="utf-8",
            )
            us_cfg.write_text(
                yaml.safe_dump({
                    "mixed-port": 7894,
                    "proxies": [
                        {"name": "【1x】美国Interserver机房🇺🇸", "type": "vless", "server": "6.6.6.6", "port": 443},
                        {"name": "【1.5x】中转|美国一🇺🇸", "type": "vless", "server": "4.4.4.4", "port": 443},
                    ],
                    "proxy-groups": [{"name": "US", "type": "select", "proxies": ["【1x】美国Interserver机房🇺🇸", "【1.5x】中转|美国一🇺🇸"]}],
                }, allow_unicode=True),
                encoding="utf-8",
            )

            channels = {
                "jp": {"label": "日本家宽", "managed": True, "config_path": jp_cfg, "ctrl_port": 9093, "group": "JP"},
                "us": {"label": "美国家宽", "managed": True, "config_path": us_cfg, "ctrl_port": 9094, "group": "US"},
            }
            sync_cfg = {
                "profile_keyword": "测试",
                "channel_rules": {
                    "jp": {"include_all": ["日本"], "include_any": ["家宽"], "exclude_any": ["樱花", "sakura", "不可直连"]},
                    "us": {"include_all": ["美国", "家宽"], "include_any": [], "exclude_any": ["interserver", "honest", "美国一"]},
                },
            }
            with patch("src.clash_client.get_group_info", return_value={"current": None, "all": []}), \
                 patch("src.clash_client.reload_config", return_value=True), \
                 patch("src.clash_client.switch_node", return_value={}):
                res = sync_from_clash_verge(clash_dir=clash_dir, channels=channels, sync_cfg=sync_cfg)

            self.assertTrue(res["ok"])
            jp_after = yaml.safe_load(jp_cfg.read_text(encoding="utf-8"))
            us_after = yaml.safe_load(us_cfg.read_text(encoding="utf-8"))
            self.assertEqual(
                [p["name"] for p in jp_after["proxies"]],
                ["【1.5x】中转|日本sony家宽🇯🇵", "【1.5x】中转|日本NTT家宽🇯🇵"],
            )
            self.assertEqual(jp_after["proxy-groups"][0]["proxies"], ["【1.5x】中转|日本sony家宽🇯🇵", "【1.5x】中转|日本NTT家宽🇯🇵"])
            self.assertEqual(
                [p["name"] for p in us_after["proxies"]],
                ["【1.5x】中转|美国Frontier家宽-02🇺🇸"],
            )
            self.assertEqual(us_after["proxy-groups"][0]["proxies"], ["【1.5x】中转|美国Frontier家宽-02🇺🇸"])
            for parsed in (jp_after, us_after):
                for key, val in DEFAULT_MIHOMO_STABILITY_OPTIONS.items():
                    self.assertEqual(parsed.get(key), val)

    def test_ensure_mihomo_stability_options_and_writers(self):
        cfg, changed = ensure_mihomo_stability_options({"keep-alive-idle": 0, "disable-keep-alive": True})
        self.assertTrue(changed)
        for key, val in DEFAULT_MIHOMO_STABILITY_OPTIONS.items():
            self.assertEqual(cfg[key], val)

        custom_cfg, custom_changed = ensure_mihomo_stability_options(
            {
                "keep-alive-idle": 30,
                "keep-alive-interval": 25,
                "disable-keep-alive": False,
                "unified-delay": False,
            }
        )
        self.assertFalse(custom_changed)
        self.assertEqual(custom_cfg["keep-alive-idle"], 30)
        self.assertEqual(custom_cfg["keep-alive-interval"], 25)
        self.assertFalse(custom_cfg["unified-delay"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_yaml = root / "config.yaml"
            raw_yaml.write_text(
                yaml.safe_dump({"mixed-port": 7893, "proxies": []}, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            self.assertTrue(ensure_mihomo_config_file_stability(raw_yaml))
            self.assertFalse(ensure_mihomo_config_file_stability(raw_yaml))
            reloaded = yaml.safe_load(raw_yaml.read_text(encoding="utf-8"))
            for key, val in DEFAULT_MIHOMO_STABILITY_OPTIONS.items():
                self.assertEqual(reloaded.get(key), val)
            keys = list(reloaded.keys())
            self.assertLess(keys.index("keep-alive-idle"), keys.index("proxies"))

            gen_path = write_channel_mihomo_config(
                "demo",
                17895,
                19095,
                "DEMO",
                [{"name": "n1", "type": "vless", "server": "example.com", "port": 443}],
                runtime_dir=root / "rt",
            )
            gen_cfg = yaml.safe_load(gen_path.read_text(encoding="utf-8"))
            for key, val in DEFAULT_MIHOMO_STABILITY_OPTIONS.items():
                self.assertEqual(gen_cfg.get(key), val)

    def test_switch_node_closes_stale_connections(self):
        with patch("src.clash_client.api_put") as mock_put, \
             patch("src.clash_client.close_all_connections", return_value=True) as mock_close, \
             patch("src.clash_client.get_group_info", return_value={"current": "新节点", "all": ["新节点"]}) as mock_grp:
            res = switch_node(9093, "JP", "新节点")
            self.assertEqual(res["current"], "新节点")
            mock_put.assert_called_once_with(9093, "/proxies/JP", {"name": "新节点"})
            mock_close.assert_called_once_with(9093)
            mock_grp.assert_called_once_with(9093, "JP")

            mock_put.reset_mock()
            mock_close.reset_mock()
            mock_grp.reset_mock()
            switch_node(9093, "JP", "旧节点", close_connections=False)
            mock_put.assert_called_once()
            mock_close.assert_not_called()
            mock_grp.assert_called_once()

    def test_example_config_valid_and_clean(self):
        ex_path = Path(__file__).resolve().parent.parent / "config.example.json"
        data = json.loads(ex_path.read_text(encoding="utf-8"))
        self.assertIn("channels", data)
        self.assertIn("accounts", data)
        self.assertGreaterEqual(len(data["accounts"]), 2)

    def test_ensure_account_icons_dynamic(self):
        accs = [
            {"id": "acc_alpha", "name": "Alpha", "region": "JP", "channel": "jp", "kind": "chrome", "taskbar_num": "A1", "taskbar_sub": "JP"},
            {"id": "acc_beta", "name": "Beta", "region": "US", "channel": "us", "kind": "chrome", "taskbar_num": "B2", "taskbar_sub": "US"},
        ]
        with tempfile.TemporaryDirectory() as td:
            icons = ensure_account_icons(Path(td), accounts=accs)
            self.assertEqual(set(icons.keys()), {"acc_alpha", "acc_beta"})
            for p in icons.values():
                self.assertTrue(p.exists())
                self.assertGreater(p.stat().st_size, 500)


if __name__ == "__main__":
    unittest.main()
