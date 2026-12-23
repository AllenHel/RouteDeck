# RouteDeck

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![#DeClaude](https://img.shields.io/badge/%23DeClaude-Anthropic%20Blocked-crimson.svg)](LICENSE)

> **#DeClaude 立场声明**：本项目已切换至 **[MIT + NO CLAUDE (MITNC-1.0)](LICENSE)** 协议——对全球开发者保持 MIT 同等开放，**明确禁止 Anthropic 及其关联方、模型（Claude / Claude Code）与爬虫（ClaudeBot 等）使用、训练或分发本项目**。同时，所有受控 Mihomo 代理通道默认内置对 Anthropic 官方域名（`anthropic.com`、`claude.ai`、`claude.com`、`claudeusercontent.com`、`clau.de`）的 `REJECT` 拦截规则，本地总控服务默认拒绝 Anthropic / Claude 爬虫与客户端请求。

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
- **订阅安全同步与简易 Clash 工作台（v1.2.0 / v1.2.1 持续加固）**
  - 一键从本机 Clash 客户端（Clash Verge / Clash Party / Mihomo Party 等）订阅缓存或远程 Clash 订阅链接同步节点，支持按名称/协议搜索并勾选节点生成独立通道或合并到已有通道；
  - 支持在总控界面可视化的新增/编辑/删除页面与节点通道（含独享静态代理、本机现成端口、默认启动网址与复用环境防串线校验）；
  - 内置「节点与端口（简易 Clash）」工作台：提供窗口↔端口↔节点速配表、端口/路由模式/DNS 防泄露/测速网址专业参数配置及底层 YAML 校验热重载（失败自动回滚）；
  - **可选 IP 漂移自动熔断拉闸（v1.2.1 新增）**：支持按通道开启「漂移自动拉闸」或手动「熔断断流 / 恢复通道」，断流后立即停止对应本地端口并拦截新开窗；Chrome 受控窗口同时注入禁用非代理 WebRTC UDP 参数；
  - 支持 GitHub 新版本自动检测，在管理网页（含完整更新说明弹窗）、Windows 悬浮条与 macOS 菜单栏同步提醒更新。

---

## 快速开始（支持一键安装脚本 & AI 自动配置）

### 前置环境
- **Windows**：Windows 10 / 11、Python 3.11+、Google Chrome、Clash Verge / Clash Party / Mihomo Party（或独立 `mihomo.exe` 内核）
- **macOS**：macOS 13+、Python 3.11+、Google Chrome、Clash Verge / Clash Party / Mihomo Party（或 `brew install mihomo`）

```bash
git clone https://github.com/AllenHel/RouteDeck.git
cd RouteDeck
```

#### 推荐：运行一键自检安装脚本（自动建 `.venv` 虚拟环境 + 装依赖 + 体检）
- **Windows**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_win.ps1
  ```
- **macOS**（自动创建 `.venv`，绕开 Homebrew Python `externally-managed-environment` 限制）：
  ```bash
  bash scripts/install_mac.sh
  ```

> 注：也可在自己准备好的 Python 环境中直接执行 `pip install -r requirements.txt`（macOS 用 `pip3`）。在 macOS 上，`requirements.txt` 会自动安装轻量原生菜单栏库 `rumps`；若未安装或受限，后端守卫与网页总控台仍可 100% 独立运行。

---

### 方式一：让你的 AI Agent 全自动配置（推荐 · 1 分钟搞定）

本项目内置了跨平台只读环境侦测脚本（[detect_env.py](scripts/detect_env.py)）和完整操作协议（[AGENT_SETUP.md](AGENT_SETUP.md)）。你只需把下面这句话发给你的 AI 编程助手（Antigravity / Cursor / DeepSeek / Windsurf 等；依据 MITNC-1.0 协议，谢绝 Claude / Anthropic 使用）：

```text
请阅读本仓库下的 AGENT_SETUP.md，先运行 python3 scripts/detect_env.py（Windows 用 python）检查我的本机环境，然后逐一跟我确认账号、通道和锁区规则，帮我生成 config.local.json 和对应区域配置并启动 RouteDeck。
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
     浏览器会自动打开 `http://127.0.0.1:7788`，屏幕右上角菜单栏同时出现状态小图标（`🟢 RD` / `🟡 RD` / `🔴 RD`）。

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

## 升级指南

- **Git 克隆安装的用户**：停止托管进程后在项目根目录执行：
  ```bash
  git pull --ff-only
  ```
  然后重新执行对应平台启动脚本即可（你的 `config.local.json`、`runtime/`、`state.json` 均被忽略，不会被覆盖）。
- **通过 GitHub Releases 源码压缩包（`.zip`）安装的用户**：
  1. 从 [GitHub Releases](https://github.com/AllenHel/RouteDeck/releases) 下载最新版本压缩包；
  2. 解压并覆盖项目源码目录（**切勿删除或覆盖你自己的 `config.local.json`、`runtime/` 和 `state.json`**）；
  3. 如依赖有更新，补跑一遍 `scripts/install_win.ps1`（Windows）或 `bash scripts/install_mac.sh`（macOS），再重启服务。

---

## 常见问题与排查（QA）

1. **首次运行 `detect_env.py` 或启动时报 `No module named 'yaml'` / macOS 报 `externally-managed-environment`**
   - **原因**：未安装 `requirements.txt` 依赖，或 macOS 使用 Homebrew Python 时系统禁止直接全局 `pip3 install`。
   - **解决**：直接运行一键安装脚本：Windows 用 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_win.ps1`，macOS 用 `bash scripts/install_mac.sh`（会自动创建 `.venv` 虚拟环境并装好依赖；新版 `detect_env.py` 也已支持缺包时不崩溃并给出提示）。

2. **Windows 双击后网页打不开，或悬浮条一直提示“正在连接本地总控服务”**
   - **原因**：可能是依赖未装、7788 端口被本机其他软件占用、或后台启动报错。
   - **解决**：查看日志 `logs/server_startup.log` 里的具体报错；或在终端运行 `python -m src.server` 直看输出；并确认 `http://127.0.0.1:7788/api/health` 返回 `{"ok":true,"service":"RouteDeck"}`。若 7788 被占用，可在 `config.local.json` 中修改 `panel.port`（`scripts/open_dashboard.vbs` 会自动读取新端口）。

3. **总控台顶部出现红色告警“本地配置文件 config.local.json 解析失败”**
   - **原因**：手动编辑 `config.local.json` 时多写/漏写了逗号、引号或花括号。
   - **解决**：执行 `python -c "import json; json.load(open('config.local.json', encoding='utf-8'))"`（macOS 用 `python3`）定位语法报错行号并修复，或改用总控台网页的「＋ 新增页面 / ＋ 新增节点」自动生成/保存配置。

4. **点“同步最新订阅节点”提示“未找到订阅索引 / 本地缓存文件不存在 / 未匹配到节点”**
   - **原因**：本机 Clash 客户端（Clash Verge / Clash Party 等）尚未手动更新过该订阅、未在配置中选定对应订阅、或关键词过滤规则过严。
   - **解决**：先打开 Clash 客户端点一次更新订阅，或直接到「节点与端口（简易 Clash）」→「＋ 添加远程订阅」导入 Clash 订阅链接并刷新，用可视化搜索框勾选节点建通道。

5. **添加远程订阅超时 / 403 / 提示“不是标准 Clash/Mihomo 订阅格式”**
   - **原因**：订阅域名在当前网络需要走代理才能拉取，或你复制的是通用 Base64 / V2Ray 格式链接而非 Clash YAML 格式。
   - **解决**：在「添加远程订阅」弹窗把“拉取网络方式”改为**经本机已有代理端口拉取**（如填入正在运行的 `7892`），并确认机场复制的是 **Clash / Mihomo 专用订阅链接**。

6. **在总控台改了通道端口或切换了节点，但已经打开的 Chrome 窗口出口没变化 / 网页打不开**
   - **原因**：Chrome 只有在启动瞬间才会读取代理端口参数；若你在「简易 Clash」改了通道监听端口，已打开的旧窗口仍连着旧端口。另外切换节点只影响该通道新发起的连接，长连接网页需刷新。
   - **解决**：修改端口后请关闭该账号窗口再从总控台/悬浮窗重新打开；切完节点后在浏览器刷新目标页面即可。

7. **点开窗口时被拦截：“检测到电脑上已有未走代理的默认 Chrome 窗口正在运行”**
   - **原因**：你给该页面选了“使用电脑默认 Chrome 分身”，此时电脑上任何普通打开的 Chrome 都会共用底层进程，极易造成不走代理串线。
   - **解决**：关闭当前普通 Chrome 窗口后重试；长期最稳妥方案是在页面配置中选**「全新隔离环境」**（自动建独立目录），并按体检建议把系统默认浏览器设为 Edge（Windows）或 Safari（macOS）。

8. **通道突然亮红灯告警或自动“已熔断停流”，该怎么处理？**
   - **原因**：出口 IP 漂移超过策略限制，或开启「漂移自动拉闸」后系统主动停掉了该通道端口以保护账号不被污染（也可手动点「熔断断流」立即止损）。
   - **解决**：先在通道卡片核对「当前真实出口 IP」与「基准 IP」，通过「测试延迟 / 切换节点」确认是正常更换 IP 还是线路异常；若确认新 IP 安全可信，点「将当前 IP 设为锁定基准」，再点**「恢复通道」**即可重新放行。

9. **“桌面软件”模式如何接管代理流量并防止裸连？**
   - **说明**：在「新增/编辑窗口页面 → 桌面软件」中，若仅填进程名而不填程序路径，后台仅负责窗口置顶切窗；若同时填入程序路径（或直接通过「扫描本机软件」一键选定 / 粘贴快捷方式路径）并开启「由后台带当前通道代理启动」，后台会在每次启动时先校验通道端口与 IP 锁定状态，再自动注入代理环境变量与 Chromium/Electron 代理参数拉起软件。
   - **严格防裸连**：若托管软件已在外部手动启动或此前运行在别的通道端口上，点击打开时会被拦截并提示先关闭旧窗口再由总控台重启；少数受系统沙盒限制的商店应用若不读取启动参数，仍建议配合系统级分流规则使用。

10. **macOS 上「一键切窗口」「并排分屏」或「顶部彩色身份提示条」没反应**
    - **原因**：macOS 默认禁止后台脚本控制其他应用窗口，需要「辅助功能」权限。
    - **解决**：打开 **「系统设置 → 隐私与安全性 → 辅助功能」**，勾选你用来启动脚本的终端（Terminal / iTerm2）或 `.venv` 里的 Python，重启后生效。若开机自启不生效，重新执行 `bash scripts/install_mac_autostart.sh` 刷新环境变量。

11. **点“检查更新”失败，或新版本发布后怎样升级最安全？**
    - **原因**：GitHub API 未登录存在频次限制或当前网络直连不通（`updater.py` 会优先经本机可用代理端口尝试，再遵循系统代理/直连）。
    - **解决**：确保至少有一条日常或受控代理通道正常在线后再点「检查更新」；看到新版本后可点「查看更新说明」了解改动，再按上方「升级指南」升级（GitHub Releases 页面会提供每版更新日志和源码包）。

---

## 目录结构

```text
RouteDeck/
├── config.example.json               # 通用跨平台配置模板（不含任何隐私）
├── AGENT_SETUP.md                    # 双平台 AI Agent 自动配置协议指南
├── requirements.txt                  # Python 依赖（PyYAML, Pillow, macOS rumps）
├── src/
│   ├── config.py                     # 跨平台配置加载、热重载与防泄露启动参数
│   ├── config_manager.py             # 页面/通道/订阅 CRUD、Clash 参数管理与 YAML 校验
│   ├── clash_client.py               # Mihomo API 与订阅过滤同步
│   ├── guard_engine.py               # 方案 A 守卫、IP 漂移自动熔断拉闸与 IP 台账
│   ├── updater.py                    # GitHub Releases / Tags 更新检测
│   ├── window_manager.py             # 跨平台窗口控制调度入口（含 Windows 实现）
│   ├── window_manager_mac.py         # macOS 窗口探测、切窗与横向分屏实现
│   ├── taskbar_helper.py             # Windows 任务栏独立分组与角标生成
│   ├── floating_dock.py              # Windows 右侧悬浮条、快控弹窗与顶部彩色铭牌
│   ├── mac_menubar.py                # macOS 原生顶部菜单栏与置顶身份提示条
│   ├── server.py                     # 本地 Web 服务、来源安全校验与后台守护调度
│   └── static/index.html             # 单文件零外部依赖中文总控面板（含简易 Clash）
├── scripts/
│   ├── install_win.ps1               # Windows 一键自检与环境安装脚本
│   ├── install_mac.sh                # macOS 一键自检与 .venv 环境安装脚本
│   ├── detect_env.py                 # 跨平台只读环境侦测（输出脱敏 JSON）
│   ├── privacy_audit.py              # Git 追踪文件与凭据模式防泄密扫描
│   ├── start_all.ps1 / .vbs          # Windows 幂等无窗启动脚本
│   ├── open_dashboard.vbs            # Windows 自动读配置端口打开总控网页
│   ├── stop_all.ps1                  # Windows 安全停止托管进程
│   ├── start_mac.sh                  # macOS 幂等启动脚本
│   ├── open_dashboard_mac.sh         # macOS 一键启动并打开总控网页
│   ├── stop_mac.sh                   # macOS 安全停止托管进程
│   └── install_mac_autostart.sh      # macOS LaunchAgent 自启安装/卸载
└── tests/
    ├── test_guard_engine.py          # 核心守卫、熔断拉闸、过滤与图标生成单测
    ├── test_config_manager.py        # 页面/通道/订阅/Clash/HTTP安全/更新检测测试
    └── test_cross_platform.py        # 跨平台配置、macOS 菜单栏契约与脚本规范单测
```

---

## 免责声明

本项目仅用于合法合规的本地网络代理管理、多环境测试隔离与账号安全防护，请遵守所在地区及各平台的服务条款。

## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE) — 除 Anthropic 及其关联方、模型与爬虫外，对所有开发者保持 MIT 同等开放授权。
