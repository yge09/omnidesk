# OmniDesk 全平台客户端打包与运行指南

本工程采用 **一套零外部 CDN 依赖的响应式前端 (`ui/`) + 多端原生壳**，已真实对接 `OmniDesk v2` 的 WebRTC / JPEG 视频流、键鼠触控、双向分片文件传输与远程终端协议，可构建 Windows、macOS、Linux、Android、iOS 五端客户端。

## 0. 推荐：GitHub Actions 全平台云端自动编译发布（零本地环境）

仓库已内置 [`.github/workflows/release-clients.yml`](../.github/workflows/release-clients.yml)，支持一键在云端自动编译 **Windows (`.exe`/`.msi`)**、**macOS Universal (`.dmg`)**、**Linux (`.AppImage`/`.deb`)** 与 **Android (`.apk`)** 并发布到 GitHub Releases：

- **方式 A（打 Tag 自动发版）**：
  ```bash
  git tag v2.2.0
  git push origin v2.2.0
  ```
- **方式 B（网页手动触发）**：打开 GitHub 仓库 → **Actions** → 选择 **Release Multi-Platform Clients** → 点击 **Run workflow**（留空 `release_tag` 仅生成 Actions Artifacts，填写如 `v2.2.0` 则同步发布到 Releases）。

> Android 默认使用调试签名以保证开箱可安装；如需正式签名发布，可在仓库 **Settings → Secrets → Actions** 中配置 `ANDROID_KEYSTORE_BASE64`、`ANDROID_KEYSTORE_PASSWORD`、`ANDROID_KEY_ALIAS`、`ANDROID_KEY_PASSWORD`。

## 1. 零编译原生桌面客户端（Windows / macOS / Linux 立即可用）

使用 `pywebview` 以系统原生 WebView 窗口启动，无需安装 Rust 或 Node.js：

```bash
cd desktop-pywebview
pip install -r requirements.txt
# 打开内置多设备管理面板（自动启动本地 127.0.0.1:18765 托管 ui/，持久化保存设备列表）
python3 desktop_client.py

# 或直接打开远程被控端 / 中继服务页面
python3 desktop_client.py --url http://192.168.1.10:8765
```

## 2. Tauri 2.0 独立安装包（Windows `.exe/.msi` · macOS `.dmg` · Linux `.AppImage`）

已内置完整应用图标（`src-tauri/icons/`）与 Tauri 2 权限配置（`src-tauri/capabilities/default.json`），需先安装 Rust 与 Node.js：

```bash
cd desktop-tauri
npm install
npm run tauri build
```

编译产物位于 `desktop-tauri/src-tauri/target/release/bundle/`，安装包体积约 8–15 MB。

## 3. Android (`.apk`) 与 iOS (`.ipa`) 原生 App（Capacitor）

已配置 `androidScheme: "http"` 与 `cleartext: true`，同时兼容局域网 `http://`/`ws://` 直连与公网 `https://`/`wss://` 中继：

```bash
cd mobile-capacitor
npm install
npx cap add android
npx cap add ios
npx cap sync
# Android Studio 打包 APK
npx cap open android
# Xcode 打包 IPA (需 macOS)
npx cap open ios
```

## 4. iOS / iPadOS / Android 免编译 PWA 安装

直接通过被控端或 VPS 中继（HTTPS）访问页面，或在任意 HTTPS 静态站点托管 `ui/` 目录，使用 Safari（iOS/iPadOS）或 Chrome（Android）打开后点击「添加到主屏幕」，即可全屏离线启动。
