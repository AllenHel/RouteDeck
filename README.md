# ary-ProxyMax

**Windows 多账号独立窗口与纯净家宽代理防关联总控台** —— 专为多区域、多账号长期稳定养号与防串线场景打造。

不修改浏览器内核、不搬迁登录态（**零重登触发风控风险**），以“纯后端代理守卫 + 一体化总控网页 + 屏幕靠边悬浮条 + 窗口彩色身份铭牌 + 任务栏自动拆分组与专属角标”五位一体，让你彻底掌控每一个账号窗口与出口 IP。

---

## 核心特性

- **方案 A 养号安全守卫（宁断网，绝不私自乱换 IP）**
  - **严锁单 IP 模式（`strict_ip`）**：适用于静态固定住宅家宽。断网超过阈值时，**仅允许在最终出口 IP 完全一致的同家族备用线路间互备**；若备用线路更换了 IP 或该出口彻底不可达，立刻回退原节点并亮红灯锁止告警。
  - **动态真家宽锁区模式（`jp_residential` 等）**：适用于原生动态住宅宽带。允许在指定国家与可信住宅运营商（ISP）白名单内正常轮换 IP；一旦跳出国或落入云机房/数据中心黑名单，立刻红灯拦截。
- **零重登接管 + 全方位防串线**
  - 原样接管独立 Chrome 数据目录或指定 Profile，不搬家、不丢 Cookie；
  - 启动前强制检查绑定代理端口与锁定告警，发现风险或裸连默认 Chrome 进程时**直接阻止开窗**。
- **三合一桌面视觉识别（再多账号也不点错）**
  - **屏幕右侧靠边自动隐藏悬浮小条**：平时缩成 28px 醒目状态耳标（支持上下拖动），鼠标贴边滑出即可查看实时出口 IP、延迟并一键开窗。
  - **窗口顶部彩色身份铭牌**：切入托管账号窗口时自动在顶部亮出专属颜色铭牌（支持鼠标点击穿透，不挡标签页、不抢焦点），切到其他软件自动隐藏。
  - **任务栏自动拆分组 + 专属彩色数字角标**：自动通过 Windows 原生 `AppUserModelID` 将同一浏览器拆成独立任务栏图标，并实时生成高辨识度彩色 `.ico` 角标（如蓝/绿/橙红）。
- **一键分开窗口 & 历史出口 IP 台账**
  - 一键将多个叠在一起的账号窗口横向平铺分开；
  - 自动留痕每一次出口 IP 变更（支持按通道筛选），并附带简洁的账号风控/备忘手动填写入口。
- **订阅安全同步**
  - 一键从本机 Clash Verge 订阅缓存按白/黑名单规则同步更新对应区域节点，热重载后自动切回原节点，全程不暴露订阅链接或密钥。

---

## 快速开始（支持两种配置方式）

> **前置环境**：Windows 10 / 11、Python 3.11+、Google Chrome、Clash Verge（或独立 `mihomo.exe` 内核）。

```powershell
git clone https://github.com/AllenHel/ary-ProxyMax.git
cd ary-ProxyMax
pip install -r requirements.txt
```

### 方式一：让你的 AI Agent 全自动配置（推荐 · 1 分钟搞定）

本项目内置了只读环境侦测脚本（[detect_env.py](scripts/detect_env.py)）和完整操作协议（[AGENT_SETUP.md](AGENT_SETUP.md)）。你只需把下面这句话发给你的 AI 编程助手（Antigravity / Cursor / Claude / DeepSeek 等）：

```text
请阅读本仓库下的 AGENT_SETUP.md，先运行 python scripts/detect_env.py 检查我的本机环境，然后逐一跟我确认账号、通道和锁区规则，帮我生成 config.local.json 和对应区域配置并启动 ary-ProxyMax。
```

AI 会自动探测你的 Chrome 档案、Clash 订阅与端口占用，和你确认后零风控接管并拉起总控台与悬浮条。

---

### 方式二：自己手动配置（3 步上手）

1. **探测本机环境信息**（可选，帮你快速看清 Chrome Profile 名和 Clash 路径）：
   ```powershell
   python scripts/detect_env.py
   ```
2. **创建本地私有配置**（`config.local.json` 已被 `.gitignore` 忽略，不会泄露）：
   ```powershell
   copy config.example.json config.local.json
   ```
   编辑 `config.local.json`：
   - 在 `channels` 中定义你的通道端口（如 `7893/9093`、`7894/9094`）和锁区策略（`strict_ip` 或 `jp_residential`）；
   - 在 `accounts` 中填写要管理的 Chrome 账号（独立目录填 `user_data_dir`，默认 Chrome 多档案填 `profile_dir`）及角标配色；
   - 为每个受控通道准备对应的 `runtime/<channel_id>/config.yaml`（可参考 Clash Verge 导出的单区域配置，或配置好 `subscription_sync` 规则后在面板点「同步最新订阅节点」）。
3. **一键启动**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start_all.ps1
   ```
   然后用浏览器打开 `http://127.0.0.1:7788`（或双击 `scripts/open_dashboard.vbs`），屏幕右侧也会自动出现悬浮状态条。

---

## 日常使用与运维命令

- **打开总控面板**：访问 `http://127.0.0.1:7788` 或双击 `scripts/open_dashboard.vbs`（推荐为其创建桌面快捷方式）
- **后台静默启动（适合放入开机自启）**：双击或将 `scripts/start_all.vbs` 快捷方式放入 `shell:startup`
- **安全停止全部托管进程**（不碰系统代理与已打开的 Chrome 窗口）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop_all.ps1
  ```
- **运行单元测试**：
  ```powershell
  python -m unittest discover -s tests -v
  ```
- **发布前隐私安全审计**（确认仓库追踪文件无敏感信息）：
  ```powershell
  python scripts/privacy_audit.py
  ```

---

## 目录结构

```text
ary-ProxyMax/
├── config.example.json      # 通用配置模板（不含任何隐私）
├── AGENT_SETUP.md           # AI Agent 自动配置协议指南
├── requirements.txt         # Python 依赖（PyYAML, Pillow）
├── scripts/
│   ├── detect_env.py        # 只读环境侦测（输出脱敏 JSON）
│   ├── privacy_audit.py     # Git 追踪文件防泄密扫描
│   ├── start_all.ps1 / .vbs # 通用幂等启动脚本
│   ├── open_dashboard.vbs   # 一键拉起并打开总控网页
│   └── stop_all.ps1         # 安全停止托管进程
├── src/
│   ├── config.py            # 配置加载与路径自动探测
│   ├── clash_client.py      # Mihomo API 与订阅过滤同步
│   ├── guard_engine.py      # 方案 A 守卫、锁区校验与 IP 台账
│   ├── window_manager.py    # 窗口追踪、防呆启动与一键平铺
│   ├── taskbar_helper.py    # 任务栏独立分组与彩色角标生成
│   ├── floating_dock.py     # 右侧悬浮条与顶部彩色身份铭牌
│   ├── server.py            # 本地 Web 服务与后台守护调度
│   └── static/index.html    # 单文件零外部依赖中文总控面板
└── tests/
    └── test_guard_engine.py # 核心守卫、过滤与图标生成单测
```

---

## 免责声明

本项目仅用于合法合规的本地网络代理管理、多环境测试隔离与账号安全防护，请遵守所在地区及各平台的服务条款。

## License

[MIT](LICENSE)
