#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  PY="$ROOT_DIR/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  PY=""
fi

pkill -f 'src\.mac_menubar' >/dev/null 2>&1 || true
pkill -f 'src\.server' >/dev/null 2>&1 || true

# 仅停止当前仓库 runtime/ 目录下的受控 Mihomo 实例，绝不触碰用户日常主 Clash 或 Chrome
if [[ -n "$PY" ]]; then
  "$PY" - "$ROOT_DIR/runtime" <<'PY'
import os
import signal
import subprocess
import sys

rt_prefix = os.path.realpath(sys.argv[1])
try:
    out = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
except Exception:
    sys.exit(0)

for line in out.splitlines():
    parts = line.strip().split(None, 1)
    if len(parts) < 2:
        continue
    try:
        pid = int(parts[0])
    except ValueError:
        continue
    cmd = parts[1]
    if ("mihomo" in cmd.lower()) and (rt_prefix in cmd or f"{os.path.basename(os.path.dirname(rt_prefix))}/runtime/" in cmd):
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
PY
fi

echo "已安全停止 ary-ProxyMax 托管后台、菜单栏及受控代理端口（未影响日常代理与已开浏览器窗口）。"
