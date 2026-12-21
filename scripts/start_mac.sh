#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_DIR="$ROOT_DIR/logs"
mkdir -p "$LOG_DIR"

if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  PY="$ROOT_DIR/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "未找到 python3，请先安装 Python 3.11+ 或运行 bash scripts/install_mac.sh。"
  exit 1
fi

if [[ -f "$ROOT_DIR/config.local.json" ]]; then
  if ! "$PY" -c "import json,sys; json.load(open(sys.argv[1], encoding='utf-8'))" "$ROOT_DIR/config.local.json" >/dev/null 2>&1; then
    echo "错误：config.local.json 格式非法，请先检查 JSON 括号、引号或逗号。"
    exit 1
  fi
fi

is_port_open() {
  local port="$1"
  "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex(('127.0.0.1', int('$port')))==0 else 1)"
}

is_panel_healthy() {
  local port="$1"
  "$PY" -c "import json,sys,urllib.request; o=urllib.request.build_opener(urllib.request.ProxyHandler({})); d=json.loads(o.open(f'http://127.0.0.1:{int(sys.argv[1])}/api/health', timeout=1.5).read().decode('utf-8')); sys.exit(0 if d.get('ok') and d.get('service') in ('RouteDeck', 'ary-ProxyMax') else 1)" "$port" >/dev/null 2>&1
}

META_OUTPUT="$(cd "$ROOT_DIR" && "$PY" - <<'PY'
import base64, json
from pathlib import Path
from src.clash_client import ensure_mihomo_config_file_stability
from src.config import CHANNELS, MIHOMO_EXE, PANEL_PORT, STATE_FILE

state_channels = {}
if STATE_FILE.exists():
    try:
        state_channels = (json.loads(STATE_FILE.read_text(encoding="utf-8")) or {}).get("channels") or {}
    except Exception:
        state_channels = {}

print(f"PANEL_PORT={PANEL_PORT}")
print(f"MIHOMO_BIN={MIHOMO_EXE if MIHOMO_EXE.exists() else ''}")
for cid, ch in CHANNELS.items():
    if ch.get("managed"):
        cfg_path = Path(ch["config_path"])
        try:
            ensure_mihomo_config_file_stability(cfg_path)
        except Exception:
            pass
        st = state_channels.get(cid) or {}
        killed = "1" if st.get("killed") else "0"
        last_node = "" if st.get("killed") else str(st.get("last_node") or "")
        node_b64 = base64.b64encode(last_node.encode("utf-8")).decode("ascii")
        ctrl_port = int(ch.get("ctrl_port") or 0)
        group = str(ch.get("group") or "")
        print(f"CH={cid}|{int(ch['port'])}|{ctrl_port}|{group}|{ch['runtime_dir']}|{cfg_path}|{killed}|{node_b64}")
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

# 1. 按配置幂等拉起受控 Mihomo 代理通道，并按 state.json 恢复上次稳定节点
if [[ -n "$MIHOMO_BIN" && -x "$MIHOMO_BIN" ]]; then
  for item in "${MANAGED_CHANNELS[@]+"${MANAGED_CHANNELS[@]}"}"; do
    IFS='|' read -r _cid ch_port ctrl_port ch_group rt_dir yaml_path is_killed node_b64 <<< "$item"
    if [[ -f "$yaml_path" ]] && ! is_port_open "$ch_port"; then
      mkdir -p "$rt_dir"
      nohup "$MIHOMO_BIN" -d "$rt_dir" -f "$yaml_path" >"$rt_dir/run.log" 2>&1 &
      for _ in $(seq 1 15); do
        if is_port_open "$ch_port" && { [[ "$ctrl_port" -le 0 ]] || is_port_open "$ctrl_port"; }; then
          break
        fi
        sleep 0.2
      done
      if [[ "$ctrl_port" -gt 0 && -n "$ch_group" && "$is_killed" != "1" && -n "$node_b64" ]] && is_port_open "$ctrl_port"; then
        "$PY" - "$ctrl_port" "$ch_group" "$node_b64" <<'PY' >/dev/null 2>&1 || true
import base64, json, sys, urllib.parse, urllib.request
ctrl_port = int(sys.argv[1])
group = sys.argv[2]
node = base64.b64decode(sys.argv[3]).decode("utf-8")
if node:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{ctrl_port}/proxies/" + urllib.parse.quote(group)
    body = json.dumps({"name": node}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": "application/json"})
    opener.open(req, timeout=5).read()
PY
      fi
    fi
  done
else
  echo "提示：未自动探测到 Mihomo 内核（可安装 Clash Verge / Mihomo Party 或执行 brew install mihomo）。"
fi

# 2. 幂等拉起总控面板服务并校验健康接口
SERVER_LOG="$LOG_DIR/server_startup.log"
if is_port_open "$PANEL_PORT"; then
  if ! is_panel_healthy "$PANEL_PORT"; then
    echo "错误：端口 ${PANEL_PORT} 已被其他程序占用（非 RouteDeck），请在 config.local.json 修改 panel.port 或关闭占用程序。"
    exit 1
  fi
else
  (cd "$ROOT_DIR" && nohup "$PY" -m src.server >>"$SERVER_LOG" 2>&1 &)
  READY=0
  for _ in $(seq 1 25); do
    if is_panel_healthy "$PANEL_PORT"; then
      READY=1
      break
    fi
    sleep 0.2
  done
  if [[ "$READY" -ne 1 ]]; then
    echo "错误：总控面板服务未能就绪，最近启动日志如下："
    tail -n 20 "$SERVER_LOG" 2>/dev/null || true
    echo "如缺依赖，请先运行：bash scripts/install_mac.sh"
    exit 1
  fi
fi

# 3. 若已安装 rumps，则幂等拉起苹果原生顶部菜单栏图标
if "$PY" -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('rumps') else 1)"; then
  if ! pgrep -f 'src\.mac_menubar' >/dev/null 2>&1; then
    (cd "$ROOT_DIR" && nohup "$PY" -m src.mac_menubar >>"$LOG_DIR/menubar_startup.log" 2>&1 &)
  fi
  echo "RouteDeck 已启动：总控台 http://127.0.0.1:${PANEL_PORT} ，顶部菜单栏状态图标已就绪。"
else
  echo "RouteDeck 后台与总控台已启动：http://127.0.0.1:${PANEL_PORT}"
  echo "提示：如需屏幕右上角原生菜单栏图标，建议运行：bash scripts/install_mac.sh"
fi
