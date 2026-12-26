#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs;
#[cfg(target_os = "macos")]
use std::collections::hash_map::RandomState;
#[cfg(target_os = "macos")]
use std::hash::{BuildHasher, Hasher};
#[cfg(target_os = "macos")]
use std::io::Read;
use std::io::Write;
#[cfg(target_os = "macos")]
use std::net::TcpListener;
use std::net::{SocketAddr, TcpStream};
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, State, WindowEvent};

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x08000000;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
struct HostSettings {
    auto_start: bool,
    mode: String,
    relay_url: String,
    relay_token: String,
    port: u16,
    minimize_to_tray: bool,
}

impl Default for HostSettings {
    fn default() -> Self {
        Self {
            auto_start: true,
            mode: "direct".to_string(),
            relay_url: String::new(),
            relay_token: String::new(),
            port: 8765,
            minimize_to_tray: true,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
struct BundledHostStatus {
    supported: bool,
    binary_found: bool,
    running: bool,
    port_listening: bool,
    external_running: bool,
    auto_start: bool,
    mode: String,
    relay_url: String,
    relay_token_set: bool,
    port: u16,
    last_error: String,
}

struct HostRuntime {
    child: Option<Child>,
    settings: HostSettings,
    binary_found: bool,
    external_running: bool,
    last_error: String,
}

struct HostManager {
    inner: Mutex<HostRuntime>,
}

impl HostManager {
    fn new(settings: HostSettings) -> Self {
        Self {
            inner: Mutex::new(HostRuntime {
                child: None,
                settings,
                binary_found: false,
                external_running: false,
                last_error: String::new(),
            }),
        }
    }
}

fn config_file_path(app: &AppHandle) -> PathBuf {
    if let Ok(home) = app.path().home_dir() {
        return home.join(".omnidesk").join("desktop_host_settings.json");
    }
    if let Ok(cfg) = app.path().app_config_dir() {
        return cfg.join("desktop_host_settings.json");
    }
    PathBuf::from("desktop_host_settings.json")
}

fn load_settings(app: &AppHandle) -> HostSettings {
    let path = config_file_path(app);
    if let Ok(raw) = fs::read_to_string(&path) {
        if let Ok(mut parsed) = serde_json::from_str::<HostSettings>(&raw) {
            if parsed.port == 0 {
                parsed.port = 8765;
            }
            if parsed.mode != "relay" {
                parsed.mode = "direct".to_string();
            }
            return parsed;
        }
    }
    HostSettings::default()
}

fn save_settings(app: &AppHandle, settings: &HostSettings) {
    let path = config_file_path(app);
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(json) = serde_json::to_string_pretty(settings) {
        let _ = fs::write(&path, json);
    }
}

fn is_loopback_port_open(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    TcpStream::connect_timeout(&addr, Duration::from_millis(200)).is_ok()
}

fn normalize_relay_ws_url(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return String::new();
    }
    let mut base = if let Some(rest) = trimmed.strip_prefix("https://") {
        format!("wss://{}", rest)
    } else if let Some(rest) = trimmed.strip_prefix("http://") {
        format!("ws://{}", rest)
    } else if trimmed.starts_with("wss://") || trimmed.starts_with("ws://") {
        trimmed.to_string()
    } else if trimmed.contains(':') {
        format!("ws://{}", trimmed)
    } else {
        format!("wss://{}", trimmed)
    };

    if !base.ends_with("/ws/host") {
        if let Some(prefix) = base.strip_suffix("/ws/client") {
            base = format!("{}/ws/host", prefix);
        } else {
            base.push_str("/ws/host");
        }
    }
    base
}

fn find_host_executable(app: &AppHandle) -> Option<(PathBuf, Vec<String>)> {
    let bin_name = if cfg!(target_os = "windows") {
        "omnidesk-host.exe"
    } else {
        "omnidesk-host"
    };

    if let Ok(res_dir) = app.path().resource_dir() {
        let candidates = [
            res_dir.join("binaries").join(bin_name),
            res_dir.join(bin_name),
        ];
        for cand in candidates {
            if cand.is_file() {
                return Some((cand, Vec::new()));
            }
        }
    }

    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let candidates = [dir.join("binaries").join(bin_name), dir.join(bin_name)];
            for cand in candidates {
                if cand.is_file() {
                    return Some((cand, Vec::new()));
                }
            }
        }
    }

    // Development fallback: locate server/host_agent.py from workspace
    if let Ok(cwd) = std::env::current_dir() {
        let dev_scripts = [
            cwd.join("server").join("host_agent.py"),
            cwd.join("..").join("server").join("host_agent.py"),
            cwd.join("..").join("..").join("server").join("host_agent.py"),
            cwd.join("..").join("..").join("..").join("server").join("host_agent.py"),
        ];
        for script in dev_scripts {
            if script.is_file() {
                let py = if cfg!(target_os = "windows") {
                    "python"
                } else {
                    "python3"
                };
                return Some((PathBuf::from(py), vec![script.to_string_lossy().to_string()]));
            }
        }
    }

    None
}

fn request_local_host_shutdown(port: u16) {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(250)) {
        let _ = stream.set_write_timeout(Some(Duration::from_millis(250)));
        let req = format!(
            "POST /api/local-shutdown HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            port
        );
        let _ = stream.write_all(req.as_bytes());
        let _ = stream.flush();
    }
}

fn stop_child_locked(rt: &mut HostRuntime) {
    // Gracefully shut down PyInstaller worker grandchild via loopback API first
    request_local_host_shutdown(rt.settings.port);
    if let Some(mut child) = rt.child.take() {
        #[cfg(target_os = "windows")]
        {
            let mut tk = Command::new("taskkill");
            tk.args(["/F", "/T", "/PID", &child.id().to_string()])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .creation_flags(CREATE_NO_WINDOW);
            let _ = tk.status();
        }
        let _ = child.kill();
        let _ = child.wait();
    }
    rt.external_running = false;
}

fn refresh_child_state_locked(rt: &mut HostRuntime) -> bool {
    if let Some(child) = rt.child.as_mut() {
        match child.try_wait() {
            Ok(None) => return true,
            Ok(Some(status)) => {
                rt.child = None;
                if !status.success() {
                    rt.last_error = format!("内置被控端意外退出 ({})", status);
                }
                return false;
            }
            Err(_) => {
                rt.child = None;
                return false;
            }
        }
    }
    false
}

fn build_status_locked(rt: &mut HostRuntime) -> BundledHostStatus {
    let running = refresh_child_state_locked(rt);
    let port_listening = is_loopback_port_open(rt.settings.port);
    if !running && port_listening {
        rt.external_running = true;
    } else if running {
        rt.external_running = false;
    }
    BundledHostStatus {
        supported: true,
        binary_found: rt.binary_found,
        running,
        port_listening,
        external_running: rt.external_running,
        auto_start: rt.settings.auto_start,
        mode: rt.settings.mode.clone(),
        relay_url: rt.settings.relay_url.clone(),
        relay_token_set: !rt.settings.relay_token.trim().is_empty(),
        port: rt.settings.port,
        last_error: rt.last_error.clone(),
    }
}

fn spawn_host_locked(app: &AppHandle, rt: &mut HostRuntime, force_restart: bool) {
    if force_restart {
        stop_child_locked(rt);
        thread::sleep(Duration::from_millis(300));
    } else if refresh_child_state_locked(rt) {
        return;
    } else if is_loopback_port_open(rt.settings.port) {
        rt.external_running = true;
        rt.last_error.clear();
        return;
    }

    let Some((program, prefix_args)) = find_host_executable(app) else {
        rt.binary_found = false;
        rt.last_error = "未找到内置被控端程序 (omnidesk-host)".to_string();
        return;
    };
    rt.binary_found = true;

    let mut cmd = Command::new(&program);
    for arg in prefix_args {
        cmd.arg(arg);
    }

    if rt.settings.mode == "relay" {
        let ws_url = normalize_relay_ws_url(&rt.settings.relay_url);
        if ws_url.is_empty() {
            rt.last_error = "中继模式需要填写中继服务器地址".to_string();
            return;
        }
        cmd.arg("--relay").arg(ws_url);
        if !rt.settings.relay_token.trim().is_empty() {
            cmd.env("OMNIDESK_RELAY_TOKEN", rt.settings.relay_token.trim());
        }
    } else {
        cmd.arg("--direct");
    }

    cmd.arg("--port").arg(rt.settings.port.to_string());
    cmd.stdin(Stdio::null());

    // Log bundled host output to ~/.omnidesk/host_agent.log for easy troubleshooting
    let log_path = config_file_path(app)
        .parent()
        .map(|p| p.join("host_agent.log"))
        .unwrap_or_else(|| PathBuf::from("host_agent.log"));
    if let Some(parent) = log_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(log_file) = fs::File::create(&log_path) {
        if let Ok(log_err) = log_file.try_clone() {
            cmd.stdout(Stdio::from(log_file))
                .stderr(Stdio::from(log_err));
        } else {
            cmd.stdout(Stdio::null()).stderr(Stdio::null());
        }
    } else {
        cmd.stdout(Stdio::null()).stderr(Stdio::null());
    }

    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    match cmd.spawn() {
        Ok(child) => {
            rt.child = Some(child);
            rt.external_running = false;
            rt.last_error.clear();
        }
        Err(err) => {
            rt.last_error = format!("启动内置被控端失败: {}", err);
        }
    }
}

#[tauri::command]
fn get_bundled_host_status(app: AppHandle, state: State<'_, HostManager>) -> BundledHostStatus {
    let mut rt = state.inner.lock().unwrap();
    if find_host_executable(&app).is_some() {
        rt.binary_found = true;
    }
    build_status_locked(&mut rt)
}

#[tauri::command]
fn configure_bundled_host(
    app: AppHandle,
    state: State<'_, HostManager>,
    mode: String,
    relay_url: String,
    relay_token: String,
    port: u16,
    auto_start: bool,
) -> BundledHostStatus {
    let mut rt = state.inner.lock().unwrap();
    let clean_mode = if mode.trim().eq_ignore_ascii_case("relay") {
        "relay".to_string()
    } else {
        "direct".to_string()
    };
    let clean_port = if port == 0 { 8765 } else { port };
    let clean_url = relay_url.trim().to_string();
    let final_token = if relay_token.is_empty() && clean_url == rt.settings.relay_url {
        rt.settings.relay_token.clone()
    } else {
        relay_token.trim().to_string()
    };

    let keep_tray = rt.settings.minimize_to_tray;
    rt.settings = HostSettings {
        auto_start,
        mode: clean_mode,
        relay_url: clean_url,
        relay_token: final_token,
        port: clean_port,
        minimize_to_tray: keep_tray,
    };
    save_settings(&app, &rt.settings);
    spawn_host_locked(&app, &mut rt, true);
    build_status_locked(&mut rt)
}

#[derive(Debug, Clone, Serialize)]
struct ProxyHttpResponse {
    status: u16,
    body: String,
}

fn normalize_relay_http_base(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return String::new();
    }
    let mut base = if let Some(rest) = trimmed.strip_prefix("wss://") {
        format!("https://{}", rest)
    } else if let Some(rest) = trimmed.strip_prefix("ws://") {
        format!("http://{}", rest)
    } else if trimmed.starts_with("https://") || trimmed.starts_with("http://") {
        trimmed.to_string()
    } else if trimmed.contains(':') {
        format!("http://{}", trimmed)
    } else {
        format!("https://{}", trimmed)
    };
    for suffix in ["/ws/host", "/ws/client", "/api/devices"] {
        if let Some(prefix) = base.strip_suffix(suffix) {
            base = prefix.to_string();
        }
    }
    base.trim_end_matches('/').to_string()
}

#[tauri::command]
fn proxy_relay_devices(relay_url: String, relay_token: String) -> Result<ProxyHttpResponse, String> {
    let base = normalize_relay_http_base(&relay_url);
    if base.is_empty() {
        return Err("中继服务器地址为空".to_string());
    }
    let target = format!("{}/api/devices", base);
    let curl_bin = if cfg!(target_os = "windows") {
        "curl.exe"
    } else {
        "curl"
    };
    let mut cmd = Command::new(curl_bin);
    cmd.arg("-sS")
        .arg("--max-time")
        .arg("8")
        .arg("-w")
        .arg("\n%{http_code}");
    let tok = relay_token.trim();
    if !tok.is_empty() {
        cmd.arg("-H").arg(format!("X-Relay-Token: {}", tok));
    }
    cmd.arg(&target);
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let output = cmd
        .output()
        .map_err(|e| format!("无法调用系统 curl ({}): {}", curl_bin, e))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            format!("无法连接到中继服务器 {}", target)
        } else {
            stderr
        });
    }
    let raw = String::from_utf8_lossy(&output.stdout).to_string();
    let (body_part, code_part) = raw.rsplit_once('\n').unwrap_or((&raw, "200"));
    let status = code_part.trim().parse::<u16>().unwrap_or(0);
    Ok(ProxyHttpResponse {
        status,
        body: body_part.to_string(),
    })
}

const GITHUB_REPO: &str = "yge09/omnidesk";
const RELEASES_PAGE_URL: &str = "https://github.com/yge09/omnidesk/releases";

#[derive(Debug, Clone, Serialize)]
struct AppMeta {
    version: String,
    os: String,
    arch: String,
    repo: String,
    releases_url: String,
}

#[derive(Debug, Clone, Serialize)]
struct UpdateCheckResult {
    current_version: String,
    latest_version: String,
    has_update: bool,
    release_url: String,
    release_notes: String,
    asset_name: String,
    download_url: String,
    asset_size: u64,
    os: String,
    arch: String,
}

#[derive(Debug, Clone, Serialize)]
struct DownloadUpdateResult {
    saved_path: String,
    opened: bool,
}

fn parse_semver(raw: &str) -> (u32, u32, u32) {
    let cleaned = raw.trim().trim_start_matches('v').trim_start_matches('V');
    let main_part = cleaned.split('-').next().unwrap_or(cleaned);
    let mut parts = main_part.split('.');
    let major = parts.next().and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
    let minor = parts.next().and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
    let patch = parts.next().and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
    (major, minor, patch)
}

fn is_newer_version(latest: &str, current: &str) -> bool {
    parse_semver(latest) > parse_semver(current)
}

fn preferred_asset_names(os: &str, arch: &str) -> Vec<&'static str> {
    match (os, arch) {
        ("macos", "aarch64") => vec![
            "OmniDesk-macos-arm64.dmg",
            "OmniDesk-macos-universal.dmg",
            "OmniDesk-macos-x64.dmg",
        ],
        ("macos", _) => vec![
            "OmniDesk-macos-x64.dmg",
            "OmniDesk-macos-universal.dmg",
        ],
        ("windows", _) => vec![
            "OmniDesk-windows-x64-setup.exe",
            "OmniDesk-windows-x64.msi",
        ],
        ("linux", _) => vec![
            "OmniDesk-linux-x64.AppImage",
            "OmniDesk-linux-x64.deb",
        ],
        _ => Vec::new(),
    }
}

fn pick_matching_asset(assets: &[serde_json::Value], os: &str, arch: &str) -> (String, String, u64) {
    let prefs = preferred_asset_names(os, arch);
    for wanted in prefs {
        for item in assets {
            let name = item.get("name").and_then(|v| v.as_str()).unwrap_or("");
            if name.eq_ignore_ascii_case(wanted) {
                let url = item
                    .get("browser_download_url")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let size = item.get("size").and_then(|v| v.as_u64()).unwrap_or(0);
                if !url.is_empty() {
                    return (name.to_string(), url, size);
                }
            }
        }
    }
    (String::new(), String::new(), 0)
}

fn open_path_or_url_os(target: &str) -> bool {
    #[cfg(target_os = "macos")]
    {
        return Command::new("open").arg(target).spawn().is_ok();
    }
    #[cfg(target_os = "windows")]
    {
        let mut cmd = Command::new("cmd");
        cmd.args(["/C", "start", "", target])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        return cmd.spawn().is_ok();
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        return Command::new("xdg-open").arg(target).spawn().is_ok();
    }
}

#[tauri::command]
fn get_app_meta() -> AppMeta {
    AppMeta {
        version: env!("CARGO_PKG_VERSION").to_string(),
        os: std::env::consts::OS.to_string(),
        arch: std::env::consts::ARCH.to_string(),
        repo: GITHUB_REPO.to_string(),
        releases_url: RELEASES_PAGE_URL.to_string(),
    }
}

fn check_for_updates_sync() -> Result<UpdateCheckResult, String> {
    let current = env!("CARGO_PKG_VERSION").to_string();
    let os = std::env::consts::OS.to_string();
    let arch = std::env::consts::ARCH.to_string();
    let api_url = format!("https://api.github.com/repos/{}/releases/latest", GITHUB_REPO);
    let curl_bin = if cfg!(target_os = "windows") {
        "curl.exe"
    } else {
        "curl"
    };

    let mut cmd = Command::new(curl_bin);
    cmd.args([
        "-fsSL",
        "--max-time",
        "12",
        "-H",
        "Accept: application/vnd.github+json",
        "-H",
        "User-Agent: OmniDesk-Updater",
        &api_url,
    ]);
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let output = cmd
        .output()
        .map_err(|e| format!("无法调用系统网络工具检查更新: {}", e))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            "连接 GitHub Releases 失败，请稍后重试或手动前往 Releases 页面".to_string()
        } else {
            format!("检查更新失败: {}", stderr)
        });
    }

    let parsed: serde_json::Value = serde_json::from_slice(&output.stdout)
        .map_err(|e| format!("解析更新信息失败: {}", e))?;
    let tag = parsed
        .get("tag_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if tag.is_empty() {
        return Err("未在 GitHub Releases 找到已发布版本".to_string());
    }
    let latest_clean = tag.trim_start_matches('v').trim_start_matches('V').to_string();
    let release_url = parsed
        .get("html_url")
        .and_then(|v| v.as_str())
        .unwrap_or(RELEASES_PAGE_URL)
        .to_string();
    let release_notes = parsed
        .get("body")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let assets = parsed
        .get("assets")
        .and_then(|v| v.as_array())
        .map(|a| a.as_slice())
        .unwrap_or(&[]);
    let (asset_name, download_url, asset_size) = pick_matching_asset(assets, &os, &arch);

    Ok(UpdateCheckResult {
        has_update: is_newer_version(&latest_clean, &current),
        current_version: current,
        latest_version: latest_clean,
        release_url,
        release_notes,
        asset_name,
        download_url,
        asset_size,
        os,
        arch,
    })
}

#[tauri::command]
async fn check_for_updates() -> Result<UpdateCheckResult, String> {
    tauri::async_runtime::spawn_blocking(check_for_updates_sync)
        .await
        .map_err(|e| format!("检查更新任务异常: {}", e))?
}

fn download_and_open_update_sync(
    app: &AppHandle,
    download_url: String,
    asset_name: String,
) -> Result<DownloadUpdateResult, String> {
    let url = download_url.trim().to_string();
    let allowed_prefix = format!("https://github.com/{}/releases/download/", GITHUB_REPO);
    if !url.starts_with(&allowed_prefix) {
        return Err("仅允许从官方 GitHub Releases 下载安装包".to_string());
    }

    let safe_name: String = asset_name
        .trim()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'))
        .collect();
    if safe_name.is_empty() || safe_name.contains("..") {
        return Err("安装包文件名无效".to_string());
    }

    let downloads_dir = app
        .path()
        .download_dir()
        .or_else(|_| app.path().home_dir().map(|h| h.join("Downloads")))
        .unwrap_or_else(|_| std::env::temp_dir());

    let _ = fs::create_dir_all(&downloads_dir);
    let dest = downloads_dir.join(&safe_name);
    let dest_str = dest.to_string_lossy().to_string();
    let curl_bin = if cfg!(target_os = "windows") {
        "curl.exe"
    } else {
        "curl"
    };

    let mut cmd = Command::new(curl_bin);
    cmd.args([
        "-fSL",
        "--max-time",
        "300",
        "-o",
        &dest_str,
        &url,
    ]);
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let output = cmd
        .output()
        .map_err(|e| format!("无法启动下载器: {}", e))?;
    if !output.status.success() {
        let _ = fs::remove_file(&dest);
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            "下载安装包失败，请改用浏览器手动下载".to_string()
        } else {
            format!("下载安装包失败: {}", stderr)
        });
    }

    let opened = if cfg!(target_os = "linux") {
        open_path_or_url_os(&downloads_dir.to_string_lossy())
    } else {
        open_path_or_url_os(&dest_str)
    };

    Ok(DownloadUpdateResult {
        saved_path: dest_str,
        opened,
    })
}

#[tauri::command]
async fn download_and_open_update(
    app: AppHandle,
    download_url: String,
    asset_name: String,
) -> Result<DownloadUpdateResult, String> {
    tauri::async_runtime::spawn_blocking(move || {
        download_and_open_update_sync(&app, download_url, asset_name)
    })
    .await
    .map_err(|e| format!("下载更新任务异常: {}", e))?
}

#[tauri::command]
fn open_external_url(url: String) -> Result<bool, String> {
    let trimmed = url.trim();
    if !trimmed.starts_with("https://github.com/yge09/omnidesk") {
        return Err("仅允许打开官方项目地址".to_string());
    }
    Ok(open_path_or_url_os(trimmed))
}

#[derive(Debug, Clone, Serialize)]
struct DesktopPrefs {
    launch_at_login: bool,
    minimize_to_tray: bool,
}

#[cfg(target_os = "macos")]
fn launch_agent_path(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .home_dir()
        .ok()
        .map(|h| h.join("Library").join("LaunchAgents").join("com.omnidesk.client.plist"))
}

fn is_launch_at_login_enabled(app: &AppHandle) -> bool {
    #[cfg(target_os = "macos")]
    {
        return launch_agent_path(app).map(|p| p.is_file()).unwrap_or(false);
    }
    #[cfg(target_os = "windows")]
    {
        let _ = app;
        let mut cmd = Command::new("reg");
        cmd.args([
            "query",
            r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run",
            "/v",
            "OmniDesk",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW);
        return cmd.status().map(|s| s.success()).unwrap_or(false);
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        return app
            .path()
            .home_dir()
            .ok()
            .map(|h| h.join(".config").join("autostart").join("omnidesk.desktop").is_file())
            .unwrap_or(false);
    }
}

fn apply_launch_at_login(app: &AppHandle, enabled: bool) -> Result<(), String> {
    let exe_path = std::env::current_exe().map_err(|e| format!("无法获取程序路径: {}", e))?;
    let exe_str = exe_path.to_string_lossy().to_string();

    #[cfg(target_os = "macos")]
    {
        let plist_path = launch_agent_path(app).ok_or_else(|| "无法定位 LaunchAgents 目录".to_string())?;
        if !enabled {
            if plist_path.exists() {
                fs::remove_file(&plist_path).map_err(|e| format!("移除开机自启失败: {}", e))?;
            }
            return Ok(());
        }
        if let Some(parent) = plist_path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let target_exe = if PathBuf::from("/Applications/OmniDesk.app/Contents/MacOS/omnidesk-uu-desktop").is_file() {
            "/Applications/OmniDesk.app/Contents/MacOS/omnidesk-uu-desktop".to_string()
        } else {
            exe_str
        };
        let plist = format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n\
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n\
<plist version=\"1.0\">\n<dict>\n\
  <key>Label</key><string>com.omnidesk.client</string>\n\
  <key>ProgramArguments</key><array><string>{}</string></array>\n\
  <key>RunAtLoad</key><true/>\n\
  <key>KeepAlive</key><false/>\n\
</dict>\n</plist>\n",
            target_exe
        );
        fs::write(&plist_path, plist).map_err(|e| format!("写入开机自启配置失败: {}", e))?;
        return Ok(());
    }

    #[cfg(target_os = "windows")]
    {
        let _ = app;
        let mut cmd = Command::new("reg");
        if enabled {
            let quoted = format!("\"{}\"", exe_str);
            cmd.args([
                "add",
                r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run",
                "/v",
                "OmniDesk",
                "/t",
                "REG_SZ",
                "/d",
                &quoted,
                "/f",
            ]);
        } else {
            cmd.args([
                "delete",
                r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run",
                "/v",
                "OmniDesk",
                "/f",
            ]);
        }
        cmd.stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        let status = cmd.status().map_err(|e| format!("修改开机启动项失败: {}", e))?;
        if enabled && !status.success() {
            return Err("写入 Windows 开机自启注册表失败".to_string());
        }
        return Ok(());
    }

    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        let home = app.path().home_dir().map_err(|e| format!("无法获取主目录: {}", e))?;
        let desktop_file = home.join(".config").join("autostart").join("omnidesk.desktop");
        if !enabled {
            if desktop_file.exists() {
                fs::remove_file(&desktop_file).map_err(|e| format!("移除开机自启失败: {}", e))?;
            }
            return Ok(());
        }
        if let Some(parent) = desktop_file.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let body = format!(
            "[Desktop Entry]\nType=Application\nName=OmniDesk\nExec={}\nX-GNOME-Autostart-enabled=true\n",
            exe_str
        );
        fs::write(&desktop_file, body).map_err(|e| format!("写入自启文件失败: {}", e))?;
        return Ok(());
    }
}

#[tauri::command]
fn get_desktop_prefs(app: AppHandle, state: State<'_, HostManager>) -> DesktopPrefs {
    let rt = state.inner.lock().unwrap();
    DesktopPrefs {
        launch_at_login: is_launch_at_login_enabled(&app),
        minimize_to_tray: rt.settings.minimize_to_tray,
    }
}

#[tauri::command]
fn set_desktop_prefs(
    app: AppHandle,
    state: State<'_, HostManager>,
    launch_at_login: bool,
    minimize_to_tray: bool,
) -> Result<DesktopPrefs, String> {
    apply_launch_at_login(&app, launch_at_login)?;
    let mut rt = state.inner.lock().unwrap();
    rt.settings.minimize_to_tray = minimize_to_tray;
    save_settings(&app, &rt.settings);
    Ok(DesktopPrefs {
        launch_at_login: is_launch_at_login_enabled(&app),
        minimize_to_tray: rt.settings.minimize_to_tray,
    })
}

#[tauri::command]
fn quit_app(app: AppHandle) {
    if let Some(state) = app.try_state::<HostManager>() {
        if let Ok(mut rt) = state.inner.lock() {
            stop_child_locked(&mut rt);
        }
    }
    app.exit(0);
}

#[cfg(target_os = "macos")]
const EMBEDDED_INDEX_HTML: &[u8] = include_bytes!("../../../ui/index.html");
#[cfg(target_os = "macos")]
const EMBEDDED_ICON_SVG: &[u8] = include_bytes!("../../../ui/icon.svg");
#[cfg(target_os = "macos")]
const EMBEDDED_MANIFEST_JSON: &[u8] = include_bytes!("../../../ui/manifest.json");
#[cfg(target_os = "macos")]
const EMBEDDED_SW_JS: &[u8] = include_bytes!("../../../ui/sw.js");

#[cfg(target_os = "macos")]
fn generate_ipc_token() -> String {
    let mut h1 = RandomState::new().build_hasher();
    h1.write_u32(std::process::id());
    let mut h2 = RandomState::new().build_hasher();
    h2.write_u64(h1.finish() ^ 0x9E37_79B9_7F4A_7C15);
    format!("{:016x}{:016x}", h1.finish(), h2.finish())
}

#[cfg(target_os = "macos")]
fn read_http_request(stream: &mut TcpStream) -> Option<(String, String, String, Vec<u8>)> {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buf = Vec::with_capacity(2048);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        let n = stream.read(&mut tmp).ok()?;
        if n == 0 {
            return None;
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
        if buf.len() > 32 * 1024 {
            return None;
        }
    };
    let head_str = String::from_utf8_lossy(&buf[..header_end]).to_string();
    let mut lines = head_str.lines();
    let first = lines.next()?;
    let mut parts = first.split_whitespace();
    let method = parts.next()?.to_string();
    let raw_path = parts.next()?.to_string();
    let path = raw_path.split('?').next().unwrap_or("/").to_string();

    let mut content_len: usize = 0;
    let mut token_hdr = String::new();
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            let kl = k.trim().to_ascii_lowercase();
            if kl == "content-length" {
                content_len = v.trim().parse::<usize>().unwrap_or(0).min(64 * 1024);
            } else if kl == "x-omnidesk-ipc-token" {
                token_hdr = v.trim().to_string();
            }
        }
    }

    let mut body = buf[header_end..].to_vec();
    while body.len() < content_len {
        let remaining = content_len - body.len();
        let take = remaining.min(tmp.len());
        let n = stream.read(&mut tmp[..take]).ok()?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&tmp[..n]);
    }
    body.truncate(content_len);
    Some((method, path, token_hdr, body))
}

#[cfg(target_os = "macos")]
fn dispatch_macos_ipc(app: &AppHandle, cmd: &str, args: &serde_json::Value) -> Result<serde_json::Value, String> {
    let get_str = |k: &str| -> String {
        args.get(k)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };
    let get_bool = |k: &str, def: bool| -> bool {
        args.get(k).and_then(|v| v.as_bool()).unwrap_or(def)
    };
    let get_u16 = |k: &str, def: u16| -> u16 {
        args.get(k)
            .and_then(|v| v.as_u64())
            .and_then(|n| u16::try_from(n).ok())
            .unwrap_or(def)
    };

    match cmd {
        "get_bundled_host_status" => {
            let state = app.state::<HostManager>();
            let res = get_bundled_host_status(app.clone(), state);
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "configure_bundled_host" => {
            let state = app.state::<HostManager>();
            let res = configure_bundled_host(
                app.clone(),
                state,
                get_str("mode"),
                get_str("relayUrl"),
                get_str("relayToken"),
                get_u16("port", 8765),
                get_bool("autoStart", true),
            );
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "stop_bundled_host" => {
            let state = app.state::<HostManager>();
            let res = stop_bundled_host(state);
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "proxy_relay_devices" => {
            let res = proxy_relay_devices(get_str("relayUrl"), get_str("relayToken"))?;
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "get_app_meta" => {
            let res = get_app_meta();
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "check_for_updates" => {
            let res = check_for_updates_sync()?;
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "download_and_open_update" => {
            let res = download_and_open_update_sync(app, get_str("downloadUrl"), get_str("assetName"))?;
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "open_external_url" => {
            let res = open_external_url(get_str("url"))?;
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "get_desktop_prefs" => {
            let state = app.state::<HostManager>();
            let res = get_desktop_prefs(app.clone(), state);
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "set_desktop_prefs" => {
            let state = app.state::<HostManager>();
            let res = set_desktop_prefs(
                app.clone(),
                state,
                get_bool("launchAtLogin", false),
                get_bool("minimizeToTray", true),
            )?;
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "quit_app" => {
            let handle = app.clone();
            thread::spawn(move || {
                thread::sleep(Duration::from_millis(120));
                quit_app(handle);
            });
            Ok(serde_json::Value::Null)
        }
        _ => Err(format!("未知桌面命令: {}", cmd)),
    }
}

/// Serve UI over http://127.0.0.1 on macOS so WKWebView treats the origin as a Secure Context
/// and natively enables WebRTC (RTCPeerConnection) + plain ws:// / http:// connections,
/// with a token-authenticated /_omnidesk_ipc loopback bridge bypassing Tauri v2 remote ACL blocks!
#[cfg(target_os = "macos")]
fn start_macos_loopback_ui_server(app: AppHandle) -> Option<u16> {
    let listener = TcpListener::bind(("127.0.0.1", 18766))
        .or_else(|_| TcpListener::bind(("127.0.0.1", 0)))
        .ok()?;
    let port = listener.local_addr().ok()?.port();
    let ipc_token = generate_ipc_token();
    let html_with_token: Vec<u8> = {
        let html_str = String::from_utf8_lossy(EMBEDDED_INDEX_HTML);
        let meta = format!(
            "<meta name=\"omnidesk-ipc-token\" content=\"{}\" /></head>",
            ipc_token
        );
        html_str.replacen("</head>", &meta, 1).into_bytes()
    };

    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let app_clone = app.clone();
            let token_clone = ipc_token.clone();
            let html_clone = html_with_token.clone();
            thread::spawn(move || {
                let mut stream = stream;
                let Some((method, path, req_token, body_bytes)) = read_http_request(&mut stream) else {
                    return;
                };

                if method == "POST" && path == "/_omnidesk_ipc" {
                    if req_token != token_clone {
                        let _ = stream.write_all(
                            b"HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\nContent-Length: 31\r\nConnection: close\r\n\r\n{\"ok\":false,\"error\":\"Forbidden\"}",
                        );
                        return;
                    }
                    let resp_json = match serde_json::from_slice::<serde_json::Value>(&body_bytes) {
                        Ok(req_obj) => {
                            let cmd = req_obj.get("cmd").and_then(|v| v.as_str()).unwrap_or("");
                            let args = req_obj.get("args").cloned().unwrap_or(serde_json::Value::Null);
                            match dispatch_macos_ipc(&app_clone, cmd, &args) {
                                Ok(data) => serde_json::json!({ "ok": true, "data": data }),
                                Err(err) => serde_json::json!({ "ok": false, "error": err }),
                            }
                        }
                        Err(e) => serde_json::json!({ "ok": false, "error": format!("JSON 解析失败: {}", e) }),
                    };
                    let payload = resp_json.to_string().into_bytes();
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
                        payload.len()
                    );
                    let _ = stream.write_all(header.as_bytes());
                    let _ = stream.write_all(&payload);
                    let _ = stream.flush();
                    return;
                }

                let (content_type, body): (&str, &[u8]) = match path.as_str() {
                    "/" | "/index.html" => ("text/html; charset=utf-8", html_clone.as_slice()),
                    "/icon.svg" => ("image/svg+xml", EMBEDDED_ICON_SVG),
                    "/manifest.json" => ("application/manifest+json; charset=utf-8", EMBEDDED_MANIFEST_JSON),
                    "/sw.js" => ("application/javascript; charset=utf-8", EMBEDDED_SW_JS),
                    _ => {
                        let _ = stream.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
                        return;
                    }
                };
                let header = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: {}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
                    content_type,
                    body.len()
                );
                let _ = stream.write_all(header.as_bytes());
                let _ = stream.write_all(body);
                let _ = stream.flush();
            });
        }
    });
    Some(port)
}

fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

#[tauri::command]
fn stop_bundled_host(state: State<'_, HostManager>) -> BundledHostStatus {
    let mut rt = state.inner.lock().unwrap();
    stop_child_locked(&mut rt);
    rt.last_error.clear();
    build_status_locked(&mut rt)
}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let handle = app.handle().clone();
            let settings = load_settings(&handle);
            let manager = HostManager::new(settings.clone());
            {
                let mut rt = manager.inner.lock().unwrap();
                if find_host_executable(&handle).is_some() {
                    rt.binary_found = true;
                }
                if settings.auto_start {
                    spawn_host_locked(&handle, &mut rt, false);
                }
            }
            app.manage(manager);

            // Unlock native WebRTC in macOS WKWebView via loopback Secure Context
            #[cfg(target_os = "macos")]
            if let Some(ui_port) = start_macos_loopback_ui_server(handle.clone()) {
                if let Some(win) = app.get_webview_window("main") {
                    if let Ok(url) = format!("http://127.0.0.1:{}/", ui_port).parse::<tauri::Url>() {
                        let _ = win.navigate(url);
                    }
                }
            }

            // System Tray / Menu Bar for 24/7 background unattended access
            if let (Ok(show_item), Ok(quit_item)) = (
                MenuItem::with_id(app, "show", "显示 OmniDesk 主窗口", true, None::<&str>),
                MenuItem::with_id(app, "quit", "完全退出 OmniDesk", true, None::<&str>),
            ) {
                if let Ok(menu) = Menu::with_items(app, &[&show_item, &quit_item]) {
                    let mut builder = TrayIconBuilder::new()
                        .menu(&menu)
                        .tooltip("OmniDesk 远程控制 (后台运行中)")
                        .on_menu_event(|app_handle, event| match event.id.as_ref() {
                            "show" => show_main_window(app_handle),
                            "quit" => {
                                if let Some(state) = app_handle.try_state::<HostManager>() {
                                    if let Ok(mut rt) = state.inner.lock() {
                                        stop_child_locked(&mut rt);
                                    }
                                }
                                app_handle.exit(0);
                            }
                            _ => {}
                        })
                        .on_tray_icon_event(|tray, event| {
                            if let TrayIconEvent::Click {
                                button: MouseButton::Left,
                                button_state: MouseButtonState::Up,
                                ..
                            } = event
                            {
                                show_main_window(tray.app_handle());
                            }
                        });
                    if let Some(icon) = app.default_window_icon() {
                        builder = builder.icon(icon.clone());
                    }
                    let _ = builder.build(app);
                }
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let keep_in_tray = window
                    .app_handle()
                    .try_state::<HostManager>()
                    .and_then(|s| s.inner.lock().ok().map(|rt| rt.settings.minimize_to_tray))
                    .unwrap_or(false);
                if keep_in_tray {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            get_bundled_host_status,
            configure_bundled_host,
            stop_bundled_host,
            proxy_relay_devices,
            get_app_meta,
            check_for_updates,
            download_and_open_update,
            open_external_url,
            get_desktop_prefs,
            set_desktop_prefs,
            quit_app
        ])
        .build(tauri::generate_context!())
        .expect("error while building OmniDesk UU desktop client");

    app.run(|app_handle, event| match event {
        RunEvent::Exit => {
            if let Some(state) = app_handle.try_state::<HostManager>() {
                if let Ok(mut rt) = state.inner.lock() {
                    stop_child_locked(&mut rt);
                }
            }
        }
        #[cfg(target_os = "macos")]
        RunEvent::Reopen {
            has_visible_windows: false,
            ..
        } => {
            show_main_window(app_handle);
        }
        _ => {}
    });
}
