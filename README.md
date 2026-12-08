# Colab Monitor

[![Build Cross-Platform Releases](https://github.com/mathMing/colab-monitor/actions/workflows/build-release.yml/badge.svg)](https://github.com/mathMing/colab-monitor/actions/workflows/build-release.yml)
[![Release](https://img.shields.io/github/v/release/mathMing/colab-monitor)](https://github.com/mathMing/colab-monitor/releases)
[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
![Platforms](https://img.shields.io/badge/Platforms-macOS%20%7C%20Windows%20%7C%20Linux-informational)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB)

**Colab Monitor** 是一款支持 **macOS / Windows / Linux** 三端的 Google Colab GPU / TPU 算力余量实时监控与抢占桌面软件。

Google Colab 官方 `google-colab-cli` 目前不支持 Windows，且平台近期高端算力（H100 / A100 / G4 / TPU）经常排队缺货、也未提供“只读查余量”的接口。本项目通过内嵌纯 Python Colab REST + OAuth2 客户端与桌面可视化界面，让你在三大主流桌面系统上开箱即用：**一键探测当前是否有卡、统计 24 小时历史命中规律、或在有余量时第一时间抢占并桌面提醒**。

---

## 核心特性

- **原生跨平台（Windows / macOS / Linux）**：不依赖外部 `colab` 命令行子进程，直接调用纯 Python HTTPS 接口完成鉴权、查询、分配与释放。
- **图形化软件内 Google 登录 / 退出**：内置 OAuth2 授权引导弹窗，凭证自动保存于系统密钥服务（macOS 钥匙串 / Windows 凭据管理器 / Linux Keyring；无钥匙串的 Linux 自动降级为 `0o600` 私密文件）。
- **双模式工作流**：
  - **`probe`（默认，安全测余量）**：按顺序探测勾选型号；即使分配成功也会**立即自动释放**（仅运行 1–2 秒，几乎不消耗算力点），用于摸清放卡时段规律。
  - **`grab`（抢占并保留）**：按优先级顺序轮询，一旦任意目标卡分配成功立刻停止后续轮询并保留实例，触发桌面系统通知 + 网页提示音，给出直连 Colab 链接。
- **24 小时历史命中率热力图**：自动将每次探测持久化到 CSV，按型号 × 本地小时（`00`–`23`）可视化命中率与平均耗时。
- **多重余额与安全防护**：
  - 每次探测前检查剩余算力点（`--min-cu`，默认 `10 CU`），低于阈值自动停机。
  - 自动过滤单规格型号（`H100`、`G4`、`L4`、`V6E1`、`V5E1`）的 `--high-mem` 参数，避免触发 HTTP 400 拒绝。
  - 每次探测前后比对活跃会话列表，防止客户端超时或 503 后服务端残留“孤儿实例”持续扣费。
- **桌面窗口 + Web + CLI 三种运行方式**：默认以 `pywebview` 原生桌面窗口启动；也支持 `--web` 本地网页模式，以及跨平台终端命令 `colab-monitor-cli`。

---

## 支持的加速器型号

| 型号 | 类型 | 显存 / HBM 规格 | `--high-mem` 支持 | 说明 |
| :--- | :---: | :--- | :---: | :--- |
| **`H100`** | GPU | 80 GB VRAM | 单规格（自动忽略） | 需 Colab Pro+ 权限 |
| **`A100`** | GPU | 40 GB / 80 GB VRAM | 支持（80 GB） | Pro / Pro+ / Pay-As-You-Go |
| **`G4`** | GPU | 96 GB VRAM (RTX PRO 6000) | 单规格（自动忽略） | 需 Colab Pro+ 权限 |
| **`L4`** | GPU | 24 GB VRAM | 单规格（自动忽略） | 中端主力卡，库存相对充裕 |
| **`T4`** | GPU | 16 GB VRAM | 支持高内存 | 入门 GPU |
| **`V6E1`** | TPU | 32 GB HBM · 176 GB RAM | 单规格（自动忽略） | Trillium 单芯片 TPU（JAX / Flax） |
| **`V5E1`** | TPU | 16 GB HBM · 47 GB RAM | 单规格（自动忽略） | v5 lite 单芯片 TPU（JAX / Flax） |

---

## 下载与安装

### 方式一：直接下载发布包（推荐）

前往 [GitHub Releases](https://github.com/mathMing/colab-monitor/releases) 下载对应系统的预编译包：

- **macOS（Apple Silicon / arm64）**：下载 `ColabMonitor-macos-arm64.zip`，解压得到 `ColabMonitor.app`。
  > **提示**：由于预编译包未进行 Apple 商业公证签名，首次打开若系统拦截提示“无法验证开发者”，可在终端执行以下命令解除隔离属性后双击打开：
  > ```bash
  > xattr -cr ColabMonitor.app
  > open ColabMonitor.app
  > ```
- **Windows（x64）**：下载 `ColabMonitor-windows-x64.zip`，解压后双击运行 `ColabMonitor.exe`（内置 Edge WebView2 窗口）。
- **Linux（x64）**：下载 `colab-monitor-linux-x64.tar.gz`，解压后赋予执行权限运行：
  ```bash
  tar -xzf colab-monitor-linux-x64.tar.gz
  chmod +x colab-monitor
  ./colab-monitor
  ```
  > 注：Linux 桌面窗口需要系统存在 WebKitGTK / PyQt 依赖；若在无图形桌面（Headless）的服务器环境运行，程序会自动回退为本地网页服务模式（可通过 `--web --host 127.0.0.1 --port 8765` 启动）。

### 方式二：从源码运行（Python 3.12+ / `uv`）

```bash
git clone https://github.com/mathMing/colab-monitor.git
cd colab-monitor

uv venv --python 3.13
uv pip install -e ".[build]"

# 1. 启动原生桌面软件
uv run --no-sync colab-monitor

# 2. 或以本地浏览器网页模式启动
uv run --no-sync colab-monitor --web
```

---

## 使用指南

### 1. 软件内登录 Google 账号
1. 启动软件后，点击右上角 **「登录 Google 账号」**。
2. 在弹窗第 1 步点击 **「在浏览器中打开 Google 授权页」**，在默认浏览器中完成 Google 账号授权。
3. 复制页面显示的 **Authorization Code**，粘贴到弹窗第 2 步输入框并点击 **「确认登录」**。
4. 登录成功后，界面会自动同步剩余算力点（CU）、消耗速率、各型号账号授权状态以及当前活跃的 Colab 会话。

### 2. 探测余量与抢占实例
- **单卡即时探测**：点击任意卡片的 **「测空闲」**（仅探余量，有卡立即释放）或 **「抢一张」**（抢到后保留运行）。
- **多卡自动轮询**：勾选目标型号卡片左上角复选框（默认 `H100`、`A100`、`G4`），在下方选择 `probe` 或 `grab` 模式与轮询间隔（最低 30 秒），点击顶部 **「开始自动监控」**。
- **管理已有会话**：在左下角「当前账号活跃会话」列表中可直接点击 **「打开」** 在浏览器进入对应 Colab 实例，或点击 **「释放」** 安全关闭实例。

### 3. 跨平台终端 CLI（`colab-monitor-cli`）

适合服务器或习惯纯终端的用户，同样支持 Windows / macOS / Linux：

```bash
# 登录 / 退出 Google 账号
uv run --no-sync colab-monitor-cli --login
uv run --no-sync colab-monitor-cli --logout

# 抢占模式：轮询 H100 -> A100 -> G4，抢到后停止并桌面通知
uv run --no-sync colab-monitor-cli --targets H100,A100,G4 --mode grab --interval 300

# 纯探测模式：每 10 分钟探测一次余量并记录 CSV（有卡自动释放）
uv run --no-sync colab-monitor-cli --targets H100,A100,G4,V6E1,V5E1 --mode probe --interval 600 --timeout 90
```

---

## 项目结构

```text
colab-monitor/
├── .github/workflows/build-release.yml  # macOS / Windows / Linux 三端 CI 自动构建与发布
├── build.py                             # 跨平台 PyInstaller 打包脚本
├── pyproject.toml                       # 项目元数据与依赖定义
├── src/colab_monitor/
│   ├── app.py                           # pywebview 桌面窗口 + Web 双模式入口与自检
│   ├── cli.py                           # 跨平台终端监控 CLI
│   ├── colab_backend.py                 # 纯 Python Colab REST API 与 OAuth2 鉴权后端
│   ├── controller.py                    # 线程安全探测调度、孤儿实例防护、CSV 热力图聚合
│   ├── notify.py                        # macOS / Windows / Linux 系统桌面通知
│   ├── paths.py                         # 跨平台数据/配置目录与冻结资源路径解析
│   ├── server.py                        # 内置 ThreadingHTTPServer 与 REST API 路由
│   └── static/                          # 零外部 CDN 依赖的前端控制台 (HTML/CSS/JS)
├── tests/test_colab_monitor.py          # 单元测试与 HTTP 接口集成测试
├── dashboard_server.py                  # Web 模式兼容启动入口
└── monitor_colab.py                     # 独立轻量 CLI 监控脚本（兼容调用本地 colab CLI）
```

---

## 本地打包与 CI 构建

在任意目标系统（macOS / Windows / Linux）上运行单元测试与打包：

```bash
# 运行全部单元测试
uv run --no-sync python -B -m unittest discover -s tests -v

# 打包当前系统可执行程序至 dist/
uv run --no-sync python build.py
```

本仓库配置了 [build-release.yml](.github/workflows/build-release.yml)：每次推送到 `main`、提交 PR、手动触发 `workflow_dispatch` 或推送 `v*` 标签时，都会在 `macos-latest`、`windows-latest`、`ubuntu-latest` 上自动运行测试、打包并执行 `--smoke-test` 验证；推送 `v*` 标签时还会自动发布 GitHub Release。

---

## 隐私与安全说明

- **本地凭据安全**：Google OAuth2 刷新令牌仅保存在本机操作系统密钥服务（Keyring / 凭据管理器）中；无密钥服务的环境才会在用户配置目录保存权限受限的私密文件。
- **零遥测与零中转**：本软件不收集任何使用数据，除直接与 Google OAuth 及 `colab.research.google.com` 官方接口通信外，不会向任何第三方服务器发送请求。
- **数据目录**：历史探测记录默认保存在各系统标准应用数据目录的 `colab_availability.csv` 中（可用 `--log-file` 自定义）。

## 开源协议与免责声明

本项目基于 [Apache-2.0](LICENSE) 协议开源。工具仅供个人合法合规的 Google Colab 算力管理与可用性观测使用，请遵守 Google Colab 服务条款，并留意算力点余额与合理轮询频率。
