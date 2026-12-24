# -*- coding: utf-8 -*-
"""后端四层单向依赖架构、无环图、无延迟反向导入及公共守卫单元测试。"""

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"

MODULE_LAYERS: dict[str, int] = {
    # L0 纯底座（严禁依赖任何 src.* 模块）
    "src": 0,
    "src.core": 0,
    "src.core.logging_utils": 0,
    "src.core.single_instance": 0,
    "src.core.network": 0,
    "src.core.managed_apps": 0,
    "src.core.ai_probe": 0,
    "src.ui": 0,
    "src.ui.geometry": 0,
    # L1 配置、代理通信与内核进程控制
    "src.config": 1,
    "src.clash_client": 1,
    "src.core.process_control": 1,
    # L2 跨平台适配层与窗口门面
    "src.platform": 2,
    "src.platform.desktop_apps": 2,
    "src.platform.taskbar": 2,
    "src.platform.dock_launcher": 2,
    "src.platform.window_common": 2,
    "src.platform.window_win": 2,
    "src.platform.window_mac": 2,
    "src.taskbar_helper": 2,
    "src.window_manager": 2,
    "src.window_manager_mac": 2,
    # L3 核心业务服务层与配置管理门面
    "src.services": 3,
    "src.services.config_store": 3,
    "src.services.subscription_service": 3,
    "src.services.channel_service": 3,
    "src.services.account_service": 3,
    "src.guard_engine": 3,
    "src.updater": 3,
    "src.config_manager": 3,
    # L4 交互入口层
    "src.server": 4,
    "src.floating_dock": 4,
    "src.mac_menubar": 4,
}


def _path_to_module(py_path: Path) -> str:
    rel = py_path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative(cur_mod: str, is_pkg_init: bool, level: int, module: str | None) -> str:
    cur_pkg = cur_mod.split(".") if is_pkg_init else cur_mod.split(".")[:-1]
    up = level - 1
    base = cur_pkg if up == 0 else cur_pkg[:-up]
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def _collect_src_dependencies() -> tuple[dict[str, set[str]], list[tuple[str, int, str]]]:
    known = set(MODULE_LAYERS.keys())
    graph: dict[str, set[str]] = {m: set() for m in known}
    lazy_imports: list[tuple[str, int, str]] = []

    for py_file in sorted(SRC_DIR.rglob("*.py")):
        mod_name = _path_to_module(py_file)
        if mod_name not in known:
            raise AssertionError(f"发现未登记层级的模块：{mod_name}（{py_file}）")
        is_pkg_init = py_file.name == "__init__.py"
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

        def _record_edge(target: str, lineno: int, inside_func: bool) -> None:
            if not target.startswith("src"):
                return
            resolved = target if target in known else target
            # 将 "src.pkg.func" 归一化回对应模块名
            while resolved not in known and "." in resolved:
                resolved = resolved.rsplit(".", 1)[0]
            if resolved not in known or resolved == mod_name:
                return
            graph[mod_name].add(resolved)
            if inside_func:
                lazy_imports.append((mod_name, lineno, resolved))

        def _walk(node: ast.AST, inside_func: bool) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for child in node.body:
                    _walk(child, True)
                return
            if isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    base = _resolve_relative(mod_name, is_pkg_init, node.level, node.module)
                    if base in known:
                        _record_edge(base, node.lineno, inside_func)
                    for alias in node.names:
                        cand = f"{base}.{alias.name}" if base else alias.name
                        if cand in known:
                            _record_edge(cand, node.lineno, inside_func)
                        elif base.startswith("src"):
                            _record_edge(base, node.lineno, inside_func)
                elif node.module and node.module.startswith("src"):
                    _record_edge(node.module, node.lineno, inside_func)
                    for alias in node.names:
                        cand = f"{node.module}.{alias.name}"
                        if cand in known:
                            _record_edge(cand, node.lineno, inside_func)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("src"):
                        _record_edge(alias.name, node.lineno, inside_func)

            for child in ast.iter_child_nodes(node):
                _walk(child, inside_func)

        _walk(tree, False)

    return graph, lazy_imports


class TestArchitectureLayers(unittest.TestCase):
    def test_no_cycles_and_strict_layer_direction(self):
        graph, lazy_imports = _collect_src_dependencies()

        # 1. 严禁函数体内延迟导入 src.*（杜绝靠 lazy import 掩盖循环依赖）
        self.assertEqual(
            lazy_imports,
            [],
            f"检测到禁止的函数内延迟导入 src.*：{lazy_imports}",
        )

        # 2. 严格遵循 L0 -> L1 -> L2 -> L3 -> L4 单向层级规则，且 L0 零内部依赖
        violations: list[str] = []
        for src_mod, deps in sorted(graph.items()):
            src_layer = MODULE_LAYERS[src_mod]
            for dep_mod in sorted(deps):
                dst_layer = MODULE_LAYERS[dep_mod]
                if src_layer == 0:
                    violations.append(f"L0 底座 {src_mod} 不得依赖内部模块 {dep_mod}")
                elif dst_layer > src_layer:
                    violations.append(
                        f"越级反向依赖：{src_mod}(L{src_layer}) -> {dep_mod}(L{dst_layer})"
                    )
        self.assertEqual(violations, [], "\n".join(violations))

        # 3. 整个 src/ 内部依赖图必须是严格 DAG（0 个循环依赖）
        visiting: set[str] = set()
        visited: set[str] = set()
        cycles: list[list[str]] = []

        def _dfs(node: str, stack: list[str]) -> None:
            visiting.add(node)
            stack.append(node)
            for nxt in sorted(graph.get(node, set())):
                if nxt in visiting:
                    idx = stack.index(nxt)
                    cycles.append(stack[idx:] + [nxt])
                elif nxt not in visited:
                    _dfs(nxt, stack)
            stack.pop()
            visiting.remove(node)
            visited.add(node)

        for mod in sorted(graph):
            if mod not in visited:
                _dfs(mod, [])
        self.assertEqual(cycles, [], f"检测到循环依赖：{cycles}")

    def test_compat_facades_export_expected_symbols(self):
        from src import (
            config,
            config_manager,
            guard_engine,
            taskbar_helper,
            window_manager,
            window_manager_mac,
        )

        for sym in (
            "compute_dock_rect",
            "compute_drawer_badge_rect",
            "normalize_app_args",
            "build_app_proxy_env",
            "build_app_launch_args",
            "evaluate_managed_app_state",
            "load_managed_app_records",
            "save_managed_app_record",
            "clear_managed_app_record",
            "append_log",
        ):
            self.assertTrue(hasattr(config, sym), f"src.config 缺少兼容导出 {sym}")

        for sym in (
            "RESERVED_PORTS",
            "parse_proxy_uri",
            "allocate_free_port",
            "default_respawn_mihomo",
            "stop_channel_mihomo",
            "list_all_subscriptions",
            "create_remote_subscription",
            "create_channel",
            "update_channel",
            "delete_channel",
            "create_account",
            "update_account",
            "delete_account",
            "resolve_desktop_app_path",
            "scan_desktop_apps",
            "get_config_options",
        ):
            self.assertTrue(hasattr(config_manager, sym), f"src.config_manager 缺少兼容导出 {sym}")

        for sym in ("is_port_listening", "default_respawn_mihomo", "GuardEngine"):
            self.assertTrue(hasattr(guard_engine, sym), f"src.guard_engine 缺少兼容导出 {sym}")

        for sym in ("ICONS_DIR", "ensure_account_icons", "apply_window_identity"):
            self.assertTrue(hasattr(taskbar_helper, sym), f"src.taskbar_helper 缺少兼容导出 {sym}")

        for sym in ("get_accounts_status", "launch_or_focus", "get_foreground_account", "separate_account_windows", "sync_taskbar_groups", "run_health_check"):
            self.assertTrue(hasattr(window_manager, sym), f"src.window_manager 缺少兼容导出 {sym}")
            self.assertTrue(hasattr(window_manager_mac, sym), f"src.window_manager_mac 缺少兼容导出 {sym}")

    def test_window_common_shared_guards(self):
        from src.platform.window_common import (
            check_channel_launch_guard,
            check_chrome_unsafe_default_guard,
            sanitize_title,
        )

        acc_chrome = {"name": "演示窗", "region": "日本", "channel": "jp", "port": 17893}
        acc_app = {"name": "演示客户端", "region": "美国", "channel": "us", "port": 17894}

        # 标题邮箱打码
        self.assertEqual(sanitize_title("Inbox - alice.smith@example.com"), "Inbox - al***@example.com")

        # 端口离线拦截（Chrome / 桌面软件文案各自精确匹配）
        err_c_off = check_channel_launch_guard(acc_chrome, None, lambda _p: False, is_app=False)
        self.assertIsNotNone(err_c_off)
        self.assertIn("防裸连已阻止打开窗口", err_c_off["error"])

        err_a_off = check_channel_launch_guard(acc_app, None, lambda _p: False, is_app=True)
        self.assertIsNotNone(err_a_off)
        self.assertIn("防裸连已阻止启动 演示客户端", err_a_off["error"])

        # 熔断拦截
        err_killed = check_channel_launch_guard(
            acc_chrome, {"jp": {"killed": True}}, lambda _p: True, is_app=False
        )
        self.assertIsNotNone(err_killed)
        self.assertIn("已熔断断流", err_killed["error"])

        # 告警 / IP 漂移拦截
        err_drift = check_channel_launch_guard(
            acc_app, {"us": {"status": "ip_drift", "message": "出口变化"}}, lambda _p: True, is_app=True
        )
        self.assertIsNotNone(err_drift)
        self.assertIn("异常告警", err_drift["error"])
        self.assertIn("请先处理后再启动", err_drift["error"])

        # 正常放行
        self.assertIsNone(
            check_channel_launch_guard(acc_chrome, {"jp": {"status": "ok", "killed": False}}, lambda _p: True)
        )

        # 默认 Chrome 串线拦截
        err_unsafe = check_chrome_unsafe_default_guard(acc_chrome, {1234})
        self.assertIsNotNone(err_unsafe)
        self.assertIn("防止串线", err_unsafe["error"])
        self.assertIsNone(check_chrome_unsafe_default_guard({**acc_chrome, "user_data_dir": "/tmp/iso"}, {1234}))
        self.assertIsNone(check_chrome_unsafe_default_guard(acc_chrome, set()))


if __name__ == "__main__":
    unittest.main()
