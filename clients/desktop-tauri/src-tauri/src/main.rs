#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs;
use std::io::Write;
use std::net::{SocketAddr, TcpStream};
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, RunEvent, State};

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
}

impl Default for HostSettings {
    fn default() -> Self {
        Self {
            auto_start: true,
            mode: "direct".to_string(),
            relay_url: String::new(),
            relay_token: String::new(),
            port: 8765,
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

    rt.settings = HostSettings {
        auto_start,
        mode: clean_mode,
        relay_url: clean_url,
        relay_token: final_token,
        port: clean_port,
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
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_bundled_host_status,
            configure_bundled_host,
            stop_bundled_host,
            proxy_relay_devices
        ])
        .build(tauri::generate_context!())
        .expect("error while building OmniDesk UU desktop client");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            if let Some(state) = app_handle.try_state::<HostManager>() {
                if let Ok(mut rt) = state.inner.lock() {
                    stop_child_locked(&mut rt);
                }
            }
        }
    });
}
