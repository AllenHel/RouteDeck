# -*- coding: utf-8 -*-
"""通用页面与节点通道配置管理单元测试与端到端 API 验证。"""

import http.server
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import yaml

from src import config, config_manager
from src.guard_engine import GuardEngine
from src.server import make_handler


class TestProxyUriAndPorts(unittest.TestCase):
    def test_parse_proxy_uri_variants(self):
        p1 = config_manager.parse_proxy_uri("http://alice:s3cr3t@198.51.100.10:8080")
        self.assertEqual(p1["type"], "http")
        self.assertEqual(p1["server"], "198.51.100.10")
        self.assertEqual(p1["port"], 8080)
        self.assertEqual(p1["username"], "alice")
        self.assertEqual(p1["password"], "s3cr3t")
        self.assertFalse(p1["tls"])

        p2 = config_manager.parse_proxy_uri("https://bob:pass2@proxy.example.com:8443")
        self.assertEqual(p2["type"], "http")
        self.assertTrue(p2["tls"])

        p3 = config_manager.parse_proxy_uri("socks5h://u1:p1@198.51.100.20:1080")
        self.assertEqual(p3["type"], "socks5")
        self.assertEqual(p3["port"], 1080)

        p4 = config_manager.parse_proxy_uri("198.51.100.30:3128:user4:pass4")
        self.assertEqual(p4["type"], "http")
        self.assertEqual(p4["username"], "user4")
        self.assertEqual(p4["password"], "pass4")

        p5 = config_manager.parse_proxy_uri("198.51.100.31:9000")
        self.assertEqual(p5["server"], "198.51.100.31")
        self.assertEqual(p5["port"], 9000)
        self.assertEqual(p5["username"], "")

    def test_parse_proxy_uri_invalid(self):
        with self.assertRaises(ValueError):
            config_manager.parse_proxy_uri("")
        with self.assertRaises(ValueError):
            config_manager.parse_proxy_uri("ftp://198.51.100.1:21")
        with self.assertRaises(ValueError):
            config_manager.parse_proxy_uri("198.51.100.1:99999")

    def test_allocate_free_port_skips_reserved_and_used(self):
        used = {7893, 7894}
        p = config_manager.allocate_free_port(7893, used, port_avail_fn=lambda _: True)
        self.assertEqual(p, 7895)

        p_res = config_manager.allocate_free_port(8082, set(), port_avail_fn=lambda _: True)
        self.assertEqual(p_res, 8084)


class TestConfigManagerCrudAndGuard(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.cfg_file = self.root / "config.local.json"
        self.rt_dir = self.root / "runtime"
        self.profiles_base = self.root / "ChromeProfiles"
        self.clash_dir = self.root / "clash"
        (self.clash_dir / "profiles").mkdir(parents=True, exist_ok=True)
        (self.clash_dir / "profiles.yaml").write_text(
            yaml.safe_dump(
                {
                    "current": "u1",
                    "items": [{"uid": "u1", "name": "DemoSub", "file": "sub1.yaml"}],
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        (self.clash_dir / "profiles" / "sub1.yaml").write_text(
            yaml.safe_dump(
                {
                    "proxies": [
                        {"name": "新加坡家宽-01", "type": "ss", "server": "203.0.113.1", "port": 443},
                        {"name": "新加坡不可直连", "type": "ss", "server": "203.0.113.2", "port": 443},
                        {"name": "日本家宽-01", "type": "ss", "server": "203.0.113.3", "port": 443},
                    ]
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        self.cfg_file.write_text(
            json.dumps(
                {
                    "app_name": "RouteDeck",
                    "panel": {"host": "127.0.0.1", "port": 7788},
                    "paths": {},
                    "channels": [],
                    "accounts": [],
                    "subscription_sync": {},
                    "health_checks": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.patches = [
            patch.object(config, "LOCAL_CONFIG_FILE", self.cfg_file),
            patch.object(config, "RUNTIME_DIR", self.rt_dir),
            patch.object(config, "CLASH_VERGE_DIR", self.clash_dir),
        ]
        for p in self.patches:
            p.start()
        config.reload_runtime_config()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        config.reload_runtime_config()
        self.tmp_dir.cleanup()

    def test_subscription_preview_and_channel_lifecycle(self):
        prev = config_manager.preview_subscription_nodes(
            profile_file="sub1.yaml",
            include_all=["新加坡"],
            include_any=[],
            exclude_any=["不可直连"],
            clash_dir=self.clash_dir,
        )
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["total"], 1)
        self.assertEqual(prev["names"], ["新加坡家宽-01"])

        res_sub = config_manager.create_channel(
            {
                "label": "新加坡专线",
                "region": "新加坡",
                "source_type": "subscription",
                "profile_file": "sub1.yaml",
                "include_all": ["新加坡"],
                "exclude_any": ["不可直连"],
            },
            start_process=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
            clash_dir=self.clash_dir,
            port_avail_fn=lambda _: True,
        )
        self.assertTrue(res_sub["ok"])
        ch = res_sub["channel"]
        self.assertEqual(ch["source_type"], "subscription")
        yaml_path = self.rt_dir / ch["id"] / "config.yaml"
        self.assertTrue(yaml_path.is_file())
        parsed_yaml = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed_yaml["mixed-port"], ch["port"])
        self.assertEqual([p["name"] for p in parsed_yaml["proxies"]], ["新加坡家宽-01"])

    def test_manual_proxy_sanitized_and_account_protection(self):
        res_mp = config_manager.create_channel(
            {
                "label": "美国静态独享",
                "region": "美国",
                "source_type": "manual_proxy",
                "proxy_uri": "socks5://u_demo:pw_demo@198.51.100.50:1080",
            },
            start_process=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
            port_avail_fn=lambda _: True,
        )
        self.assertTrue(res_mp["ok"])
        ch_mp = res_mp["channel"]
        self.assertTrue(ch_mp["manual_proxy_summary"]["has_password"])
        self.assertNotIn("pw_demo", json.dumps(ch_mp))

        res_loc = config_manager.create_channel(
            {
                "label": "本机日常",
                "region": "通用",
                "source_type": "local_port",
                "port": 17892,
            },
            start_process=False,
            config_file=self.cfg_file,
        )
        self.assertTrue(res_loc["ok"])
        ch_loc = res_loc["channel"]

        # 新建独立页面（自动补齐 https://）
        res_pg1 = config_manager.create_account(
            {
                "name": "店铺后台",
                "channel": ch_mp["id"],
                "env_mode": "isolated",
                "start_url": "example.com/shop",
            },
            config_file=self.cfg_file,
            profiles_base_dir=self.profiles_base,
            refresh_icons=False,
        )
        self.assertTrue(res_pg1["ok"])
        acc1 = res_pg1["account"]
        self.assertEqual(acc1["start_url"], "https://example.com/shop")
        runtime_acc1 = next(a for a in config.ACCOUNTS if a["id"] == acc1["id"])
        self.assertIn("https://example.com/shop", runtime_acc1["launch_args"])
        acc1_dir = Path(acc1["user_data_dir"])
        self.assertTrue(acc1_dir.is_dir())

        # 复用同一环境走不同节点必须拦截
        res_conflict = config_manager.create_account(
            {
                "name": "串线页面",
                "channel": ch_loc["id"],
                "env_mode": "reuse_account",
                "reuse_account_id": acc1["id"],
            },
            config_file=self.cfg_file,
            profiles_base_dir=self.profiles_base,
            refresh_icons=False,
        )
        self.assertFalse(res_conflict["ok"])
        self.assertIn("防串线", res_conflict["error"])

        # 复用同一环境走相同节点允许通过
        res_pg2 = config_manager.create_account(
            {
                "name": "店铺订单页",
                "channel": ch_mp["id"],
                "env_mode": "reuse_account",
                "reuse_account_id": acc1["id"],
                "start_url": "https://example.com/orders",
            },
            config_file=self.cfg_file,
            profiles_base_dir=self.profiles_base,
            refresh_icons=False,
        )
        self.assertTrue(res_pg2["ok"])
        self.assertEqual(res_pg2["account"]["user_data_dir"], acc1["user_data_dir"])

        # 删除仍有页面绑定的通道必须拦截
        res_del_ch_blocked = config_manager.delete_channel(
            ch_mp["id"], stop_process=False, config_file=self.cfg_file, runtime_dir=self.rt_dir
        )
        self.assertFalse(res_del_ch_blocked["ok"])
        self.assertIn("店铺后台", res_del_ch_blocked["error"])

        # 删除页面后，硬盘目录必须保留
        res_del_1 = config_manager.delete_account(acc1["id"], config_file=self.cfg_file)
        self.assertTrue(res_del_1["ok"])
        self.assertTrue(acc1_dir.is_dir())
        res_del_2 = config_manager.delete_account(res_pg2["account"]["id"], config_file=self.cfg_file)
        self.assertTrue(res_del_2["ok"])

        # 全部页面移除后允许删除通道
        res_del_ch_ok = config_manager.delete_channel(
            ch_mp["id"], stop_process=False, config_file=self.cfg_file, runtime_dir=self.rt_dir
        )
        self.assertTrue(res_del_ch_ok["ok"])

    def test_guard_engine_reload_and_http_api_e2e(self):
        state_file = self.root / "state.json"
        engine = GuardEngine(
            state_file=state_file,
            channels=config.CHANNELS,
            accounts=config.ACCOUNTS,
            port_check_fn=lambda _: False,
            log_fn=lambda _: None,
        )

        # 启动临时 HTTP 服务做端到端 API 验证
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(engine))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        def _req(method: str, path: str, body=None):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        try:
            st, data_opts = _req("GET", "/api/config/options")
            self.assertEqual(st, 200)
            self.assertTrue(data_opts["ok"])

            st, parsed = _req("POST", "/api/proxy/parse", {"uri": "http://u:p@198.51.100.8:8080"})
            self.assertEqual(st, 200)
            self.assertEqual(parsed["proxy"]["port"], 8080)

            st, ch_res = _req(
                "POST",
                "/api/channels",
                {"label": "API测试通道", "region": "测试", "source_type": "local_port", "port": 18899},
            )
            self.assertEqual(st, 200)
            ch_id = ch_res["channel"]["id"]
            self.assertIn(ch_id, engine.get_snapshot()["channels"])

            st, acc_res = _req(
                "POST",
                "/api/accounts",
                {
                    "name": "API测试页面",
                    "channel": ch_id,
                    "env_mode": "custom_dir",
                    "user_data_dir": str(self.profiles_base / "api_page"),
                    "start_url": "example.org",
                },
            )
            self.assertEqual(st, 200)
            acc_id = acc_res["account"]["id"]
            self.assertEqual(acc_res["account"]["start_url"], "https://example.org")

            st, upd_res = _req(
                "PUT",
                f"/api/accounts/{acc_id}",
                {"name": "API测试页面改名", "channel": ch_id, "start_url": "https://example.net"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(upd_res["account"]["name"], "API测试页面改名")

            st, del_acc = _req("DELETE", f"/api/accounts/{acc_id}")
            self.assertEqual(st, 200)
            self.assertTrue(del_acc["ok"])

            st, del_ch = _req("DELETE", f"/api/channels/{ch_id}")
            self.assertEqual(st, 200)
            self.assertNotIn(ch_id, engine.get_snapshot()["channels"])
        finally:
            engine.stop()
            server.shutdown()
            server.server_close()

    def test_remote_subscription_lifecycle_and_sanitized_proxies(self):
        with self.assertRaises(ValueError):
            config_manager.parse_subscription_yaml_bytes(b"dmxlc3M6Ly9ub3QteWFtbA==")

        sample_yaml = yaml.safe_dump(
            {
                "proxies": [
                    {
                        "name": "台湾家宽-01",
                        "type": "vless",
                        "server": "203.0.113.10",
                        "port": 443,
                        "tls": True,
                        "udp": True,
                        "uuid": "00000000-0000-0000-0000-000000000001",
                    },
                    {
                        "name": "香港专线-02",
                        "type": "ss",
                        "server": "203.0.113.11",
                        "port": 8388,
                        "password": "demo_pass_value",
                    },
                ]
            },
            allow_unicode=True,
        ).encode("utf-8")

        res_add = config_manager.create_remote_subscription(
            {"name": "机场A", "url": "https://sub.example.com/clash.yaml", "fetch_mode": "direct"},
            fetch_now=True,
            fetch_fn=lambda _u, _m, _p: sample_yaml,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertTrue(res_add["ok"])
        sub_obj = res_add["subscription"]
        sub_ref = sub_obj["ref"]
        self.assertEqual(sub_obj["proxy_count"], 2)

        all_subs = config_manager.list_all_subscriptions(
            clash_dir=self.clash_dir, config_file=self.cfg_file, runtime_dir=self.rt_dir
        )
        refs = [s["ref"] for s in all_subs["subscriptions"]]
        self.assertIn("clash:sub1.yaml", refs)
        self.assertIn(sub_ref, refs)

        # 严格脱敏与关键词/协议筛选校验
        listed = config_manager.list_subscription_proxies(
            sub_ref, query="台湾", proto="vless", clash_dir=self.clash_dir, runtime_dir=self.rt_dir
        )
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 1)
        item = listed["items"][0]
        self.assertEqual(item["name"], "台湾家宽-01")
        self.assertEqual(item["type"], "vless")
        self.assertNotIn("server", item)
        self.assertNotIn("uuid", item)
        self.assertNotIn("password", item)

        # 刷新、更新、删除清理缓存
        res_ref = config_manager.refresh_subscription(
            sub_ref,
            fetch_fn=lambda _u, _m, _p: sample_yaml,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertTrue(res_ref["ok"])

        res_upd = config_manager.update_remote_subscription(
            sub_obj["id"],
            {"name": "机场A改名", "fetch_mode": "proxy", "proxy_port": 7892},
            fetch_now=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertTrue(res_upd["ok"])
        self.assertEqual(res_upd["subscription"]["name"], "机场A改名")

        cache_file = self.rt_dir / "subscriptions" / f"{sub_obj['id']}.yaml"
        self.assertTrue(cache_file.is_file())
        res_del = config_manager.delete_remote_subscription(
            sub_obj["id"], config_file=self.cfg_file, runtime_dir=self.rt_dir
        )
        self.assertTrue(res_del["ok"])
        self.assertFalse(cache_file.exists())

    def test_selected_names_clash_settings_and_yaml_editor(self):
        # 用勾选节点新建通道
        res_ch = config_manager.create_channel(
            {
                "label": "极简Clash通道",
                "region": "新加坡",
                "source_type": "subscription",
                "sub_ref": "clash:sub1.yaml",
                "selected_names": ["新加坡家宽-01"],
            },
            start_process=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
            clash_dir=self.clash_dir,
            port_avail_fn=lambda _: True,
        )
        self.assertTrue(res_ch["ok"])
        ch = res_ch["channel"]
        ch_id = ch["id"]

        # 绑定一个页面以验证改端口联动
        res_pg = config_manager.create_account(
            {"name": "新加坡页", "channel": ch_id, "env_mode": "isolated"},
            config_file=self.cfg_file,
            profiles_base_dir=self.profiles_base,
            refresh_icons=False,
        )
        self.assertTrue(res_pg["ok"])
        acc_id = res_pg["account"]["id"]

        # 追加合并新节点
        res_app = config_manager.apply_subscription_proxies_to_channel(
            ch_id,
            sub_ref="clash:sub1.yaml",
            selected_names=["日本家宽-01"],
            replace=False,
            reload_running=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
            clash_dir=self.clash_dir,
        )
        self.assertTrue(res_app["ok"])
        self.assertEqual(res_app["total"], 2)

        # 更新专业参数（含 DNS、模式与变更端口）
        res_set = config_manager.update_channel_clash_settings(
            ch_id,
            {
                "mixed_port": 17910,
                "ctrl_port": 19110,
                "mode": "global",
                "allow_lan": True,
                "ipv6": False,
                "log_level": "info",
                "delay_test_url": "http://cp.cloudflare.com/generate_204",
                "dns": {
                    "enable": True,
                    "enhanced_mode": "fake-ip",
                    "nameserver": "223.5.5.5, 1.1.1.1",
                },
            },
            reload_running=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertTrue(res_set["ok"])
        settings = res_set["settings"]
        self.assertEqual(settings["mixed_port"], 17910)
        self.assertEqual(settings["mode"], "global")
        self.assertTrue(settings["allow_lan"])
        self.assertTrue(settings["dns"]["enable"])
        self.assertEqual(settings["proxy_count"], 2)

        # 验证绑定页面端口自动同步到 17910
        bound_acc = next(a for a in config.ACCOUNTS if a["id"] == acc_id)
        self.assertEqual(bound_acc["port"], 17910)

        # 非法 YAML 必须拦截且不覆盖
        bad_yaml = config_manager.save_channel_raw_yaml(
            ch_id,
            "mixed-port: 17910\nexternal-controller: 127.0.0.1:19110\nproxies: []\n",
            reload_running=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertFalse(bad_yaml["ok"])

        raw_res = config_manager.get_channel_raw_yaml(
            ch_id, config_file=self.cfg_file, runtime_dir=self.rt_dir
        )
        self.assertTrue(raw_res["ok"])
        parsed = yaml.safe_load(raw_res["yaml_text"])
        parsed["mode"] = "rule"
        parsed["rules"] = ["MATCH," + ch["group"]]
        good_yaml = config_manager.save_channel_raw_yaml(
            ch_id,
            yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False),
            reload_running=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
        )
        self.assertTrue(good_yaml["ok"])
        self.assertTrue((self.rt_dir / ch_id / "config.yaml.bak").is_file())
        saved_yaml = yaml.safe_load((self.rt_dir / ch_id / "config.yaml").read_text(encoding="utf-8"))
        from src.clash_client import ANTHROPIC_BLOCK_RULES
        match_idx = saved_yaml["rules"].index("MATCH," + ch["group"])
        for br in ANTHROPIC_BLOCK_RULES:
            self.assertIn(br, saved_yaml["rules"])
            self.assertLess(saved_yaml["rules"].index(br), match_idx)

    def test_floating_dock_menu_blocks_topmost_and_collapse(self):
        import time
        from src.floating_dock import FloatingDock

        dock = FloatingDock.__new__(FloatingDock)
        dock._menu_open = True
        dock._dialog_open = False
        dock._panel_dragging = False
        dock.pinned = False
        dock.expanded = True
        dock._expand_ts = time.monotonic() - 1.0

        called = {"topmost": 0, "geom": 0, "after": []}
        dock._ensure_topmost = lambda: called.__setitem__("topmost", called["topmost"] + 1)
        dock._apply_geometry = lambda expanded=False: called.__setitem__("geom", called["geom"] + 1)

        class _DummyRoot:
            def after(self, ms, fn):
                called["after"].append(ms)
                if ms < 500:
                    fn()
                return "job1"

            def focus_get(self):
                return None

        dock.root = _DummyRoot()
        dock._topmost_tick()
        dock._on_panel_focus_out()
        self.assertEqual(called["topmost"], 0)
        self.assertEqual(called["geom"], 0)

        dock._menu_open = False
        dock._topmost_tick()
        dock._on_panel_focus_out()
        self.assertEqual(called["topmost"], 1)
        self.assertEqual(called["geom"], 1)

    def test_sanitized_channel_preserves_and_deepcopies_node_tags(self):
        orig_tags = {
            "JP-Stable-Node": {"text": "AI推荐·长连稳", "level": "ok"},
            "JP-ShortTimeout-Node": {"text": "仅网页·AI易断", "level": "warn"},
        }
        ch = {
            "id": "jp_demo",
            "label": "示例日本通道",
            "region": "日本",
            "port": 17893,
            "ctrl_port": 19093,
            "group": "JP",
            "managed": True,
            "source_type": "subscription",
            "node_tags": orig_tags,
        }
        out = config_manager._sanitized_channel_dict(ch, {})
        self.assertEqual(out["node_tags"], orig_tags)
        out["node_tags"]["JP-Stable-Node"]["text"] = "已修改"
        self.assertEqual(orig_tags["JP-Stable-Node"]["text"], "AI推荐·长连稳")

    def test_set_channel_node_tag_crud(self):
        res_ch = config_manager.create_channel(
            {
                "label": "日本测试",
                "source_type": "subscription",
                "profile_file": "sub1.yaml",
                "include_all": ["日本"],
            },
            start_process=False,
            config_file=self.cfg_file,
            runtime_dir=self.rt_dir,
            clash_dir=self.clash_dir,
        )
        self.assertTrue(res_ch["ok"])
        ch_id = res_ch["channel"]["id"]

        # 1. 新增节点标注
        r1 = config_manager.set_channel_node_tag(
            ch_id,
            "JP-Stable-Node",
            text="AI推荐·长连稳",
            level="ok",
            config_file=self.cfg_file,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["tag"], {"text": "AI推荐·长连稳", "level": "ok"})
        saved1 = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        ch1 = next(c for c in saved1["channels"] if c["id"] == ch_id)
        self.assertEqual(ch1["node_tags"]["JP-Stable-Node"], {"text": "AI推荐·长连稳", "level": "ok"})

        # 2. 更新并校验非法 level 回退与长度截断
        long_txt = "A" * 45
        r2 = config_manager.set_channel_node_tag(
            ch_id,
            "JP-Stable-Node",
            text=long_txt,
            level="unknown_lvl",
            config_file=self.cfg_file,
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["tag"], {"text": "A" * 32, "level": "info"})

        # 3. 空 text 清除标注并清理空 node_tags
        r3 = config_manager.set_channel_node_tag(
            ch_id,
            "JP-Stable-Node",
            text="   ",
            level="warn",
            config_file=self.cfg_file,
        )
        self.assertTrue(r3["ok"])
        self.assertIsNone(r3["tag"])
        self.assertEqual(r3["node_tags"], {})
        saved3 = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        ch3 = next(c for c in saved3["channels"] if c["id"] == ch_id)
        self.assertNotIn("node_tags", ch3)

        # 4. 不存在通道与非托管通道均拦截
        r_missing = config_manager.set_channel_node_tag(
            "missing_ch", "NodeA", text="测试", config_file=self.cfg_file
        )
        self.assertFalse(r_missing["ok"])
        r_unmanaged = config_manager.set_channel_node_tag(
            "daily", "NodeA", text="测试", config_file=self.cfg_file
        )
        self.assertFalse(r_unmanaged["ok"])


class TestUpdater(unittest.TestCase):
    def test_parse_semver(self):
        from src import updater

        self.assertEqual(updater.parse_semver("v1.2.0"), (1, 2, 0))
        self.assertEqual(updater.parse_semver("1.3.2"), (1, 3, 2))
        self.assertEqual(updater.parse_semver("v2.0.1-rc1"), (2, 0, 1))
        self.assertEqual(updater.parse_semver("bad"), (0, 0, 0))

    def test_check_for_updates_release_tag_fallback_and_errors(self):
        from src import updater

        # 1. Release 接口返回更高版本
        res_new = updater.check_for_updates(
            force=True,
            current_version="1.2.0",
            fetch_json_fn=lambda _u: {
                "tag_name": "v1.3.0",
                "html_url": "https://github.com/AllenHel/RouteDeck/releases/tag/v1.3.0",
                "body": "新增功能",
            },
        )
        self.assertTrue(res_new["has_update"])
        self.assertEqual(res_new["latest_version"], "1.3.0")
        self.assertEqual(res_new["error"], "")

        # 2. Release 返回 404 时自动兜底查 Tags
        def _tag_only_fetch(url: str):
            if url.endswith("/releases/latest"):
                err = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                raise err
            return [{"name": "v1.1.0"}, {"name": "v1.2.5"}]

        res_tag = updater.check_for_updates(
            force=True, current_version="1.2.0", fetch_json_fn=_tag_only_fetch
        )
        self.assertTrue(res_tag["has_update"])
        self.assertEqual(res_tag["latest_version"], "1.2.5")
        self.assertTrue(res_tag["release_url"].endswith("/releases"))

        # 3. 已是最新版
        res_same = updater.check_for_updates(
            force=True,
            current_version="1.2.0",
            fetch_json_fn=lambda _u: {"tag_name": "v1.2.0"},
        )
        self.assertFalse(res_same["has_update"])

        # 4. 网络异常优雅降级
        def _fail_fetch(_u: str):
            raise OSError("network timeout")

        res_err = updater.check_for_updates(
            force=True, current_version="1.2.0", fetch_json_fn=_fail_fetch
        )
        self.assertFalse(res_err["has_update"])
        self.assertIn("检查更新失败", res_err["error"])

    def test_status_and_update_endpoint_and_menubar_summary(self):
        from src import updater
        from src.mac_menubar import format_menubar_summary

        engine = GuardEngine(
            channels=config.CHANNELS,
            accounts=config.ACCOUNTS,
            port_check_fn=lambda _: False,
            log_fn=lambda _: None,
        )
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(engine))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with patch.object(
                updater,
                "check_for_updates",
                return_value={
                    "checked": True,
                    "current_version": "1.2.0",
                    "latest_version": "1.4.0",
                    "has_update": True,
                    "release_url": "https://github.com/AllenHel/RouteDeck/releases/tag/v1.4.0",
                    "release_notes": "test",
                    "checked_at": "2026-12-17 11:00:00",
                    "error": "",
                },
            ):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/update/check", data=b"{}", method="POST"
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    chk_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(chk_data["has_update"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
                st_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(st_data["version"], config.APP_VERSION)
            self.assertIn("update_info", st_data)

            summary = format_menubar_summary(
                {
                    "overall": "ok",
                    "channels": {},
                    "accounts": [],
                    "update_info": {
                        "has_update": True,
                        "latest_version": "1.4.0",
                        "release_url": "https://example.com",
                    },
                }
            )
            self.assertTrue(summary["update_info"]["has_update"])
            self.assertEqual(summary["update_info"]["latest_version"], "1.4.0")

            # 安全边界校验：外部 Origin / 恶意 Host 拦截，响应含安全头
            bad_origin_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/update/check",
                data=b"{}",
                method="POST",
                headers={"Origin": "https://evil.example"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_o:
                urllib.request.urlopen(bad_origin_req, timeout=5)
            self.assertEqual(ctx_o.exception.code, 403)

            bad_host_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/health",
                headers={"Host": "evil.example:7788"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_h:
                urllib.request.urlopen(bad_host_req, timeout=5)
            self.assertEqual(ctx_h.exception.code, 403)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as h_resp:
                self.assertEqual(h_resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(h_resp.headers.get("X-Frame-Options"), "DENY")
        finally:
            engine.stop()
            server.shutdown()
            server.server_close()

    def test_dns_preserve_rollback_config_error_and_privacy_regex(self):
        # 1. 保留现有高级 DNS 字段并在热重载失败时自动回滚
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "config.local.json"
            rt_dir = td_path / "runtime"
            ch_dir = rt_dir / "jp"
            ch_dir.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(
                json.dumps(
                    {
                        "channels": [
                            {
                                "id": "jp",
                                "label": "日本",
                                "region": "日本",
                                "port": 17893,
                                "ctrl_port": 19093,
                                "group": "JP",
                                "managed": True,
                                "config_path": "runtime/jp/config.yaml",
                            }
                        ],
                        "accounts": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            yaml_path = ch_dir / "config.yaml"
            orig_yaml = yaml.safe_dump(
                {
                    "mixed-port": 17893,
                    "external-controller": "127.0.0.1:19093",
                    "mode": "rule",
                    "dns": {
                        "enable": True,
                        "enhanced-mode": "fake-ip",
                        "nameserver": ["223.5.5.5"],
                        "fallback": ["https://1.1.1.1/dns-query"],
                        "fake-ip-filter": ["*.lan"],
                    },
                    "proxies": [{"name": "p1", "type": "http", "server": "198.51.100.1", "port": 8080}],
                    "proxy-groups": [{"name": "JP", "type": "select", "proxies": ["p1"]}],
                    "rules": ["MATCH,JP"],
                },
                allow_unicode=True,
                sort_keys=False,
            )
            yaml_path.write_text(orig_yaml, encoding="utf-8")

            ok_res = config_manager.update_channel_clash_settings(
                "jp",
                {"mode": "global", "dns": {"enable": True, "enhanced_mode": "redir-host", "nameserver": "8.8.8.8"}},
                reload_running=True,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                reload_fn=lambda _p, _path: True,
                port_check_fn=lambda p: p == 19093,
            )
            self.assertTrue(ok_res["ok"])
            updated_yaml = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_yaml["dns"]["fallback"], ["https://1.1.1.1/dns-query"])
            self.assertEqual(updated_yaml["dns"]["fake-ip-filter"], ["*.lan"])
            self.assertEqual(updated_yaml["mode"], "global")

            # 热重载失败应回滚 YAML 与 JSON 端口
            fail_res = config_manager.update_channel_clash_settings(
                "jp",
                {"mixed_port": 17899, "mode": "direct"},
                reload_running=True,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                stop_fn=lambda _id, _path: True,
                respawn_fn=lambda _id, _n: False,
                port_check_fn=lambda p: p == 19093,
            )
            self.assertFalse(fail_res["ok"])
            self.assertIn("已自动回滚", fail_res["error"])
            restored_yaml = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            self.assertEqual(restored_yaml["mixed-port"], 17893)
            self.assertEqual(restored_yaml["mode"], "global")

            # 2. 损坏 config.local.json 应记录 CONFIG_ERROR 且不静默回落示例
            bad_json = td_path / "bad.json"
            bad_json.write_text("{broken json", encoding="utf-8")
            with patch.object(config, "LOCAL_CONFIG_FILE", bad_json), patch.object(
                config, "LOG_FILE", td_path / "guard.log"
            ):
                loaded, is_ex, err = config._load_raw_config()
                self.assertEqual(loaded, {})
                self.assertFalse(is_ex)
                self.assertIn("解析失败", err)

        # 3. 隐私审计可识别 JSON 引号形式密钥且忽略占位词
        from scripts import privacy_audit

        secret_sample = '{"pass' + 'word": "RealSecretValue12345"}'
        self.assertTrue(privacy_audit.has_secret_leak(secret_sample))
        self.assertFalse(privacy_audit.has_secret_leak('{"token": "your_token_here_placeholder"}'))

    def test_create_channel_custom_ports_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "config.local.json"
            rt_dir = td_path / "runtime"
            cfg_file.write_text(json.dumps({"channels": [], "accounts": []}), encoding="utf-8")

            # 1. 手动指定可用 port 和 ctrl_port
            r_ok = config_manager.create_channel(
                {
                    "label": "自定义端口通道",
                    "source_type": "manual_proxy",
                    "proxy_type": "http",
                    "server": "198.51.100.10",
                    "proxy_port": 8080,
                    "port": 17921,
                    "ctrl_port": 19121,
                },
                start_process=False,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                port_avail_fn=lambda p: p not in {17999},
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["channel"]["port"], 17921)
            self.assertEqual(r_ok["channel"]["ctrl_port"], 19121)

            # 2. 拦截系统保留端口 / 已分配端口 / 被系统占用端口 / 代理与控制同端口
            r_resv = config_manager.create_channel(
                {"label": "坏端口1", "source_type": "manual_proxy", "server": "198.51.100.10", "proxy_port": 8080, "port": 7788},
                start_process=False, config_file=cfg_file, runtime_dir=rt_dir, port_avail_fn=lambda _p: True,
            )
            self.assertFalse(r_resv["ok"])
            self.assertIn("保留端口", r_resv["error"])

            r_dup = config_manager.create_channel(
                {"label": "坏端口2", "source_type": "manual_proxy", "server": "198.51.100.10", "proxy_port": 8080, "port": 17921},
                start_process=False, config_file=cfg_file, runtime_dir=rt_dir, port_avail_fn=lambda _p: True,
            )
            self.assertFalse(r_dup["ok"])
            self.assertIn("已有通道占用", r_dup["error"])

            r_busy = config_manager.create_channel(
                {"label": "坏端口3", "source_type": "manual_proxy", "server": "198.51.100.10", "proxy_port": 8080, "port": 17999},
                start_process=False, config_file=cfg_file, runtime_dir=rt_dir, port_avail_fn=lambda p: p != 17999,
            )
            self.assertFalse(r_busy["ok"])
            self.assertIn("其他程序占用", r_busy["error"])

            r_same = config_manager.create_channel(
                {"label": "坏端口4", "source_type": "manual_proxy", "server": "198.51.100.10", "proxy_port": 8080, "port": 17922, "ctrl_port": 17922},
                start_process=False, config_file=cfg_file, runtime_dir=rt_dir, port_avail_fn=lambda _p: True,
            )
            self.assertFalse(r_same["ok"])
            self.assertIn("不能相同", r_same["error"])

            # 3. 留空端口自动分配
            r_auto = config_manager.create_channel(
                {"label": "自动端口", "source_type": "manual_proxy", "server": "198.51.100.10", "proxy_port": 8080},
                start_process=False, config_file=cfg_file, runtime_dir=rt_dir, port_avail_fn=lambda _p: True,
            )
            self.assertTrue(r_auto["ok"])
            self.assertGreaterEqual(r_auto["channel"]["port"], 7893)

    def test_drawer_badge_geometry_windows_and_macos(self):
        # Windows 非最大化窗口：贴在右上角问问 Gemini 左侧，展开时右锚点固定并向左拉开
        win_rect = [100, 50, 1300, 850]
        cx, cy, cw, ch = config.compute_drawer_badge_rect(
            win_rect, expanded=False, expanded_w=260, platform_name="windows", right_reserve=280, collapsed_w=14, height=28
        )
        ex, ey, ew, eh = config.compute_drawer_badge_rect(
            win_rect, expanded=True, expanded_w=260, platform_name="windows", right_reserve=280, collapsed_w=14, height=28
        )
        self.assertEqual((cw, ch), (14, 28))
        self.assertEqual((ew, eh), (260, 28))
        self.assertEqual(cy, 57)
        self.assertEqual(cy, ey)
        self.assertEqual(cx + cw, ex + ew)
        self.assertEqual(cx + cw, 1300 - 280)

        # Windows 最大化窗口 (top=-8, right=2568)：精准贴合 Gemini 左侧 [2274, 6, 14, 28]
        mx, my, mw, mh = config.compute_drawer_badge_rect(
            [-8, -8, 2568, 1448], expanded=False, expanded_w=260, platform_name="windows"
        )
        self.assertEqual((mx, my, mw, mh), (2274, 6, 14, 28))

        # 窄窗口边界不越界到窗口左侧之外
        nx, _ny, nw, _nh = config.compute_drawer_badge_rect(
            [100, 50, 420, 450], expanded=True, expanded_w=300, platform_name="windows", right_reserve=280, collapsed_w=14, height=28
        )
        self.assertGreaterEqual(nx, 116)
        self.assertLessEqual(nx + nw, 420 - 16)

    def test_desktop_app_crud_and_path_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.local.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "app_name": "RouteDeck",
                        "channels": [
                            {"id": "us", "label": "美国家宽", "region": "美国", "port": 17894, "managed": True},
                            {"id": "jp", "label": "日本家宽", "region": "日本", "port": 17893, "managed": True},
                        ],
                        "accounts": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 1. 向后兼容：只填进程名（仅切窗）
            r_pin = config_manager.create_account(
                {"name": "仅置顶软件", "channel": "us", "env_mode": "app", "process_name": "LegacyTool.exe"},
                config_file=cfg_file,
                refresh_icons=False,
            )
            self.assertTrue(r_pin["ok"])
            acc_pin = r_pin["account"]
            self.assertEqual(acc_pin["process_name"], "LegacyTool.exe")
            self.assertNotIn("executable_path", acc_pin)

            # 2. 填程序路径：自动提取进程名、默认开启 proxy_inject、解析附加参数
            fake_exe = root / "DemoApp.exe"
            fake_exe.write_bytes(b"MZ")
            r_app = config_manager.create_account(
                {
                    "name": "托管客户端",
                    "channel": "us",
                    "env_mode": "app",
                    "executable_path": f'"{fake_exe}"',
                    "app_args": '--lang=en-US "--profile=Main Profile"',
                },
                config_file=cfg_file,
                refresh_icons=False,
            )
            self.assertTrue(r_app["ok"])
            acc = r_app["account"]
            self.assertEqual(acc["process_name"], "DemoApp.exe")
            self.assertEqual(acc["executable_path"], str(fake_exe))
            self.assertTrue(acc["proxy_inject"])
            self.assertEqual(acc["app_args"], ["--lang=en-US", "--profile=Main Profile"])

            # 3. .lnk 快捷方式解析与 macOS .app Info.plist 解析
            lnk_file = root / "DemoApp.lnk"
            lnk_file.write_bytes(b"L")
            res_lnk = config_manager.resolve_desktop_app_path(
                str(lnk_file),
                platform_name="windows",
                shortcut_resolver=lambda _p: {"target": str(fake_exe), "args": "--flag=1"},
            )
            self.assertTrue(res_lnk["ok"])
            self.assertTrue(res_lnk["resolved_from_shortcut"])
            self.assertEqual(res_lnk["process_name"], "DemoApp.exe")
            self.assertEqual(res_lnk["app_args"], ["--flag=1"])

            import plistlib
            mac_app = root / "MyClient.app"
            (mac_app / "Contents" / "MacOS").mkdir(parents=True)
            (mac_app / "Contents" / "MacOS" / "MyClientBin").write_bytes(b"#!/bin/sh\n")
            with (mac_app / "Contents" / "Info.plist").open("wb") as fp:
                plistlib.dump({"CFBundleDisplayName": "My Client", "CFBundleExecutable": "MyClientBin"}, fp)
            res_mac = config_manager.resolve_desktop_app_path(str(mac_app), platform_name="macos")
            self.assertTrue(res_mac["ok"])
            self.assertEqual(res_mac["name"], "My Client")
            self.assertEqual(res_mac["process_name"], "MyClientBin")

            # 4. 更新通道后保留托管字段
            r_upd = config_manager.update_account(
                acc["id"],
                {"channel": "jp"},
                config_file=cfg_file,
                refresh_icons=False,
            )
            self.assertTrue(r_upd["ok"])
            self.assertEqual(r_upd["account"]["port"], 17893)
            self.assertTrue(r_upd["account"]["proxy_inject"])

    def test_desktop_app_proxy_helpers_and_state_evaluation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            electron_dir = root / "electron_app"
            electron_dir.mkdir()
            (electron_dir / "resources.pak").write_bytes(b"pak")
            exe_p = electron_dir / "App.exe"
            exe_p.write_bytes(b"MZ")

            env = config.build_app_proxy_env(7894, acc_id="app_test", base_env={"PATH": "/usr/bin"})
            self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7894")
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7894")
            self.assertEqual(env["ALL_PROXY"], "http://127.0.0.1:7894")
            self.assertEqual(env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"], "--proxy-server=http://127.0.0.1:7894")
            self.assertEqual(env["ROUTEDECK_PROXY_PORT"], "7894")

            self.assertTrue(config.is_chromium_like_executable(exe_p))
            args = config.build_app_launch_args(exe_p, 7894, extra_args=["--lang=en"], proxy_inject=True)
            self.assertEqual(args, ["--proxy-server=http://127.0.0.1:7894", "--lang=en"])

            acc = {"id": "app1", "name": "TestApp", "port": 7894, "executable_path": str(exe_p), "proxy_inject": True}
            self.assertEqual(config.evaluate_managed_app_state(acc, set(), {}, None)[0], "stopped")
            self.assertEqual(
                config.evaluate_managed_app_state(
                    acc, {1001}, {1001: "App.exe"}, {"port": 7894, "tracked_pids": [1001], "launched_at": 100.0}
                )[0],
                "managed_ok",
            )
            self.assertEqual(
                config.evaluate_managed_app_state(
                    acc, {2002}, {2002: "App.exe"}, {"port": 7894, "tracked_pids": [1001], "launched_at": 100.0},
                    proc_create_times={2002: 100.5},
                )[0],
                "managed_ok",
            )
            self.assertEqual(
                config.evaluate_managed_app_state(
                    acc, {3003}, {3003: "App.exe"}, {"port": 7893, "tracked_pids": [3003], "launched_at": 100.0}
                )[0],
                "port_mismatch",
            )
            self.assertEqual(
                config.evaluate_managed_app_state(acc, {4004}, {4004: "App.exe"}, None)[0],
                "unsafe_external",
            )
            self.assertEqual(
                config.evaluate_managed_app_state({**acc, "proxy_inject": False}, {4004}, {}, None)[0],
                "unmanaged",
            )

    def test_win_launch_or_focus_managed_app_strict_guard(self):
        if sys.platform != "win32":
            return
        from src import window_manager
        from src.platform import window_win

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe_p = root / "ElectronTool.exe"
            exe_p.write_bytes(b"MZ")
            (root / "resources.pak").write_bytes(b"pak")
            rec_file = root / "managed_apps.json"

            acc = {
                "id": "app_demo",
                "name": "测试客户端",
                "region": "美国",
                "channel": "us",
                "port": 17894,
                "kind": "app",
                "process_name": "ElectronTool.exe",
                "executable_path": str(exe_p),
                "app_args": ["--demo"],
                "proxy_inject": True,
            }

            # 1. 外部未受控运行 -> 严格拦截
            with patch.object(window_win, "ACCOUNTS", [acc]), patch.object(
                window_win,
                "_match_windows_to_accounts",
                return_value=(
                    {"app_demo": {"running": True, "app_proxy_state": "unsafe_external", "app_proxy_warning": "外部手动启动，已拦截"}},
                    {"unsafe_default_pids": set()},
                ),
            ):
                r_block = window_manager.launch_or_focus(
                    "app_demo", port_check_fn=lambda _p: True, records_file=rec_file
                )
                self.assertFalse(r_block["ok"])
                self.assertIn("已拦截", r_block["error"])

            # 2. 端口离线 -> 阻止启动
            with patch.object(window_win, "ACCOUNTS", [acc]), patch.object(
                window_win,
                "_match_windows_to_accounts",
                return_value=({"app_demo": {"running": False, "app_proxy_state": "stopped"}}, {"unsafe_default_pids": set()}),
            ):
                r_off = window_manager.launch_or_focus(
                    "app_demo", port_check_fn=lambda _p: False, records_file=rec_file
                )
                self.assertFalse(r_off["ok"])
                self.assertIn("防裸连", r_off["error"])

            # 3. 正常带代理启动并写入托管记录
            captured = {}

            class _FakeProc:
                pid = 54321

            def _fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env") or {}
                return _FakeProc()

            with patch.object(window_win, "ACCOUNTS", [acc]), patch.object(
                window_win,
                "_match_windows_to_accounts",
                return_value=({"app_demo": {"running": False, "app_proxy_state": "stopped"}}, {"unsafe_default_pids": set()}),
            ):
                r_ok = window_manager.launch_or_focus(
                    "app_demo",
                    channel_snapshot={"us": {"status": "ok", "killed": False}},
                    port_check_fn=lambda _p: True,
                    popen_fn=_fake_popen,
                    records_file=rec_file,
                )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(captured["cmd"][0], str(exe_p))
            self.assertIn("--proxy-server=http://127.0.0.1:17894", captured["cmd"])
            self.assertIn("--demo", captured["cmd"])
            self.assertEqual(captured["env"]["HTTP_PROXY"], "http://127.0.0.1:17894")
            saved = config.load_managed_app_records(rec_file)
            self.assertEqual(saved["app_demo"]["port"], 17894)
            self.assertIn(54321, saved["app_demo"]["tracked_pids"])

    def test_server_blocks_anthropic_ua_and_serves_robots_txt(self):
        import http.server
        import threading
        import urllib.error
        import urllib.request
        from src.server import make_handler

        class _DummyEngine:
            def get_snapshot(self):
                return {"channels": {}, "overall": "ok"}

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(_DummyEngine()))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req_robots = urllib.request.Request(
                f"http://127.0.0.1:{port}/robots.txt",
                headers={"User-Agent": "RouteDeck-Test/1.0"},
            )
            with opener.open(req_robots, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertIn("User-agent: ClaudeBot", body)
                self.assertIn("Disallow: /", body)

            for bad_ua in ("ClaudeBot/1.0", "Mozilla/5.0 anthropic-ai", "claude-code/1.0"):
                req_blocked = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/health",
                    headers={"User-Agent": bad_ua},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_blocked, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
