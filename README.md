# ary-ProxyMax

**Windows & macOS 双平台多账号独立窗口与纯净家宽代理防关联总控台** —— 专为多区域、多账号长期稳定养号与防串线场景打造。

不修改浏览器内核、不搬迁登录态（**零重登触发风控风险**），以“纯后端代理守卫 + 一体化总控网页 + 原生桌面快控（Windows 右侧靠边悬浮条 & 任务栏独立角标 / macOS 原生顶部菜单栏 & 顶部彩色身份提示条）”协同运作，让你彻底掌控每一个账号窗口与出口 IP。

---

## 核心特性

- **方案 A 养号安全守卫（宁断网，绝不私自乱换 IP）**
  - **严锁单 IP 模式（`strict_ip`）**：适用于静态固定住宅家宽。断网超过阈值时，**仅允许在最终出口 IP 完全一致的同家族备用线路间互备**；若备用线路更换了 IP 或该出口彻底不可达，立刻回退原节点并亮红灯锁止告警。
  - **动态真家宽锁区模式（`jp_residential` 等）**：适用于原生动态住宅宽带。允许在指定国家与可信住宅运营商（ISP）白名单内正常轮换 IP；一旦跳出国或落入云机房/数据中心黑名单，立刻红灯拦截。
- **零重登接管 + 全方位防串线**
  - 原样接管独立 Chrome 数据目录或指定 Profile，不搬家、不丢 Cookie；
  - 启动前强制检查绑定代理端口与锁定告警，发现风险或裸连默认 Chrome 进程时**直接阻止开窗**。
- **双平台原生桌面交互（再多账号也不点错）**
  - **Windows 版**：屏幕右侧 28px 靠边自动隐藏悬浮条 + 窗口顶部鼠标穿透彩色身份铭牌 + 任务栏自动拆分组与高辨识度彩色数字角标。
  - **macOS 版**：屏幕右上角**原生顶部菜单栏常驻状态图标**（一眼看绿/黄/红健康状态，下拉一键切窗、分屏、巡检、进网页总控台） + 切到账号窗口时自动亮起的**顶部鼠标穿透彩色身份提示条**（自动避开刘海屏与系统菜单栏，不挡点击、不抢焦点）。
- **一键分开窗口 & 历史出口 IP 台账**
  - 一键将多个叠在一起的账号窗口横向平铺分开；
  - 自动留痕每一次出口 IP 变更（支持按通道筛选），并附带简洁的账号风控/备忘手动填写入口。
- **订阅安全同步与简易 Clash 工作台（v1.2.0 新增）**
  - 一键从本机 Clash 客户端（Clash Verge / Clash Party 等）订阅缓存或远程 Clash 订阅链接同步节点，支持按名称/协议搜索并勾选节点生成独立通道或合并到已有通道；
  - 支持在总控界面可视化的新增/编辑/删除页面与节点通道（含独享静态代理、本机现成端口、默认启动网址与复用环境防串线校验）；
  - 内置「节点与端口（简易 Clash）」工作台：提供窗口↔端口↔节点速配表、端口/路由模式/DNS 防泄露/测速网址专业参数配置及底层 YAML 校验热重载；
  - 支持 GitHub 新版本自动检测，在管理网页、Windows 悬浮条与 macOS 菜单栏同步提醒更新。

---

## 快速开始（支持两种配置方式）

### 前置环境
- **Windows**：Windows 10 / 11、Python 3.11+、Google Chrome、Clash Verge（或独立 `mihomo.exe` 内核）
- **macOS**：macOS 13+、Python 3.11+、Google Chrome、Clash Verge / Clash Party / Mihomo Party（或 `brew install mihomo`）

```bash
git clone https://github.com/AllenHel/ary-ProxyMax.git
cd ary-ProxyMax
pip3 install -r requirements.txt   # Windows 可用 pip install -r requirements.txt
```

> 注：在 macOS 上，`requirements.txt` 会自动安装轻量原生菜单栏库 `rumps`；若未安装或受限，后端守卫与网页总控台仍可 100% 独立运行。

---

### 方式一：让你的 AI Agent 全自动配置（推荐 · 1 分钟搞定）

本项目内置了跨平台只读环境侦测脚本（[detect_env.py](scripts/detect_env.py)）和完整操作协议（[AGENT_SETUP.md](AGENT_SETUP.md)）。你只需把下面这句话发给你的 AI 编程助手（Antigravity / Cursor / Claude / DeepSeek 等）：

```text
请阅读本仓库下的 AGENT_SETUP.md，先运行 python3 scripts/detect_env.py（Windows 用 python）检查我的本机环境，然后逐一跟我确认账号、通道和锁区规则，帮我生成 config.local.json 和对应区域配置并启动 ary-ProxyMax。
```

AI 会自动探测你的操作系统、Chrome 档案、Clash 订阅与端口占用，和你确认后零风控接管并拉起总控台与桌面快捷入口。

---

### 方式二：自己手动配置（3 步上手）

1. **探测本机环境信息**（可选，帮你快速看清 Chrome Profile 名、Mihomo 与 Clash 路径）：
   ```bash
   # Windows
   python scripts/detect_env.py
   # macOS
   python3 scripts/detect_env.py
   ```
2. **创建本地私有配置**（`config.local.json` 已被 `.gitignore` 忽略，不会泄露）：
   ```bash
   cp config.example.json config.local.json   # Windows cmd/pwsh 可用 copy
   ```
   编辑 `config.local.json`：
   - 在 `channels` 中定义你的通道端口（如 `7893/9093`、`7894/9094`，避开日常主代理端口）和锁区策略（`strict_ip` 或 `jp_residential`）；
   - 在 `accounts` 中填写要管理的 Chrome 账号（独立目录填 `user_data_dir`，支持跨平台 `~/ChromeProfiles/...`；默认 Chrome 多档案填 `profile_dir`）及角标配色；
   - 为每个受控通道准备对应的 `runtime/<channel_id>/config.yaml`（可先留空节点列表，配置好 `subscription_sync` 规则后在面板点「同步最新订阅节点」）。
3. **一键启动**：
   - **Windows**：
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start_all.ps1
     ```
     然后访问 `http://127.0.0.1:7788`（或双击 `scripts/open_dashboard.vbs`）。
   - **macOS**：
     ```bash
     bash scripts/open_dashboard_mac.sh
     ```
     浏览器会自动打开 `http://127.0.0.1:7788`，屏幕右上角菜单栏同时出现状态小图标（`🟢 PM` / `🟡 PM` / `🔴 PM`）。

---

## macOS 权限与开机自启说明

- **「辅助功能」权限（强烈建议开启，5 秒配置）**：
  - 首次在 Mac 上使用“一键切窗口到最前”、“一键并排分开窗口”或“顶部彩色身份提示条”时，需要在 **「系统设置 → 隐私与安全性 → 辅助功能」** 中勾选你运行脚本的终端（如 Terminal / iTerm2）或 Python。
  - 若暂不勾选，防飘 IP 守卫、网页总控台和防裸连打开账号依然完全正常可用。
- **开机自启（可选）**：
  ```bash
  bash scripts/install_mac_autostart.sh              # 安装自启
  bash scripts/install_mac_autostart.sh --uninstall  # 卸载自启
  ```

---

## 日常运维与安全命令

- **Windows 安全停止托管进程**（不碰系统代理与已开浏览器窗口）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop_all.ps1
  ```
- **macOS 安全停止托管进程**（不碰日常主 Clash 与已开浏览器窗口）：
  ```bash
  bash scripts/stop_mac.sh
  ```
- **运行单元测试**：
  ```bash
  python3 -m unittest discover -s tests -v   # Windows 用 python
  ```
- **发布前隐私安全审计**（确认仓库追踪文件无敏感信息）：
  ```bash
  python3 scripts/privacy_audit.py           # Windows 用 python
  ```

---

## 目录结构

```text
ary-ProxyMax/
├── config.example.json               # 通用跨平台配置模板（不含任何隐私）
├── AGENT_SETUP.md                    # 双平台 AI Agent 自动配置协议指南
├── requirements.txt                  # Python 依赖（PyYAML, Pillow, macOS rumps）
├── scripts/
│   ├── detect_env.py                 # 跨平台只读环境侦测（输出脱敏 JSON）
│   ├── privacy_audit.py              # Git 追踪文件防泄密扫描
│   ├── start_all.ps1 / .vbs          # Windows 幂等启动脚本
│   ├── open_dashboard.vbs            # Windows 一键打开总控网页
│   ├── stop_all.ps1                  # Windows 安全停止托管进程
│   ├── start_mac.sh                  # macOS 幂等启动脚本
│   ├── open_dashboard_mac.sh         # macOS 一键启动并打开总控网页
│   ├── stop_mac.sh                   # macOS 安全停止托管进程
│   └── install_mac_autostart.sh      # macOS LaunchAgent 自启安装/卸载
├── src/
│   ├── config.py                     # 跨平台配置加载与路径自动探测
│   ├── clash_client.py               # Mihomo API 与订阅过滤同步
│   ├── guard_engine.py               # 方案 A 守卫、锁区校验与 IP 台账
│   ├── window_manager.py             # 跨平台窗口控制调度入口（含 Windows 实现）
│   ├── window_manager_mac.py         # macOS 窗口探测、切窗与横向分屏实现
│   ├── taskbar_helper.py             # Windows 任务栏独立分组与角标生成
│   ├── floating_dock.py              # Windows 右侧悬浮条与顶部彩色铭牌
│   ├── mac_menubar.py                # macOS 原生顶部菜单栏与置顶身份提示条
│   ├── server.py                     # 本地 Web 服务与后台守护调度
│   └── static/index.html             # 单文件零外部依赖中文总控面板
└── tests/
    ├── test_guard_engine.py          # 核心守卫、过滤与图标生成单测
    └── test_cross_platform.py        # 跨平台配置、macOS 逻辑与脚本规范单测
```

---

## 免责声明

本项目仅用于合法合规的本地网络代理管理、多环境测试隔离与账号安全防护，请遵守所在地区及各平台的服务条款。

## License

[MIT](LICENSE)
