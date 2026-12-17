#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

echo "=== ary-ProxyMax macOS 环境自检与安装 ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "[失败] 未检测到 python3，请先执行 brew install python 或从 python.org 安装 3.11+。"
  exit 1
fi

PY_BASE="$(command -v python3)"
if ! "$PY_BASE" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"; then
  echo "[失败] 当前 Python 版本过低（$("$PY_BASE" --version)），请升级至 Python 3.11 或以上。"
  exit 1
fi
echo "[通过] 基础 Python 就绪：$PY_BASE"

if [[ ! -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  echo "[进行中] 正在创建项目独立虚拟环境 .venv（自动避开 Homebrew PEP 668 系统包限制）..."
  "$PY_BASE" -m venv "$ROOT_DIR/.venv"
fi

PY_VENV="$ROOT_DIR/.venv/bin/python3"
echo "[进行中] 正在安装/校验依赖（requirements.txt）..."
"$PY_VENV" -m pip install --upgrade pip -q
if "$PY_VENV" -m pip install -r "$ROOT_DIR/requirements.txt"; then
  echo "[通过] 全部 Python 依赖（含顶部菜单栏 rumps）安装完成。"
else
  echo "[警告] 完整依赖安装失败，正在尝试安装核心依赖（不含顶部菜单栏库 rumps）..."
  "$PY_VENV" -m pip install "PyYAML>=6.0" "Pillow>=10.0"
  echo "[提示] 网页总控台和后台防飘守卫仍可正常使用；如需顶部菜单栏图标，可稍后排查 Xcode Command Line Tools。"
fi

if [[ -f "$ROOT_DIR/config.local.json" ]]; then
  if "$PY_VENV" -c "import json,sys; json.load(open(sys.argv[1], encoding='utf-8'))" "$ROOT_DIR/config.local.json" >/dev/null 2>&1; then
    echo "[通过] config.local.json 格式合法。"
  else
    echo "[警告] config.local.json 格式非法，请修复 JSON 语法后再启动。"
  fi
else
  echo "[提示] 尚未创建 config.local.json：可直接启动先体验，或复制 config.example.json 为 config.local.json。"
fi

"$PY_VENV" - <<'PY'
import json, subprocess, sys
out = subprocess.check_output([sys.executable, "scripts/detect_env.py"]).decode("utf-8")
info = json.loads(out)
print("[通过] 检测到 Google Chrome：" + info["chrome_exe"] if info.get("chrome_exe") else "[警告] 未检测到 Google Chrome，请先安装 Google Chrome。")
print("[通过] 检测到 Mihomo 内核：" + info["mihomo_exe"] if info.get("mihomo_exe") else "[提示] 未自动探测到 Mihomo 内核，可执行 brew install mihomo 或安装 Clash Verge / Mihomo Party。")
PY

echo ""
echo "下一步执行以下命令即可启动并打开网页总控台："
echo "  bash scripts/open_dashboard_mac.sh"
