# -*- coding: utf-8 -*-
"""IP 纯净度、主流 AI 解锁探测、自动打标保护与批量温和扫描单元测试。"""

import json
from pathlib import Path
import tempfile
import time
import unittest
import yaml

from src.core import ai_probe
from src.guard_engine import GuardEngine
from src.services import channel_service, subscription_service


def _mk_resp(status=200, url="", body="", headers=None, latency_ms=120, error=""):
    return {
        "ok": 200 <= status < 400,
        "status": status,
        "final_url": url,
        "headers": headers or {},
        "body": body,
        "latency_ms": latency_ms,
        "error": error,
    }


class TestAiProbeCore(unittest.TestCase):
    def test_no_anthropic_or_claude_domains(self):
        src_text = (Path(__file__).resolve().parent.parent / "src" / "core" / "ai_probe.py").read_text(
            encoding="utf-8"
        ).lower()
        for forbidden in ("anthropic.com", "claude.ai", "claude.com", "clau.de"):
            self.assertNotIn(forbidden, src_text)

    def test_check_ai_services_all_ok(self):
        def fake_http(_port, url, timeout=8.0, headers=None):
            if "gemini.google.com" in url:
                return _mk_resp(200, url, "<html>Gemini</html>", latency_ms=180)
            if "generativelanguage.googleapis.com" in url:
                return _mk_resp(400, url, '{"error":{"message":"API key not valid."}}', latency_ms=150)
            if "cdn-cgi/trace" in url:
                return _mk_resp(200, url, "fl=1\nloc=JP\n", latency_ms=90)
            if "chatgpt.com" in url:
                return _mk_resp(200, url, "<html>ChatGPT</html>", latency_ms=210)
            if "api.openai.com" in url:
                return _mk_resp(401, url, '{"error":{"code":"invalid_api_key"}}', latency_ms=130)
            return _mk_resp(0, url, "", error="unexpected")

        res = ai_probe.check_ai_services_via_port(19100, http_probe_fn=fake_http)
        self.assertEqual(res["gemini_web"]["status"], "ok")
        self.assertEqual(res["gemini_api"]["status"], "ok")
        self.assertEqual(res["chatgpt_web"]["status"], "ok")
        self.assertIn("JP", res["chatgpt_web"]["label"])
        self.assertEqual(res["openai_api"]["status"], "ok")

    def test_check_ai_services_blocked_challenge_and_errors(self):
        def fake_http(_port, url, timeout=8.0, headers=None):
            if "gemini.google.com" in url:
                return _mk_resp(200, "https://gemini.google.com/unsupported", "not available in your country")
            if "generativelanguage.googleapis.com" in url:
                return _mk_resp(400, url, '{"error":{"message":"User location is not supported for the API use."}}')
            if "cdn-cgi/trace" in url:
                return _mk_resp(200, url, "loc=US\n")
            if "chatgpt.com" in url:
                return _mk_resp(403, url, "Just a moment...", headers={"cf-mitigated": "challenge"})
            if "api.openai.com" in url:
                return _mk_resp(429, url, "rate limited")
            return _mk_resp(0, url, "", error="timeout")

        res = ai_probe.check_ai_services_via_port(19100, http_probe_fn=fake_http)
        self.assertEqual(res["gemini_web"]["status"], "blocked")
        self.assertEqual(res["gemini_api"]["status"], "blocked")
        self.assertEqual(res["chatgpt_web"]["status"], "challenge")
        self.assertEqual(res["openai_api"]["status"], "challenge")

        # 香港出口直接在 trace 拦截
        def hk_http(_port, url, timeout=8.0, headers=None):
            if "cdn-cgi/trace" in url:
                return _mk_resp(200, url, "loc=HK\n")
            return _mk_resp(0, url, "", error="timeout")

        res_hk = ai_probe.check_ai_services_via_port(19100, http_probe_fn=hk_http)
        self.assertEqual(res_hk["chatgpt_web"]["status"], "blocked")
        self.assertIn("HK", res_hk["chatgpt_web"]["label"])
        self.assertEqual(res_hk["gemini_web"]["status"], "error")
        self.assertEqual(res_hk["openai_api"]["status"], "error")

    def test_stability_levels(self):
        seq = iter([
            _mk_resp(204, latency_ms=150),
            _mk_resp(204, latency_ms=200),
            _mk_resp(204, latency_ms=180),
        ])
        s_ok = ai_probe.check_connection_stability_via_port(
            19100, rounds=3, interval_sec=0.0, http_probe_fn=lambda *a, **kw: next(seq)
        )
        self.assertEqual(s_ok["level"], "ok")
        self.assertEqual(s_ok["success"], 3)

        seq2 = iter([
            _mk_resp(204, latency_ms=180),
            _mk_resp(0, error="timeout"),
            _mk_resp(204, latency_ms=220),
        ])
        s_warn = ai_probe.check_connection_stability_via_port(
            19100, rounds=3, interval_sec=0.0, http_probe_fn=lambda *a, **kw: next(seq2)
        )
        self.assertEqual(s_warn["level"], "warn")
        self.assertEqual(s_warn["success"], 2)

        s_bad = ai_probe.check_connection_stability_via_port(
            19100, rounds=3, interval_sec=0.0, http_probe_fn=lambda *a, **kw: _mk_resp(0, error="timeout")
        )
        self.assertEqual(s_bad["level"], "bad")
        self.assertEqual(s_bad["success"], 0)

    def test_purity_and_summary_combinations(self):
        svcs_both = {
            "gemini_web": {"status": "ok", "label": "可用"},
            "gemini_api": {"status": "ok", "label": "接口直通"},
            "chatgpt_web": {"status": "ok", "label": "可用 (JP)"},
            "openai_api": {"status": "ok", "label": "接口直通"},
        }
        svcs_gem = {
            "gemini_web": {"status": "ok", "label": "可用"},
            "gemini_api": {"status": "ok", "label": "接口直通"},
            "chatgpt_web": {"status": "blocked", "label": "地区受限"},
            "openai_api": {"status": "blocked", "label": "地区受限"},
        }
        svcs_gpt = {
            "gemini_web": {"status": "blocked", "label": "地区受限"},
            "gemini_api": {"status": "blocked", "label": "地区受限"},
            "chatgpt_web": {"status": "ok", "label": "可用 (US)"},
            "openai_api": {"status": "ok", "label": "接口直通"},
        }
        svcs_none = {
            "gemini_web": {"status": "blocked", "label": "地区受限"},
            "gemini_api": {"status": "blocked", "label": "地区受限"},
            "chatgpt_web": {"status": "blocked", "label": "地区受限"},
            "openai_api": {"status": "blocked", "label": "地区受限"},
        }
        stab_ok = {"level": "ok", "label": "长连稳定 (均180ms)", "success": 3, "total": 3}
        stab_warn = {"level": "warn", "label": "易断/超时 (2/3)", "success": 2, "total": 3}
        res_ip = {"ip": "203.0.113.10", "country": "JP", "org": "AS2518 BIGLOBE Inc."}
        res_assess = {"residential_ok": True, "block_kind": ""}

        s1 = ai_probe.summarize_ai_probe(svcs_both, stab_ok, res_ip, res_assess)
        self.assertEqual(s1["suggested_tag"], {"text": "AI推荐·双通稳", "level": "ok"})
        self.assertEqual(s1["purity"]["kind"], "residential")

        s2 = ai_probe.summarize_ai_probe(svcs_gem, stab_ok, res_ip, res_assess)
        self.assertEqual(s2["suggested_tag"], {"text": "Gemini稳·GPT受限", "level": "ok"})

        s3 = ai_probe.summarize_ai_probe(svcs_gpt, stab_warn, res_ip, res_assess)
        self.assertEqual(s3["suggested_tag"], {"text": "仅GPT·易波动", "level": "warn"})

        dc_ip = {"ip": "198.51.100.5", "country": "US", "org": "Amazon AWS", "hosting": True}
        s4 = ai_probe.summarize_ai_probe(svcs_both, stab_ok, dc_ip, {"block_kind": "blacklist"})
        self.assertEqual(s4["purity"]["kind"], "datacenter")
        self.assertEqual(s4["suggested_tag"], {"text": "机房IP·慎用", "level": "bad"})

        s5 = ai_probe.summarize_ai_probe(svcs_none, stab_ok, res_ip, res_assess)
        self.assertEqual(s5["suggested_tag"], {"text": "仅网页·AI不可用", "level": "bad"})


class TestAiProbeIntegration(unittest.TestCase):
    def test_set_node_tag_auto_protects_manual(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "config.local.json"
            cfg_file.write_text(
                json.dumps({
                    "channels": [{"id": "jp", "label": "日本家宽", "managed": True, "port": 7893, "ctrl_port": 9093}],
                    "accounts": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            # 手动标签不附加 source 字段，保持完全向后兼容
            r_manual = channel_service.set_channel_node_tag(
                "jp", "node_manual", text="人工锁定好线", level="ok", config_file=cfg_file
            )
            self.assertEqual(r_manual["tag"], {"text": "人工锁定好线", "level": "ok"})

            # 自动标签跳过手工标签
            r_skip = channel_service.set_channel_node_tag(
                "jp", "node_manual", text="自动标签", level="warn", source="auto", skip_if_manual=True, config_file=cfg_file
            )
            self.assertTrue(r_skip["skipped"])
            self.assertEqual(r_skip["tag"], {"text": "人工锁定好线", "level": "ok"})

            # 空节点正常写入 auto 标签，且后续 auto 标签可覆盖旧 auto 标签
            r_auto1 = channel_service.set_channel_node_tag(
                "jp", "node_a", text="AI推荐·双通稳", level="ok", source="auto", skip_if_manual=True, config_file=cfg_file
            )
            self.assertFalse(r_auto1["skipped"])
            self.assertEqual(r_auto1["tag"], {"text": "AI推荐·双通稳", "level": "ok", "source": "auto"})

            r_auto2 = channel_service.set_channel_node_tag(
                "jp", "node_a", text="仅网页·AI不可用", level="bad", source="auto", skip_if_manual=True, config_file=cfg_file
            )
            self.assertFalse(r_auto2["skipped"])
            self.assertEqual(r_auto2["tag"], {"text": "仅网页·AI不可用", "level": "bad", "source": "auto"})

    def test_guard_engine_probe_persistence_and_batch_stop(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "state.json"
            channels = {
                "jp": {
                    "id": "jp",
                    "label": "日本家宽",
                    "region": "日本",
                    "port": 7893,
                    "ctrl_port": 9093,
                    "group": "JP",
                    "managed": True,
                    "trusted_country": "JP",
                    "trusted_isp_keywords": ["biglobe"],
                    "blocked_isp_keywords": ["amazon"],
                    "default_lock_mode": "jp_residential",
                }
            }
            fake_ai_payload = {
                "services": {
                    "gemini_web": {"name": "Google Gemini 网页", "status": "ok", "label": "可用", "latency_ms": 150, "detail": "ok"},
                    "gemini_api": {"name": "Google AI Studio / API", "status": "ok", "label": "接口直通", "latency_ms": 120, "detail": "ok"},
                    "chatgpt_web": {"name": "ChatGPT 网页", "status": "ok", "label": "可用 (JP)", "latency_ms": 180, "detail": "ok"},
                    "openai_api": {"name": "OpenAI API", "status": "ok", "label": "接口直通", "latency_ms": 140, "detail": "ok"},
                },
                "stability": {"success": 3, "total": 3, "avg_ms": 160, "min_ms": 140, "max_ms": 180, "jitter_ms": 40, "level": "ok", "label": "长连稳定 (均160ms)"},
            }

            def fake_probe_iso(_cid, node_name, include_ai=False):
                out = {
                    "ok": True,
                    "node": node_name,
                    "delay_ms": 160,
                    "ip_info": {"ip": "203.0.113.10", "city": "Tokyo", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                    "isolated": True,
                }
                if include_ai:
                    out["ai_probe"] = dict(fake_ai_payload)
                return out

            eng = GuardEngine(
                state_file=state_file,
                channels=channels,
                accounts=[],
                port_check_fn=lambda _p: False,
                probe_node_fn=fake_probe_iso,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            res = eng.probe_node("jp", "n1", include_ai=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["ai_probe"]["suggested_tag"]["text"], "AI推荐·双通稳")

            # 重启新引擎实例后应从 state.json 恢复体检记录
            eng2 = GuardEngine(
                state_file=state_file,
                channels=channels,
                accounts=[],
                port_check_fn=lambda _p: False,
                probe_node_fn=fake_probe_iso,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            snap2 = eng2.get_snapshot()
            self.assertIn("n1", snap2["channels"]["jp"]["node_probes"])
            self.assertEqual(
                snap2["channels"]["jp"]["node_probes"]["n1"]["ai_probe"]["suggested_tag"]["text"],
                "AI推荐·双通稳",
            )

            # 测试批量串行扫描 + 自动打标 + 中途停止
            eng2._snapshots["jp"]["nodes"] = ["n1", "n2", "n3"]
            tag_calls = []

            def fake_tag_writer(cid, n, text, level, source="auto", skip_if_manual=True):
                tag_calls.append((cid, n, text, level, source, skip_if_manual))
                return {"ok": True, "skipped": n == "n2"}

            r_start = eng2.start_channel_batch_probe(
                "jp",
                include_ai=True,
                auto_tag=True,
                overwrite_manual_tags=False,
                interval_sec=0.05,
                tag_writer_fn=fake_tag_writer,
            )
            self.assertTrue(r_start["ok"])
            deadline = time.monotonic() + 3.0
            while eng2.get_batch_probe_status("jp")["running"] and time.monotonic() < deadline:
                time.sleep(0.05)
            bp = eng2.get_batch_probe_status("jp")
            self.assertFalse(bp["running"])
            self.assertEqual(bp["done"], 3)
            self.assertEqual(bp["tagged_count"], 2)
            self.assertEqual(bp["skipped_manual_count"], 1)
            self.assertEqual(len(tag_calls), 3)

            # 中途停止测试
            eng2._snapshots["jp"]["nodes"] = [f"s{i}" for i in range(10)]
            eng2.start_channel_batch_probe(
                "jp",
                include_ai=True,
                auto_tag=False,
                interval_sec=0.3,
            )
            eng2.stop_channel_batch_probe("jp")
            deadline = time.monotonic() + 2.0
            while eng2.get_batch_probe_status("jp")["running"] and time.monotonic() < deadline:
                time.sleep(0.05)
            bp_stop = eng2.get_batch_probe_status("jp")
            self.assertTrue(bp_stop["stopped"])
            self.assertLess(bp_stop["done"], 10)

    def test_probe_subscription_proxy(self):
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "runtime"
            sub_dir = rt_dir / "subscriptions"
            sub_dir.mkdir(parents=True)
            (sub_dir / "demo.yaml").write_text(
                yaml.safe_dump({"proxies": [{"name": "JP-Cand-01", "type": "ss", "server": "1.2.3.4", "port": 443}]}),
                encoding="utf-8",
            )

            def fake_runner(proxy_def, delay_url=None, include_ai=True):
                self.assertEqual(proxy_def["name"], "JP-Cand-01")
                return {
                    "ok": True,
                    "node": "JP-Cand-01",
                    "delay_ms": 190,
                    "ip_info": {"ip": "203.0.113.20", "city": "Osaka", "country": "JP", "org": "AS4713 NTT"},
                    "ai_probe": ai_probe.summarize_ai_probe(
                        {"gemini_web": {"status": "ok"}, "gemini_api": {"status": "ok"}, "chatgpt_web": {"status": "ok"}, "openai_api": {"status": "ok"}},
                        {"level": "ok", "label": "长连稳定 (均190ms)"},
                        {"ip": "203.0.113.20", "org": "AS4713 NTT"},
                    ),
                }

            res = subscription_service.probe_subscription_proxy(
                "remote:demo",
                "JP-Cand-01",
                include_ai=True,
                runtime_dir=rt_dir,
                probe_fn=fake_runner,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["ip"], "203.0.113.20")
            self.assertEqual(res["ai_probe"]["suggested_tag"]["text"], "AI推荐·双通稳")

    def test_list_clash_subscriptions_filters_internal_aux_files(self):
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "clash"
            pdir = cdir / "profiles"
            pdir.mkdir(parents=True)
            for fname, content in (
                ("Merge.yaml", "{}"),
                ("Script.js", "function main(c){return c;}"),
                ("r1.yaml", "rules: []"),
                ("p1.yaml", "proxies: []"),
                ("g1.yaml", "proxy-groups: []"),
                ("sub_a.yaml", yaml.safe_dump({"proxies": [{"name": "US-1", "type": "ss"}]})),
                ("sub_b.yaml", yaml.safe_dump({"proxies": [{"name": "JP-1", "type": "ss"}]})),
            ):
                (pdir / fname).write_text(content, encoding="utf-8")
            (cdir / "profiles.yaml").write_text(
                yaml.safe_dump({
                    "current": "u_sufi",
                    "items": [
                        {"uid": "m0", "type": "merge", "file": "Merge.yaml"},
                        {"uid": "s0", "type": "script", "file": "Script.js"},
                        {"uid": "r0", "type": "rules", "file": "r1.yaml"},
                        {"uid": "p0", "type": "proxies", "file": "p1.yaml"},
                        {"uid": "g0", "type": "groups", "file": "g1.yaml"},
                        {"uid": "u_dog", "type": "remote", "name": "示例订阅A", "file": "sub_a.yaml"},
                        {"uid": "u_sufi", "type": "remote", "name": "示例订阅B", "file": "sub_b.yaml"},
                    ],
                }, allow_unicode=True),
                encoding="utf-8",
            )
            res = subscription_service.list_clash_subscriptions(clash_dir=cdir)
            self.assertTrue(res["ok"])
            self.assertEqual([s["name"] for s in res["subscriptions"]], ["示例订阅A", "示例订阅B"])

    def test_subscription_proxies_delay_delegates(self):
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "runtime"
            sub_dir = rt_dir / "subscriptions"
            sub_dir.mkdir(parents=True)
            (sub_dir / "demo.yaml").write_text(
                yaml.safe_dump({"proxies": [
                    {"name": "N1", "type": "ss", "server": "1.1.1.1", "port": 443},
                    {"name": "N2", "type": "ss", "server": "2.2.2.2", "port": 443},
                    {"name": "N3", "type": "ss", "server": "3.3.3.3", "port": 443},
                ]}),
                encoding="utf-8",
            )
            seen = []

            def fake_delay(picked, delay_url=None):
                seen.extend(p["name"] for p in picked)
                return {"ok": True, "delays": {"N2": 145, "N1": -1}}

            res = subscription_service.test_subscription_proxies_delay(
                "remote:demo",
                node_names=["N2", "N1", "MISSING"],
                runtime_dir=rt_dir,
                delay_fn=fake_delay,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(seen, ["N2", "N1"])
            self.assertEqual(res["tested"], 2)
            self.assertEqual(res["delays"], {"N2": 145, "N1": -1})

    def test_remove_channel_node_guards_and_removes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.local.json"
            rt_dir = root / "runtime"
            ch_dir = rt_dir / "jp"
            ch_dir.mkdir(parents=True)
            yaml_path = ch_dir / "config.yaml"
            yaml_path.write_text(
                yaml.safe_dump({
                    "mixed-port": 7893,
                    "external-controller": "127.0.0.1:9093",
                    "proxies": [
                        {"name": "Keep-Cur", "type": "ss", "server": "1.1.1.1", "port": 443},
                        {"name": "Drop-Bad", "type": "ss", "server": "2.2.2.2", "port": 443},
                    ],
                    "proxy-groups": [{"name": "JP", "type": "select", "proxies": ["Keep-Cur", "Drop-Bad"]}],
                    "rules": ["MATCH,JP"],
                }, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            cfg_file.write_text(
                json.dumps({
                    "channels": [{
                        "id": "jp",
                        "label": "日本家宽",
                        "region": "日本",
                        "managed": True,
                        "port": 7893,
                        "ctrl_port": 9093,
                        "group": "JP",
                        "config_path": "runtime/jp/config.yaml",
                        "node_tags": {"Drop-Bad": {"text": "废线", "level": "bad"}},
                    }],
                    "accounts": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            class FakeEngine:
                def get_snapshot(self):
                    return {"channels": {"jp": {"current_node": "Keep-Cur", "killed": False}}}

                def reload_from_config(self):
                    pass

            # 禁止删除正在使用的节点
            r_cur = channel_service.remove_channel_node(
                "jp", "Keep-Cur", engine=FakeEngine(), reload_running=False, config_file=cfg_file, runtime_dir=rt_dir
            )
            self.assertFalse(r_cur["ok"])
            self.assertIn("正在使用", r_cur["error"])

            # 正常删除非在用节点并同步清理标注
            r_ok = channel_service.remove_channel_node(
                "jp", "Drop-Bad", engine=FakeEngine(), reload_running=False, config_file=cfg_file, runtime_dir=rt_dir
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["remaining"], 1)
            new_cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            self.assertEqual([p["name"] for p in new_cfg["proxies"]], ["Keep-Cur"])
            self.assertEqual(new_cfg["proxy-groups"][0]["proxies"], ["Keep-Cur"])
            raw_after = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertNotIn("node_tags", raw_after["channels"][0])

            # 禁止删除最后一条节点
            r_last = channel_service.remove_channel_node(
                "jp", "Keep-Cur", engine=None, reload_running=False, config_file=cfg_file, runtime_dir=rt_dir
            )
            self.assertFalse(r_last["ok"])
            self.assertIn("至少需要保留 1 条", r_last["error"])

    def test_remove_channel_node_multi_groups_and_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.local.json"
            rt_dir = root / "runtime"
            ch_dir = rt_dir / "jp"
            ch_dir.mkdir(parents=True)
            yaml_path = ch_dir / "config.yaml"
            orig_yaml = yaml.safe_dump({
                "mixed-port": 7893,
                "external-controller": "127.0.0.1:9093",
                "proxies": [
                    {"name": "Keep-A", "type": "ss", "server": "1.1.1.1", "port": 443},
                    {"name": "Keep-B", "type": "ss", "server": "2.2.2.2", "port": 443},
                    {"name": "Drop-X", "type": "ss", "server": "3.3.3.3", "port": 443},
                ],
                "proxy-groups": [
                    {"name": "JP-Main", "type": "select", "proxies": ["Keep-A", "Drop-X", "Keep-B"]},
                    {"name": "JP-Auto", "type": "url-test", "proxies": ["Drop-X", "Keep-B"]},
                    {"name": "JP-OnlyDrop", "type": "select", "proxies": ["Drop-X"]},
                ],
                "rules": ["MATCH,JP-Main"],
            }, allow_unicode=True, sort_keys=False)
            yaml_path.write_text(orig_yaml, encoding="utf-8")
            orig_cfg_json = json.dumps({
                "channels": [{
                    "id": "jp",
                    "label": "日本家宽",
                    "region": "日本",
                    "managed": True,
                    "port": 7893,
                    "ctrl_port": 9093,
                    "group": "JP-Main",
                    "config_path": "runtime/jp/config.yaml",
                    "node_tags": {"Drop-X": {"text": "废线", "level": "bad"}},
                }],
                "accounts": [],
            }, ensure_ascii=False)
            cfg_file.write_text(orig_cfg_json, encoding="utf-8")

            # 热重载返回 False -> 自动回滚 YAML 且保留 node_tags
            r_fail_false = channel_service.remove_channel_node(
                "jp",
                "Drop-X",
                engine=None,
                reload_running=True,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                reload_fn=lambda _p, _c: False,
                port_check_fn=lambda _p: True,
            )
            self.assertFalse(r_fail_false["ok"])
            self.assertIn("回滚", r_fail_false["error"])
            self.assertEqual(yaml_path.read_text(encoding="utf-8"), orig_yaml)
            self.assertIn("Drop-X", json.loads(cfg_file.read_text(encoding="utf-8"))["channels"][0]["node_tags"])

            # 热重载抛异常 -> 同样自动回滚 YAML 且保留 node_tags
            def _boom(_p, _c):
                raise RuntimeError("reload error")

            r_fail_exc = channel_service.remove_channel_node(
                "jp",
                "Drop-X",
                engine=None,
                reload_running=True,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                reload_fn=_boom,
                port_check_fn=lambda _p: True,
            )
            self.assertFalse(r_fail_exc["ok"])
            self.assertIn("回滚", r_fail_exc["error"])
            self.assertEqual(yaml_path.read_text(encoding="utf-8"), orig_yaml)
            self.assertIn("Drop-X", json.loads(cfg_file.read_text(encoding="utf-8"))["channels"][0]["node_tags"])

            # 热重载成功 -> 所有策略组均已清理且无空组
            r_ok = channel_service.remove_channel_node(
                "jp",
                "Drop-X",
                engine=None,
                reload_running=True,
                config_file=cfg_file,
                runtime_dir=rt_dir,
                reload_fn=lambda _p, _c: True,
                port_check_fn=lambda _p: True,
            )
            self.assertTrue(r_ok["ok"])
            new_cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            self.assertEqual([p["name"] for p in new_cfg["proxies"]], ["Keep-A", "Keep-B"])
            self.assertEqual(new_cfg["proxy-groups"][0]["proxies"], ["Keep-A", "Keep-B"])
            self.assertEqual(new_cfg["proxy-groups"][1]["proxies"], ["Keep-B"])
            self.assertEqual(new_cfg["proxy-groups"][2]["proxies"], ["Keep-A", "Keep-B"])
            self.assertNotIn("node_tags", json.loads(cfg_file.read_text(encoding="utf-8"))["channels"][0])

    def test_remove_channel_node_prunes_probe_and_syncs_killed_or_offline_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / "config.local.json"
            rt_dir = root / "runtime"
            ch_dir = rt_dir / "jp"
            ch_dir.mkdir(parents=True)
            yaml_path = ch_dir / "config.yaml"
            yaml_path.write_text(
                yaml.safe_dump({
                    "mixed-port": 7893,
                    "external-controller": "127.0.0.1:9093",
                    "proxies": [
                        {"name": "Keep-N", "type": "ss", "server": "1.1.1.1", "port": 443},
                        {"name": "Dead-N", "type": "ss", "server": "2.2.2.2", "port": 443},
                        {"name": "Off-N", "type": "ss", "server": "3.3.3.3", "port": 443},
                    ],
                    "proxy-groups": [{"name": "JP", "type": "select", "proxies": ["Keep-N", "Dead-N", "Off-N"]}],
                    "rules": ["MATCH,JP"],
                }, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            cfg_file.write_text(
                json.dumps({
                    "channels": [{
                        "id": "jp",
                        "label": "日本家宽",
                        "region": "日本",
                        "managed": True,
                        "port": 7893,
                        "ctrl_port": 9093,
                        "group": "JP",
                        "config_path": "runtime/jp/config.yaml",
                    }],
                    "accounts": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            state_file = root / "state.json"
            channels = {
                "jp": {
                    "id": "jp",
                    "label": "日本家宽",
                    "region": "日本",
                    "port": 7893,
                    "ctrl_port": 9093,
                    "group": "JP",
                    "managed": True,
                    "config_path": yaml_path,
                    "default_lock_mode": "strict_ip",
                }
            }
            eng = GuardEngine(
                state_file=state_file,
                channels=channels,
                accounts=[],
                port_check_fn=lambda _p: False,
                probe_node_fn=lambda _cid, n: {
                    "ok": True,
                    "node": n,
                    "delay_ms": 120,
                    "ip_info": {"ip": "203.0.113.55", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                    "isolated": True,
                },
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            eng.probe_node("jp", "Dead-N")
            eng.probe_node("jp", "Off-N")
            eng.probe_node("jp", "Keep-N")

            # 1) 熔断态：删除原 current_node（Dead-N）
            with eng._lock:
                eng._persistent["channels"]["jp"]["killed"] = True
                eng._persistent["channels"]["jp"]["last_node"] = "Dead-N"
                eng._snapshots["jp"]["killed"] = True
                eng._snapshots["jp"]["current_node"] = "Dead-N"
                eng._snapshots["jp"]["nodes"] = ["Keep-N", "Dead-N", "Off-N"]
                eng._save_state()

            r_killed = channel_service.remove_channel_node(
                "jp", "Dead-N", engine=eng, reload_running=False, config_file=cfg_file, runtime_dir=rt_dir
            )
            self.assertTrue(r_killed["ok"])
            snap1 = eng.get_snapshot()["channels"]["jp"]
            self.assertEqual(snap1["nodes"], ["Keep-N", "Off-N"])
            self.assertNotIn("Dead-N", snap1["node_probes"])
            self.assertIn("Keep-N", snap1["node_probes"])
            self.assertEqual(snap1["current_node"], "")
            persisted1 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertNotIn("Dead-N", persisted1["node_probes"]["jp"])
            self.assertEqual(persisted1["channels"]["jp"]["last_node"], "")

            # 2) 离线态（listening=False, killed=False）：删除 Off-N 立刻同步
            with eng._lock:
                eng._persistent["channels"]["jp"]["killed"] = False
                eng._snapshots["jp"]["killed"] = False
                eng._snapshots["jp"]["listening"] = False
                eng._save_state()

            r_off = channel_service.remove_channel_node(
                "jp", "Off-N", engine=eng, reload_running=False, config_file=cfg_file, runtime_dir=rt_dir
            )
            self.assertTrue(r_off["ok"])
            snap2 = eng.get_snapshot()["channels"]["jp"]
            self.assertEqual(snap2["nodes"], ["Keep-N"])
            self.assertNotIn("Off-N", snap2["node_probes"])
            persisted2 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertNotIn("Off-N", persisted2["node_probes"]["jp"])

    def test_purity_separates_policy_allowed_from_verified_residential(self):
        with tempfile.TemporaryDirectory() as td:
            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels={
                    "us": {
                        "id": "us",
                        "label": "美国严锁",
                        "region": "美国",
                        "port": 7894,
                        "ctrl_port": 9094,
                        "group": "US",
                        "managed": True,
                        "default_lock_mode": "strict_ip",
                    }
                },
                accounts=[],
                port_check_fn=lambda _p: False,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            unknown_isp = {"ip": "198.51.100.12", "country": "US", "org": "AS64512 Example Telecom"}
            assess = eng.assess_node_probe("us", unknown_isp, {"locked_ip": "198.51.100.12", "lock_mode": "strict_ip"})
            self.assertEqual(assess["level"], "ok")
            self.assertTrue(assess["policy_allowed"])
            self.assertFalse(assess["residential_verified"])
            self.assertFalse(assess["residential_ok"])

            purity_unknown = ai_probe.classify_ip_purity(unknown_isp, assessment=assess)
            self.assertEqual(purity_unknown["kind"], "isp")
            self.assertEqual(purity_unknown["label"], "普通宽带/待核实")

            # 无白名单通道/候选池遇到常见住宅宽带运营商（无机房/代理标记）
            comcast_isp = {"ip": "198.51.100.18", "country": "US", "org": "AS7922 Comcast Cable Communications"}
            purity_res = ai_probe.classify_ip_purity(comcast_isp, assessment=assess)
            self.assertEqual(purity_res["level"], "ok")
            self.assertEqual(purity_res["kind"], "residential")
            self.assertEqual(purity_res["label"], "常见住宅宽带")

            # 机房/云商仍优先判定为高风险机房
            dc_ip = {"ip": "198.51.100.99", "country": "US", "org": "Amazon AWS", "hosting": True}
            purity_dc = ai_probe.classify_ip_purity(dc_ip, assessment=assess)
            self.assertEqual(purity_dc["kind"], "datacenter")
            self.assertEqual(purity_dc["level"], "bad")

    def test_probe_node_prevents_switch_race_and_ai_uses_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            group_calls = [0]
            iso_calls = []

            def fake_get_group(_ctrl, _grp):
                group_calls[0] += 1
                # 首次在 check_channel 返回 cur_node，探测中途校验时模拟已切换到 new_node
                return {"current": "cur_node" if group_calls[0] == 1 else "new_node", "all": ["cur_node", "new_node"]}

            def fake_probe_iso(_cid, n, include_ai=False):
                iso_calls.append((n, include_ai))
                return {
                    "ok": True,
                    "node": n,
                    "delay_ms": 175,
                    "ip_info": {"ip": "203.0.113.88", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                    "isolated": True,
                    "ai_probe": {
                        "services": {
                            "gemini_web": {"status": "ok"},
                            "gemini_api": {"status": "ok"},
                            "chatgpt_web": {"status": "ok"},
                            "openai_api": {"status": "ok"},
                        },
                        "stability": {"level": "ok", "label": "长连稳定 (均175ms)"},
                    } if include_ai else None,
                }

            eng = GuardEngine(
                state_file=Path(td) / "state.json",
                channels={
                    "jp": {
                        "id": "jp",
                        "label": "日本家宽",
                        "region": "日本",
                        "port": 7893,
                        "ctrl_port": 9093,
                        "group": "JP",
                        "managed": True,
                        "trusted_country": "JP",
                        "trusted_isp_keywords": ["biglobe"],
                        "default_lock_mode": "jp_residential",
                    }
                },
                accounts=[],
                port_check_fn=lambda _p: True,
                get_group_fn=fake_get_group,
                get_exit_ip_fn=lambda _p: {"ip": "203.0.113.10", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                test_delay_fn=lambda _c, _n: 90,
                probe_node_fn=fake_probe_iso,
                ai_probe_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("全面体检不应走主通道")),
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            eng.check_channel("jp")

            # 1) include_ai=True 即使目标是在用节点，也强制走独立隔离探针
            r_ai = eng.probe_node("jp", "cur_node", include_ai=True)
            self.assertTrue(r_ai["ok"])
            self.assertTrue(r_ai["isolated"])
            self.assertEqual(r_ai["ip"], "203.0.113.88")
            self.assertEqual(iso_calls[-1], ("cur_node", True))

            # 2) include_ai=False 探测期间节点被切走，自动回退隔离探针防止串号
            r_race = eng.probe_node("jp", "cur_node", include_ai=False)
            self.assertTrue(r_race["ok"])
            self.assertTrue(r_race["isolated"])
            self.assertEqual(r_race["ip"], "203.0.113.88")
            self.assertEqual(iso_calls[-1], ("cur_node", False))

    def test_gemini_api_auth_markers_strict(self):
        # 泛词拦截页不应误判为 ok
        for body in (
            '{"error":{"message":"invalid request payload"}}',
            '{"error":{"message":"missing header X-Custom"}}',
            '{"error":{"status":"PERMISSION_DENIED","message":"blocked by policy"}}',
        ):
            res = ai_probe._probe_gemini_api(
                19100,
                5.0,
                lambda _p, url, timeout=5.0, _b=body: _mk_resp(403, url, _b),
            )
            self.assertEqual(res["status"], "blocked", f"unexpected ok for body={body}")

        # 真实 Google 鉴权响应应判定为 ok
        for code, body in (
            (400, '{"error":{"message":"API key not valid. Please pass a valid API key."}}'),
            (403, '{"error":{"message":"Method doesn\'t allow unregistered callers"}}'),
            (401, '{"error":{"status":"UNAUTHENTICATED","message":"Request is missing required authentication credential"}}'),
        ):
            res = ai_probe._probe_gemini_api(
                19100,
                5.0,
                lambda _p, url, timeout=5.0, _c=code, _b=body: _mk_resp(_c, url, _b),
            )
            self.assertEqual(res["status"], "ok", f"expected ok for code={code}, body={body}")

    def test_batch_probe_reduces_disk_writes_with_batch_tag_writer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_file = root / "state.json"
            cfg_file = root / "config.local.json"
            cfg_file.write_text(
                json.dumps({
                    "channels": [{
                        "id": "jp",
                        "label": "日本家宽",
                        "managed": True,
                        "port": 7893,
                        "ctrl_port": 9093,
                        "node_tags": {"n2": {"text": "手工保留", "level": "ok"}},
                    }],
                    "accounts": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            eng = GuardEngine(
                state_file=state_file,
                channels={
                    "jp": {
                        "id": "jp",
                        "label": "日本家宽",
                        "region": "日本",
                        "port": 7893,
                        "ctrl_port": 9093,
                        "group": "JP",
                        "managed": True,
                    }
                },
                accounts=[],
                port_check_fn=lambda _p: False,
                probe_node_fn=lambda _cid, n, include_ai=False: {
                    "ok": True,
                    "node": n,
                    "delay_ms": 150,
                    "ip_info": {"ip": "203.0.113.10", "country": "JP", "org": "AS2518 BIGLOBE Inc."},
                    "isolated": True,
                    "ai_probe": {
                        "services": {
                            "gemini_web": {"status": "ok"},
                            "gemini_api": {"status": "ok"},
                            "chatgpt_web": {"status": "ok"},
                            "openai_api": {"status": "ok"},
                        },
                        "stability": {"level": "ok", "label": "长连稳定 (均150ms)"},
                    },
                },
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            state_writes = [0]
            orig_save_state = eng._save_state

            def _counting_save():
                state_writes[0] += 1
                return orig_save_state()

            eng._save_state = _counting_save
            eng._snapshots["jp"]["nodes"] = [f"n{i}" for i in range(1, 8)]

            cfg_writes = [0]
            orig_save_raw = channel_service.save_raw_config

            def _counting_save_raw(raw, cf=None):
                cfg_writes[0] += 1
                return orig_save_raw(raw, cf)

            from unittest import mock as _mock
            with _mock.patch.object(channel_service, "save_raw_config", side_effect=_counting_save_raw):
                r = eng.start_channel_batch_probe(
                    "jp",
                    include_ai=True,
                    auto_tag=True,
                    overwrite_manual_tags=False,
                    interval_sec=0.0,
                    batch_tag_writer_fn=lambda cid, items, source="auto", skip_if_manual=True: channel_service.set_channel_node_tags_batch(
                        cid,
                        items,
                        source=source,
                        skip_if_manual=skip_if_manual,
                        config_file=cfg_file,
                    ),
                )
                self.assertTrue(r["ok"])
                deadline = time.monotonic() + 3.0
                while eng.get_batch_probe_status("jp")["running"] and time.monotonic() < deadline:
                    time.sleep(0.05)

            bp = eng.get_batch_probe_status("jp")
            self.assertFalse(bp["running"])
            self.assertEqual(bp["done"], 7)
            self.assertEqual(bp["tagged_count"], 6)
            self.assertEqual(bp["skipped_manual_count"], 1)
            self.assertLessEqual(state_writes[0], 3)
            self.assertLessEqual(cfg_writes[0], 3)

            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(len(persisted["node_probes"]["jp"]), 7)
            tags = json.loads(cfg_file.read_text(encoding="utf-8"))["channels"][0]["node_tags"]
            self.assertEqual(tags["n2"], {"text": "手工保留", "level": "ok"})
            self.assertEqual(tags["n1"]["source"], "auto")
            self.assertEqual(tags["n7"]["source"], "auto")


if __name__ == "__main__":
    unittest.main()
