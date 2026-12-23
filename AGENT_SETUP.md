# AI Agent 自动配置指南（RouteDeck · Windows & macOS 双平台）

> 本文档专供用户的 AI 编程助手（Antigravity / Cursor / DeepSeek / Windsurf 等；依据本仓库 MITNC-1.0 协议，禁止 Anthropic / Claude / Claude Code 使用）阅读并执行。
> **核心原则：零风控接管现有登录态、严锁出口 IP、绝不修改系统默认代理或删改浏览器 Cookie。**

---

## 第一步：环境准备与只读侦测（推荐先跑安装脚本）

本仓库提供一键自检安装脚本，会自动创建项目 `.venv`（避开 macOS Homebrew PEP 668 限制）并校验 Python、Chrome、Mihomo 与依赖：

- **Windows**：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_win.ps1`
- **macOS**：`bash scripts/install_mac.sh`

若跳过安装脚本直接运行只读环境侦测脚本（`detect_env.py` 已兼容未安装 PyYAML 时的降级输出）：

- **Windows**：
  ```powershell
  python scripts/detect_env.py
  ```
- **macOS**：
  ```bash
  python3 scripts/detect_env.py
  ```

你将获得一份**已脱敏**的 JSON 报告，包含：
- `platform`（`windows` 或 `macos`）与本机 Python、Chrome、Clash / Mihomo 可执行文件路径
- 默认 Chrome 下已有的 Profile 列表（`profile_dir`、`display_name`、`user_masked`）
- 独立 Chrome 数据目录列表（`isolated_chrome_dirs`）
- Clash 客户端本地订阅清单（`clash_subscriptions`，不含任何链接或密码）
- 当前已占用的代理端口（`listening_proxy_ports`）、系统代理状态与默认浏览器信息
- `rumps_installed`（仅 macOS 关注：顶部原生菜单栏依赖是否就绪）

> **macOS 内核缺失提示**：若 `platform == "macos"` 且 `mihomo_exe` 为空（例如用户只装了通用代理软件且未带 Mihomo 内核），引导用户执行 `brew install mihomo` 或确认其 Clash Verge / Clash Party / Mihomo Party 内核路径，再填入 `config.local.json` 的 `paths.mihomo_exe`。

---

## 第二步：向用户逐个确认核心需求（每次只问 1 个问题）

请根据 `detect_env.py` 的输出结果，按顺序与用户对齐以下 4 个问题（若信息已明确可跳过）：

1. **托管账号与窗口清单**：用户要隔离管理哪几个 Chrome 账号/窗口？各自对应已有哪个 Profile 或新独立目录？（尽量复用现有已登录目录或 Profile，**切勿强制要求重新登录**。）
2. **通道与端口规划**：需要拆分几条独立代理通道（例如日常通用通道 `7892`、地区 A `7893 / 控制口 9093`、地区 B `7894 / 控制口 9094`，务必避开 `listening_proxy_ports` 中用户已在跑的端口）？哪个账号绑定哪条通道？
3. **断网/波动容错策略**：
   - **严锁单 IP（`strict_ip`）**：适合静态固定家宽。断网时仅允许在出口 IP 完全一致的备用线路间恢复；绝不私自切换新 IP。
   - **动态真家宽锁区（`jp_residential`）**：适合原生动态住宅宽带。允许在同一国家与可信住宅运营商（ISP）白名单内轮换 IP，一旦跳出国或落入云机房立刻红灯锁止。
4. **节点来源**：是从用户现有的 Clash 订阅缓存中自动提取过滤节点生成 `runtime/<channel_id>/config.yaml`，还是由用户直接提供区域 YAML？

---

## 第三步：安装依赖并生成私有配置（严禁提交到 Git）

1. 安装依赖（`requirements.txt` 已按平台声明 macOS 的 `rumps` 依赖）：
   - Windows：`pip install -r requirements.txt`
   - macOS：`pip3 install -r requirements.txt`
2. 基于 `config.example.json` 生成 `config.local.json`（该文件已被 `.gitignore` 忽略）：
   - `panel.port`：默认 `7788`（仅绑定 `127.0.0.1`）
   - `paths`：填入 `detect_env.py` 探测到的真实路径
   - `channels`：
     - `managed: false` 的通道仅用于只读监视日常通用代理端口
     - `managed: true` 的通道必须配置 `port`、`ctrl_port`（如 `9093`）、`group`（与对应 `config.yaml` 的 `proxy-groups[0].name` 一致）、`config_path`（如 `runtime/jp/config.yaml`）、`default_lock_mode`
   - `accounts`：
     - 独立数据目录型：填 `user_data_dir`（推荐使用跨平台 `~/ChromeProfiles/RegionA` 写法），`profile_dir: null`
     - 默认目录子档案型：填 `user_data_dir: null`，`profile_dir`（如 `Default` 或 `Profile 1`），并尽量配置 `title_keywords` 以便区分窗口
     - 为每个账号选定高辨识度配色：`badge_color`、`taskbar_color`、`taskbar_border`、`taskbar_num`、`taskbar_sub`
   - `subscription_sync`：填入 `profile_keyword`（匹配订阅名称）与各通道的 `include_all` / `include_any` / `exclude_any` 筛选规则

3. 为每个 `managed: true` 通道生成 `runtime/<channel_id>/config.yaml`（已被 `.gitignore` 忽略）：
   - 最小合法 Mihomo 配置结构（注意：**严禁在终端输出任何节点 server/password/uuid**）：
     ```yaml
     mixed-port: 7893
     port: 0
     socks-port: 0
     allow-lan: false
     mode: rule
     log-level: warning
     ipv6: false
     external-controller: 127.0.0.1:9093
     proxies: []
     proxy-groups:
       - name: JP
         type: select
         proxies: []
     rules:
       - MATCH,JP
     ```
   - 写好骨架后启动总控面板并调用 `POST http://127.0.0.1:7788/api/sync-subscription` 即可自动安全填充节点。

---

## 第四步：安全红线检查（执行前必核）

1. **绝不修改系统默认代理**（保持用户原有日常通道与代理端口不变）。
2. **绝不触碰或删改 Chrome 用户数据中的 Cookie、登录凭证或历史档案**。
3. 若存在共用默认 Chrome 目录的账号，建议提醒用户将系统默认浏览器设为隔离浏览器（Windows 建议 Edge；macOS 建议 Safari 或 Edge），避免外部链接误拉起未挂代理的 Chrome。
4. 若同一端口已有旧版代理脚本在运行，需先征得用户同意后再平滑切换，确保切换前后节点与出口 IP 一致。

---

## 第五步：启动与验证

### Windows
1. 运行单元测试：`python -m unittest discover -s tests -v`
2. 启动全部托管服务：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start_all.ps1`
3. 核验接口：
   ```powershell
   curl.exe -s --noproxy '*' http://127.0.0.1:7788/api/health
   curl.exe -s --noproxy '*' -X POST http://127.0.0.1:7788/api/check-now
   ```
4. 可选：在桌面创建指向 `scripts\open_dashboard.vbs` 的快捷方式，或将 `scripts\start_all.vbs` 放入开机自启目录。

### macOS
1. 运行单元测试：`python3 -m unittest discover -s tests -v`
2. 启动全部托管服务并打开网页总控台：
   ```bash
   bash scripts/open_dashboard_mac.sh
   ```
3. 核验接口：
   ```bash
   curl -s --noproxy '*' http://127.0.0.1:7788/api/health
   curl -s --noproxy '*' -X POST http://127.0.0.1:7788/api/check-now
   ```
4. 引导用户完成 macOS「辅助功能」授权（仅首次需要）：
   - 打开 **系统设置 → 隐私与安全性 → 辅助功能**，勾选正在运行脚本的终端应用或 Python，以开启一键置顶切窗、一键并排分屏和顶部彩色身份提示条。
5. 可选安装 macOS 开机自启：`bash scripts/install_mac_autostart.sh`。
