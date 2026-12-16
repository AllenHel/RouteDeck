#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  PY="$ROOT_DIR/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "未找到 python3，请先安装 Python 3.11+（例如：brew install python）。"
  exit 1
fi

is_port_open() {
  local port="$1"
  "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex(('127.0.0.1', int('$port')))==0 else 1)"
}

META_OUTPUT="$(cd "$ROOT_DIR" && "$PY" - <<'PY'
from src.config import CHANNELS, MIHOMO_EXE, PANEL_PORT
print(f"PANEL_PORT={PANEL_PORT}")
print(f"MIHOMO_BIN={MIHOMO_EXE if MIHOMO_EXE.exists() else ''}")
for cid, ch in CHANNELS.items():
    if ch.get("managed"):
        print(f"CH={cid}|{int(ch['port'])}|{ch['runtime_dir']}|{ch['config_path']}")
PY
)"

PANEL_PORT=7788
MIHOMO_BIN=""
MANAGED_CHANNELS=()
while IFS= read -r line; do
  case "$line" in
    PANEL_PORT=*) PANEL_PORT="${line#PANEL_PORT=}" ;;
    MIHOMO_BIN=*) MIHOMO_BIN="${line#MIHOMO_BIN=}" ;;
    CH=*) MANAGED_CHANNELS+=("${line#CH=}") ;;
  esac
done <<< "$META_OUTPUT"

# 1. 按配置幂等拉起受控 Mihomo 代理通道
if [[ -n "$MIHOMO_BIN" && -x "$MIHOMO_BIN" ]]; then
  for item in "${MANAGED_CHANNELS[@]+"${MANAGED_CHANNELS[@]}"}"; do
    IFS='|' read -r _cid ch_port rt_dir yaml_path <<< "$item"
    if [[ -f "$yaml_path" ]] && ! is_port_open "$ch_port"; then
      mkdir -p "$rt_dir"
      nohup "$MIHOMO_BIN" -d "$rt_dir" -f "$yaml_path" >/dev/null 2>&1 &
      for _ in $(seq 1 15); do
        if is_port_open "$ch_port"; then
          break
        fi
        sleep 0.2
      done
    fi
  done
else
  echo "提示：未自动探测到 Mihomo 内核（可安装 Clash Verge / Mihomo Party 或执行 brew install mihomo）。"
fi

# 2. 幂等拉起总控面板服务
if ! is_port_open "$PANEL_PORT"; then
  (cd "$ROOT_DIR" && nohup "$PY" -m src.server >/dev/null 2>&1 &)
  for _ in $(seq 1 25); do
    if is_port_open "$PANEL_PORT"; then
      break
    fi
    sleep 0.2
  done
fi

# 3. 若已安装 rumps，则幂等拉起苹果原生顶部菜单栏图标
if "$PY" -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('rumps') else 1)"; then
  if ! pgrep -f 'src\.mac_menubar' >/dev/null 2>&1; then
    (cd "$ROOT_DIR" && nohup "$PY" -m src.mac_menubar >/dev/null 2>&1 &)
  fi
  echo "ary-ProxyMax 已启动：总控台 http://127.0.0.1:${PANEL_PORT} ，顶部菜单栏状态图标已就绪。"
else
  echo "ary-ProxyMax 后台与总控台已启动：http://127.0.0.1:${PANEL_PORT}"
  echo "提示：如需屏幕右上角原生菜单栏图标，可执行：\"$PY\" -m pip install rumps"
fi
