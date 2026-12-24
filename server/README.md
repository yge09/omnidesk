# OmniDesk v2 — 跨平台远程访问软件（WebRTC 低延迟 + 双向文件传输）

OmniDesk v2 在轻量级架构基础上升级了 **WebRTC 低延迟视频流（H.264/VP8 + DataChannel 键鼠控制）** 与 **双向文件传输（远程目录浏览、分片上传与下载）**，支持 **Windows / macOS / Linux** 作为被控端，任意桌面或手机浏览器作为主控端。

## 核心升级亮点

1. **WebRTC 低延迟视频流（带自动回退）**
   - 被控端使用 `aiortc` + `PyAV` + `mss` 将屏幕画面编码为 WebRTC 视频流推送给浏览器，延迟与带宽占用显著优于逐帧 JPEG。
   - 同时建立 WebRTC `DataChannel` 传输高频鼠标移动与键盘事件。
   - 支持在顶部工具栏一键切换 **WebRTC 低延迟** / **JPEG 兼容模式**；若未安装 `aiortc` 或处于严格对称型 NAT 且未配置 TURN，会自动平滑回退到 JPEG 模式。
2. **双向文件传输面板**
   - 浏览器侧边抽屉直接浏览被控端文件目录（受 `--file-root` 根目录沙箱保护，防止越权遍历）。
   - 支持 **分片上传**（桌面/手机选文件或拖拽上传至远端当前目录，显示实时进度条，写入 `.part` 临时文件后原子重命名）。
   - 支持 **分片下载**（从远端拉取文件并在浏览器重组保存，同时兼容直连与 VPS 中继模式）。

---

## 快速开始

### 1. 安装被控端依赖（Windows / macOS / Linux）

需要 Python 3.10+：

```bash
pip install -r requirements-host.txt
```

> 若仅需先测试 JPEG + 文件传输（不编译/安装 `aiortc`），可改为安装 `pip install -r requirements-host-lite.txt`。
> **macOS 权限提示**：首次运行前，请在 **系统设置 → 隐私与安全性** 中为终端/Python 开启 **屏幕录制** 和 **辅助功能** 权限。

### 2. 模式 A：局域网 / Tailscale 直连启动（推荐）

```bash
python host_agent.py \
  --direct \
  --host 0.0.0.0 \
  --port 8765 \
  --password "YourStrongPassword" \
  --file-root "$HOME"
```

浏览器访问 `http://<被控端IP或Tailscale-IP>:8765`，输入密码后默认启用 **WebRTC 低延迟视频流**。

### 3. 模式 B：公网 VPS 中继部署

#### 3.1 启动中继服务器

```bash
docker compose up -d --build
```

Nginx / 宝塔面板反代配置见 `deploy/nginx-omnidesk.conf`。如果两端都处于严格企业内网/对称型 NAT，可在 `docker-compose.yml` 中取消注释 `coturn` 服务并在被控端传入 `--turn`。

#### 3.2 被控端接入中继

```bash
python host_agent.py \
  --relay wss://remote.example.com/ws/host \
  --device-id mac-mini \
  --password "YourStrongPassword" \
  --file-root "$HOME" \
  --stun stun:stun.l.google.com:19302
```

如需自定义 TURN 中继穿透：

```bash
python host_agent.py \
  --relay wss://remote.example.com/ws/host \
  --device-id mac-mini \
  --password "YourStrongPassword" \
  --turn "turn:turn.example.com:3478|username|credential"
```

---

## 目录结构

```text
omnidesk-v2/
├── host_agent.py               # 跨平台被控端（直连 & 中继、WebRTC 信令、文件传输、键鼠控制）
├── webrtc_engine.py            # aiortc + PyAV 屏幕视频轨与 DataChannel 引擎
├── file_manager.py             # 沙箱化目录浏览与分片上传/下载管理器
├── relay_server.py             # 多客户端精准路由中继服务端 + Web 静态托管
├── protocol.py                 # 协议常量、鉴权、限流、安全路径与 ICE 解析
├── web/
│   └── index.html              # WebRTC + JPEG 双模播放器 + 文件传输抽屉 UI
├── deploy/
│   └── nginx-omnidesk.conf     # Nginx / 宝塔 HTTPS + WebSocket 反代配置
├── tests/
│   └── test_omnidesk_v2.py     # 鉴权、安全路径、分片上传下载与 ICE 解析单元测试
├── Dockerfile
├── docker-compose.yml
├── requirements-host.txt       # 完整被控端依赖（含 WebRTC aiortc + av）
├── requirements-host-lite.txt  # 轻量被控端依赖（仅 JPEG + 文件传输）
├── requirements-relay.txt      # 中继服务端依赖
└── README.md
```
