# OmniDesk — 跨平台自托管远程访问软件（WebRTC · 文件传输 · 远程终端 · 全平台客户端）

OmniDesk 是一套轻量级、可自托管的跨平台远程桌面、远程终端与文件传输解决方案，支持 **Windows / macOS / Linux** 作为被控端，以及 **Windows / macOS / Linux / iOS / Android** 全平台主控端。

## 核心特性

- **双模低延迟视频流 + 智能省流**：优先使用 **WebRTC（H.264/VP8 编码偏好 + `DataChannel` 键鼠回传 + `RTCStats` 实时码率/路径监控）**；JPEG 模式支持**静态画面帧去重（静止时近零带宽与 CPU 占用）**、**RTT 自适应画质**及 **≥85 画质 4:4:4 文字锐化**。
- **高可靠输入与双向剪贴板**：支持 `event.code` 物理键码回退（中文输入法下组合键依然精准）、切窗/断连自动释放按键防卡键、只读观察模式、断线自动重连，以及**手动/自动双向剪贴板同步**。
- **完整沙箱化文件管理器**：支持远程目录浏览与搜索、新建文件夹、重命名、删除、**多文件队列流控上传**、非阻塞后台下载、`.part` 断连自动清理与 SHA-256 校验（`--file-root` 严格沙箱隔离）。
- **内置远程终端与主机诊断**：会话内直接执行远端 Shell 命令（支持 `cd` 状态保持与 `↑/↓` 历史记录，可用 `--disable-terminal` 关闭）；一键查看远端主机 CPU/负载/磁盘与链路状态，支持远端画面本地截屏。
- **公网中继安全加固**：支持 `--relay-token` 注册鉴权（带防爆破限流）、仅向已认证控制端转发画面、默认隐藏公开设备列表、Nginx 反代精准识别客户端真实 IP。
- **零外部 CDN 全平台客户端**：深色青绿风格，**完全离线可用**，支持设备列表 JSON 导入导出、同源服务端自动发现、实时小窗（PiP）监看，一套前端适配 **Web / PWA**、**PyWebView 桌面端**、**Tauri 2.0** 与 **Capacitor 移动端**。

## 仓库目录结构

```text
omnidesk/
├── server/                 # 被控端 (host_agent.py)、中继服务端 (relay_server.py)、Web UI、Docker & Nginx 配置
├── clients/                # 全平台客户端 (离线 Web/PWA、PyWebView、Tauri 2.0、Capacitor)
├── docs/                   # 完整部署与使用手册（含 macOS/Windows 开机自启与 VPS 中继配置）
├── push_to_github.sh       # macOS / Linux 一键推送到 GitHub 脚本
├── push_to_github.ps1      # Windows PowerShell 一键推送到 GitHub 脚本
├── .gitignore
├── LICENSE
└── README.md
```

## 快速开始

### 1. 启动被控端（局域网 / Tailscale 直连 — 零参数 UU 风格开箱即用）

```bash
cd server
pip install -r requirements-host.txt
# 仅使用 JPEG + 文件传输 + 终端（无需编译 aiortc/av）：
# pip install -r requirements-host-lite.txt

# 零参数直接启动：自动生成持久化 9 位设备 ID、高强度易读验证码、探测局域网/Tailscale IP 并输出一键连接口令
python3 host_agent.py
```

你也可以手动指定密码（`--password "..."`）或使用一次性临时验证码（`--temp-password`）。启动后，本机打开客户端的「**远程协助**」页签即可像网易 UU 远程一样实时查看本机设备 ID、刷新验证码、一键暂停/恢复被控以及复制连接口令。

### 2. 部署公网 VPS 中继

```bash
cd server
OMNIDESK_RELAY_TOKEN="替换为你的随机强密钥" docker compose up -d --build
```

被控端接入中继：

```bash
python3 host_agent.py \
  --relay wss://remote.example.com/ws/host \
  --relay-token "替换为你的随机强密钥" \
  --device-id my-pc \
  --password "YourStrongPassword" \
  --file-root "$HOME"
```

Nginx / 宝塔反代配置、Coturn TURN 穿透及多端打包详情请查阅 [`docs/部署与使用手册.md`](docs/部署与使用手册.md) 与 [`clients/BUILD_ALL_PLATFORMS.md`](clients/BUILD_ALL_PLATFORMS.md)。

### 3. 全平台客户端自动打包发布（GitHub Actions）

推送版本标签即可自动编译 **Windows / macOS (Universal) / Linux** Tauri 安装包与 **Android APK** 并发布到 **Releases**：

```bash
git tag v2.2.0
git push origin v2.2.0
```

也可以在仓库的 **Actions → Release Multi-Platform Clients → Run workflow** 中手动触发编译。
