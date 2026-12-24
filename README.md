# OmniDesk v3.0 — 跨平台自托管远程访问软件（4K 144Hz · 全功能 UU 风格远程控制）

OmniDesk 是一套轻量级、可自托管的跨平台远程桌面、远程终端、端口映射与文件传输解决方案，支持 **Windows / macOS / Linux** 作为被控端，以及 **Windows / macOS / Linux / iOS / Android** 全平台主控端。

## 核心特性（v3.0 对标网易 UU 远程全功能）

- **4K 144Hz 超高刷与可选画质档位**：内置 5 档画质预设（`720p·30Hz 省流` / `1080p·60Hz 均衡` / `2K·60Hz 超清` / `4K·60Hz 原画` / **`4K·144Hz 超高刷`**）及自定义帧率/分辨率/码率；突破 `aiortc` 默认 30 FPS 限制（真实 90kHz RTP 时钟 + SDP 高码率注入），Windows 安装 `dxcam` 自动启用 DXGI 极速采集；JPEG 模式支持静态帧去重、RTT 自适应画质与 `4:4:4` 文字锐化。
- **UU 风格零参数远程协助**：无参数启动 `python3 server/host_agent.py` 自动生成持久化 9 位设备 ID、高强度易读验证码、探测局域网/Tailscale IP 并生成 `omnidesk://` 一键连接口令；客户端「远程协助」页签支持实时查看、刷新验证码、暂停/恢复被控。
- **远端音频同步 + 隐私保护 + 远程电源 & WOL 开机**：支持 WebRTC 立体声系统音频同步（可选 `sounddevice`）；支持断开自动锁屏、远程静音被控端、锁屏/休眠/重启/关机、以及 **WOL（Wake-on-LAN）** 局域网/在线节点代唤醒开机。
- **TCP 端口映射（内网穿透）**：复用加密通道将远端内网端口（SSH/Web/数据库）映射到本地端口（[clients/tunnel_cli.py](clients/tunnel_cli.py) + 会话内端口探活工具）。
- **移动端触控板 + 虚拟游戏键位 + 实体手柄**：支持手机/平板触控板相对光标模式、悬浮 WASD/宏键位层，以及浏览器 `Gamepad API` 蓝牙/USB 手柄键鼠映射。
- **云端设备多端同步**：自建中继支持持久化设备注册表，多端输入中继地址与 Token 一键同步全部在线/离线设备。
- **完整文件管理（断点续传 + 免内存流式下载）**：支持目录浏览筛选、新建/改名/删除、多文件队列断点续传上传、直连免内存 HTTP 流式大文件下载（支持多 GB）与 SHA-256 校验。
- **多屏全景 + 画面缩放平移 + 本地录屏 + 协助聊天与白板标注**：支持多显示器拼接全景、100%–300% 画面缩放、一键 `.webm` 录屏、本地 PNG 截屏、实时协助聊天与透明白板红框标注。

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
