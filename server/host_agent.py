#!/usr/bin/env python3
"""OmniDesk v3.0 Cross-Platform Host Agent.

Features:
- 4K 144Hz selectable quality presets (optional Windows DXGI dxcam + thread-safe mss)
- WebRTC video + optional system audio + DataChannel input + smart deduplicated JPEG fallback
- UU-style zero-arg auto Device ID, readable password, LAN/Tailscale IP discovery & local control API
- WOL Wake-on-LAN proxy & remote power management (lock / sleep / reboot / shutdown)
- Privacy protection (auto-lock on disconnect + host speaker mute)
- Resumable chunked uploads + zero-RAM HTTP streaming downloads + full file CRUD
- Multiplexed TCP port forwarding / tunneling (SSH / HTTP / DB)
- Two-way clipboard sync, remote shell terminal, assist chat & whiteboard annotations
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import io
import json
import logging
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple

import aiohttp
from aiohttp import WSMsgType, web
from PIL import Image

from file_manager import FileTransferManager
from port_forward import TunnelManager
from protocol import (
    AuthRateLimiter,
    DEFAULT_FPS,
    DEFAULT_QUALITY,
    DEFAULT_SCALE,
    DEFAULT_STUN_URL,
    LAN_DISCOVERY_MAGIC,
    LAN_DISCOVERY_PORT,
    MAX_CLIPBOARD_CHARS,
    MAX_FPS,
    MAX_TERMINAL_OUTPUT_BYTES,
    QUALITY_PRESETS,
    TERMINAL_TIMEOUT_SECONDS,
    build_connect_code,
    build_lan_announce_payload,
    clamp_bitrate_kbps,
    clamp_max_height,
    clamp_stream_config,
    compute_adaptive_quality,
    default_host_config_path,
    detect_primary_mac,
    discover_host_addresses,
    discover_lan_hosts,
    extract_client_ip,
    format_device_id,
    generate_access_password,
    is_allowed_local_origin,
    is_direct_loopback_request,
    load_or_create_host_credentials,
    merge_ice_servers,
    normalize_password_policy,
    parse_ice_env_specs,
    parse_ice_servers,
    relay_ws_to_http_base,
    resolve_quality_preset,
    send_wol_magic_packet,
    should_rotate_password,
    verify_password,
)
from webrtc_engine import AUDIO_CAPTURE_AVAILABLE, HW_ENCODER_NAME, WEBRTC_AVAILABLE, WebRTCSessionManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnidesk.host")

_BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = _BUNDLE_ROOT / "web"
KEYFRAME_INTERVAL_SECONDS = 2.0

try:
    import mss
except ImportError:
    mss = None  # type: ignore

try:
    import dxcam  # Optional Windows DXGI Desktop Duplication for true 120-144Hz 4K capture
except Exception:
    dxcam = None  # type: ignore

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore

try:
    from pynput.keyboard import Controller as KeyboardController, Key
    from pynput.mouse import Button, Controller as MouseController
except Exception:
    KeyboardController = None  # type: ignore
    MouseController = None  # type: ignore
    Key = None  # type: ignore
    Button = None  # type: ignore

try:
    import pyperclip
except ImportError:
    pyperclip = None  # type: ignore


def check_macos_screen_permission() -> bool:
    """Return True if screen capture access is granted (always True on non-macOS)."""
    if platform.system() != "Darwin":
        return True
    try:
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        fn = getattr(cg, "CGPreflightScreenCaptureAccess", None)
        if fn is None:
            return True
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return True


def request_macos_screen_permission() -> bool:
    """Trigger native macOS Screen Recording permission prompt/registration once if needed."""
    if platform.system() != "Darwin":
        return True
    if check_macos_screen_permission():
        return True
    try:
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        fn = getattr(cg, "CGRequestScreenCaptureAccess", None)
        if fn is None:
            return False
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return False


def check_macos_accessibility_permission() -> bool:
    """Return True if macOS Accessibility (mouse/keyboard injection) access is granted."""
    if platform.system() != "Darwin":
        return True
    try:
        app_svc = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        fn = getattr(app_svc, "AXIsProcessTrusted", None)
        if fn is None:
            return True
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return True


def request_macos_accessibility_permission() -> bool:
    """Prompt macOS Accessibility permission dialog once if not yet trusted."""
    if platform.system() != "Darwin":
        return True
    if check_macos_accessibility_permission():
        return True
    try:
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        app_svc = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        k_prompt = ctypes.c_void_p.in_dll(app_svc, "kAXTrustedCheckOptionPrompt")
        k_true = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")

        cf.CFDictionaryCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        keys = (ctypes.c_void_p * 1)(k_prompt)
        vals = (ctypes.c_void_p * 1)(k_true)
        opts = cf.CFDictionaryCreate(None, keys, vals, 1, None, None)
        if not opts:
            return False
        try:
            fn = app_svc.AXIsProcessTrustedWithOptions
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = ctypes.c_bool
            return bool(fn(opts))
        finally:
            cf.CFRelease(opts)
    except Exception:
        return False


def execute_power_action(action: str) -> Tuple[bool, str]:
    """Execute cross-platform OS lock / sleep / reboot / shutdown actions."""
    sys_name = platform.system()
    act = (action or "").strip().lower()
    try:
        if act == "lock":
            if sys_name == "Windows":
                subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
            elif sys_name == "Darwin":
                subprocess.Popen(["pmset", "displaysleepnow"])
            else:
                subprocess.Popen(["loginctl", "lock-session"])
            return True, "已锁定被控端屏幕"

        if act == "sleep":
            if sys_name == "Windows":
                subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
            elif sys_name == "Darwin":
                subprocess.Popen(["pmset", "sleepnow"])
            else:
                subprocess.Popen(["systemctl", "suspend"])
            return True, "已发送休眠指令"

        if act == "reboot":
            if sys_name == "Windows":
                subprocess.Popen(["shutdown", "/r", "/t", "3"])
            elif sys_name == "Darwin":
                subprocess.Popen(["osascript", "-e", 'tell app "System Events" to restart'])
            else:
                subprocess.Popen(["systemctl", "reboot"])
            return True, "被控端将在几秒内重启"

        if act == "shutdown":
            if sys_name == "Windows":
                subprocess.Popen(["shutdown", "/s", "/t", "5"])
            elif sys_name == "Darwin":
                subprocess.Popen(["osascript", "-e", 'tell app "System Events" to shut down'])
            else:
                subprocess.Popen(["systemctl", "poweroff"])
            return True, "被控端将在几秒内关机"

        return False, f"不支持的电源操作: {action}"
    except Exception as exc:
        return False, f"执行电源操作失败: {exc}"


def set_host_speaker_mute(muted: bool) -> Tuple[bool, str]:
    """Best-effort cross-platform host speaker mute/unmute for privacy mode."""
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            val = "true" if muted else "false"
            subprocess.run(["osascript", "-e", f"set volume output muted {val}"], check=True, timeout=3)
            return True, "已静音被控端扬声器" if muted else "已恢复被控端声音"
        if sys_name == "Linux":
            val = "1" if muted else "0"
            if shutil.which("pactl"):
                subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", val], check=True, timeout=3)
                return True, "已静音被控端扬声器" if muted else "已恢复被控端声音"
            if shutil.which("amixer"):
                subprocess.run(["amixer", "-q", "sset", "Master", "mute" if muted else "unmute"], check=True, timeout=3)
                return True, "已静音被控端扬声器" if muted else "已恢复被控端声音"
            return False, "Linux 缺少 pactl 或 amixer"
        if sys_name == "Windows":
            # PowerShell COM audio mute via WScript.Shell Volume Mute key toggle or pycaw if installed
            ps = (
                "$obj = New-Object -ComObject WScript.Shell; "
                "$obj.SendKeys([char]173)"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=3)
            return True, "已切换被控端静音状态"
        return False, f"不支持的系统: {sys_name}"
    except Exception as exc:
        return False, f"静音设置失败: {exc}"


class PrivacyCurtainManager:
    """Cross-platform software privacy curtain (topmost dark overlay during remote session)."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen[Any]] = None
        self._lock = threading.Lock()

    def set_enabled(self, enabled: bool, text: str = "OmniDesk 隐私防窥保护中") -> Tuple[bool, str]:
        with self._lock:
            if not enabled:
                self._stop_locked()
                return True, "已关闭隐私防窥遮罩"
            if self._proc is not None and self._proc.poll() is None:
                return True, "隐私防窥遮罩已处于开启状态"
            safe_txt = (text or "OmniDesk 隐私防窥保护中").replace('"', "").replace("'", "")[:60]
            sys_name = platform.system()
            try:
                if sys_name == "Windows":
                    ps = (
                        "Add-Type -AssemblyName System.Windows.Forms; "
                        "Add-Type -AssemblyName System.Drawing; "
                        "$f = New-Object System.Windows.Forms.Form; "
                        "$f.FormBorderStyle = 'None'; "
                        "$f.WindowState = 'Maximized'; "
                        "$f.TopMost = $true; "
                        "$f.BackColor = [System.Drawing.Color]::FromArgb(8,12,22); "
                        "$lbl = New-Object System.Windows.Forms.Label; "
                        f"$lbl.Text = '{safe_txt}'; "
                        "$lbl.ForeColor = [System.Drawing.Color]::FromArgb(148,163,184); "
                        "$lbl.Font = New-Object System.Drawing.Font('Microsoft YaHei', 20); "
                        "$lbl.Dock = 'Fill'; $lbl.TextAlign = 'MiddleCenter'; "
                        "$f.Controls.Add($lbl); [void]$f.ShowDialog()"
                    )
                    self._proc = subprocess.Popen(
                        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True, "已开启被控端隐私防窥遮罩"
                py_code = (
                    "import tkinter as tk; "
                    "r = tk.Tk(); r.attributes('-fullscreen', True); r.attributes('-topmost', True); "
                    "r.configure(bg='#080c16'); "
                    f"tk.Label(r, text='{safe_txt}', fg='#94a3b8', bg='#080c16', font=('Helvetica', 24)).pack(expand=True); "
                    "r.mainloop()"
                )
                py_bin = shutil.which("python3") or sys.executable
                self._proc = subprocess.Popen(
                    [py_bin, "-c", py_code],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True, "已开启被控端隐私防窥遮罩"
            except Exception as exc:
                self._proc = None
                return False, f"开启防窥遮罩失败: {exc}"

    def _stop_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def close(self) -> None:
        with self._lock:
            self._stop_locked()


_PRIVACY_CURTAIN = PrivacyCurtainManager()


class HostRuntimeConfig:
    """Mutable runtime host identity, live password, rotation policy, and UU-style connection info."""

    def __init__(
        self,
        mode: str,
        device_id: str,
        password: str,
        password_source: str,
        port: int,
        relay_ws_url: str = "",
        config_path: Optional[Path] = None,
        password_policy: str = "manual",
        password_updated_at: Optional[float] = None,
    ) -> None:
        self.mode = mode
        self.device_id = device_id
        self.password = password
        self.password_source = password_source
        self.password_policy = normalize_password_policy(password_policy)
        self.password_updated_at = float(password_updated_at if password_updated_at is not None else time.time())
        self.port = port
        self.relay_ws_url = relay_ws_url
        self.relay_http_base = relay_ws_to_http_base(relay_ws_url) if relay_ws_url else ""
        self.config_path = config_path or default_host_config_path()
        self.accepting_connections = True
        self.relay_connected = False
        self.relay_error = ""
        self._lock = threading.Lock()

    def set_relay_status(self, connected: bool, error: str = "") -> None:
        with self._lock:
            self.relay_connected = bool(connected)
            self.relay_error = str(error or "")

    def _persist_config_fields(self, updates: Dict[str, Any]) -> None:
        try:
            stored: Dict[str, Any] = {}
            if self.config_path.exists():
                stored = json.loads(self.config_path.read_text(encoding="utf-8"))
            stored["device_id"] = self.device_id
            stored.update(updates)
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(self.config_path, 0o600)
            except OSError:
                pass
        except Exception as exc:
            logger.warning("Could not persist host config: %s", exc)

    def refresh_password(self, persist: bool = False) -> str:
        new_pwd = generate_access_password(groups=2, group_len=4)
        now = time.time()
        with self._lock:
            self.password = new_pwd
            self.password_source = "saved" if persist else "temporary"
            self.password_updated_at = now
        if persist:
            self._persist_config_fields({"password": new_pwd, "password_updated_at": now})
        logger.info("Access password refreshed (mode: %s)", self.password_source)
        return new_pwd

    def set_password_policy(self, policy: str) -> str:
        norm = normalize_password_policy(policy)
        with self._lock:
            self.password_policy = norm
            updated_at = self.password_updated_at
        self._persist_config_fields({"password_policy": norm, "password_updated_at": updated_at})
        logger.info("Password rotation policy updated to: %s", norm)
        return norm

    def maybe_rotate_if_due(self) -> bool:
        with self._lock:
            pol = self.password_policy
            ts = self.password_updated_at
            src = self.password_source
        if src == "cli":
            return False
        if should_rotate_password(pol, ts):
            self.refresh_password(persist=True)
            return True
        return False

    def on_session_disconnected(self) -> None:
        with self._lock:
            pol = self.password_policy
            src = self.password_source
        if pol == "on_disconnect" and src != "cli":
            self.refresh_password(persist=True)

    def set_accepting(self, enabled: bool) -> bool:
        with self._lock:
            self.accepting_connections = bool(enabled)
        logger.info("Remote assist acceptance set to: %s", self.accepting_connections)
        return self.accepting_connections

    def to_local_info(self) -> Dict[str, Any]:
        self.maybe_rotate_if_due()
        with self._lock:
            pwd = self.password
            src = self.password_source
            policy = self.password_policy
            accepting = self.accepting_connections
            relay_connected = self.relay_connected
            relay_error = self.relay_error

        net = discover_host_addresses(self.port)
        urls = list(net["urls"])
        if self.mode == "relay" and self.relay_http_base:
            urls.insert(0, {"kind": "relay", "label": "公网中继地址", "url": self.relay_http_base})
            primary_addr = self.relay_http_base
        else:
            primary_addr = net["primary_url"]

        hostname = socket.gethostname()
        connect_code = build_connect_code(
            mode=self.mode,
            addr=primary_addr,
            password=pwd,
            device_id=self.device_id if self.mode == "relay" else "",
            name=hostname,
        )
        return {
            "status": "ok",
            "mode": self.mode,
            "hostname": hostname,
            "platform": platform.system(),
            "mac": net.get("mac", ""),
            "device_id": self.device_id,
            "device_id_formatted": format_device_id(self.device_id),
            "password": pwd,
            "password_source": src,
            "password_policy": policy,
            "accepting_connections": accepting,
            "relay_connected": relay_connected,
            "relay_error": relay_error,
            "relay_http_base": self.relay_http_base,
            "primary_url": primary_addr,
            "urls": urls,
            "connect_code": connect_code,
            "max_fps": MAX_FPS,
            "capture_backend": "dxcam+mss" if dxcam is not None else "mss",
            "hw_encoder": HW_ENCODER_NAME,
            "webrtc_available": WEBRTC_AVAILABLE,
            "audio_available": AUDIO_CAPTURE_AVAILABLE,
            "clipboard_available": pyperclip is not None,
            "screen_permission": check_macos_screen_permission(),
            "input_permission": check_macos_accessibility_permission(),
        }

    def print_startup_banner(self) -> None:
        info = self.to_local_info()
        lines = [
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║        OmniDesk v3.0 被控端已就绪（4K 144Hz · UU 风格全功能）    ║",
            "╠══════════════════════════════════════════════════════════════════╣",
            f"║  本机设备 ID : {info['device_id_formatted']:<49}║",
            f"║  访问验证码  : {info['password']:<49}║",
            f"║  运行模式    : {('公网 VPS 中继' if self.mode == 'relay' else '局域网 / Tailscale 直连'):<45}║",
            f"║  采集/音视频 : {info['capture_backend']} · 最高 {MAX_FPS}Hz · 音频 {'就绪' if AUDIO_CAPTURE_AVAILABLE else '未装 sounddevice':<22}║",
        ]
        if info.get("mac"):
            lines.append(f"║  本机 MAC    : {info['mac']:<49}║")
        for entry in info["urls"][:4]:
            label_txt = f"{entry['label']}: {entry['url']}"
            lines.append(f"║  {label_txt:<64}║")
        lines.append("╠══════════════════════════════════════════════════════════════════╣")
        lines.append("║  一键连接口令（复制到客户端「远程协助」即可一键自动填入并连接）：  ║")
        lines.append("╚══════════════════════════════════════════════════════════════════╝")
        lines.append(info["connect_code"])
        lines.append("")
        text = "\n".join(lines)
        try:
            print(text, flush=True)
        except Exception:
            try:
                enc = getattr(sys.stdout, "encoding", None) or "utf-8"
                safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
                print(safe, flush=True)
            except Exception:
                pass


class ScreenCapturer:
    """Thread-safe cross-platform 4K 144Hz-ready screen capturer (optional Windows DXGI dxcam + mss)."""

    def __init__(self) -> None:
        if mss is None:
            raise RuntimeError("Missing dependency 'mss'. Run: pip install -r requirements-host.txt")
        self._tls = threading.local()
        self.monitor_index = 1
        try:
            self._monitors_cache = self._get_sct().monitors
        except Exception as exc:
            logger.warning("Display not ready at startup (will retry on capture): %s", exc)
            self._monitors_cache = []
        self._dx_cam: Any = None
        if dxcam is not None and platform.system() == "Windows":
            try:
                self._dx_cam = dxcam.create(output_color="RGB")
                logger.info("Windows DXGI dxcam high-refresh capture backend enabled (up to 144Hz)")
            except Exception as exc:
                logger.debug("dxcam initialization skipped, using mss: %s", exc)
                self._dx_cam = None

    def _get_sct(self) -> Any:
        sct = getattr(self._tls, "sct", None)
        if sct is None:
            factory = getattr(mss, "MSS", mss.mss)
            sct = factory()
            self._tls.sct = sct
        return sct

    def list_monitors(self) -> list[dict[str, Any]]:
        sct = self._get_sct()
        self._monitors_cache = sct.monitors
        monitors: list[dict[str, Any]] = []
        multi = len(sct.monitors) > 2
        for idx, mon in enumerate(sct.monitors):
            if idx == 0 and not multi and len(sct.monitors) > 1:
                continue
            monitors.append(
                {
                    "index": idx,
                    "label": "全部屏幕全景" if idx == 0 and multi else f"屏幕 {idx}",
                    "width": mon["width"],
                    "height": mon["height"],
                    "left": mon["left"],
                    "top": mon["top"],
                }
            )
        return monitors

    def current_monitor(self) -> dict[str, int]:
        sct = self._get_sct()
        mons = sct.monitors
        if 0 <= self.monitor_index < len(mons):
            return mons[self.monitor_index]
        self.monitor_index = 1 if len(mons) > 1 else 0
        return mons[self.monitor_index]

    def _resize_pil(self, img: Image.Image, scale: float, max_height: int = 0) -> Image.Image:
        eff_scale = float(scale)
        if max_height > 0 and img.height > max_height:
            eff_scale = min(eff_scale, max_height / img.height)

        if eff_scale < 0.99:
            new_w = max(320, int(img.width * eff_scale))
            new_h = max(180, int(img.height * eff_scale))
            new_w -= new_w % 2
            new_h -= new_h % 2
            return img.resize((new_w, new_h), Image.Resampling.BILINEAR)

        even_w = img.width - (img.width % 2)
        even_h = img.height - (img.height % 2)
        if even_w != img.width or even_h != img.height:
            return img.crop((0, 0, even_w, even_h))
        return img

    def _shot_to_pil(self, shot: Any, scale: float, max_height: int = 0) -> Image.Image:
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return self._resize_pil(img, scale, max_height=max_height)

    def _fast_shot_digest(self, shot: Any, scale: float, quality: int, max_height: int = 0) -> bytes:
        h = hashlib.blake2b(digest_size=16)
        h.update(f"{self.monitor_index}:{shot.size}:{scale:.2f}:{quality}:{max_height}".encode("ascii"))
        # Materialize contiguous bytes slice so hashlib.blake2b never hits non-C-contiguous memoryview error
        h.update(bytes(shot.bgra[::256]))
        return h.digest()

    def _encode_jpeg(self, img: Image.Image, quality: int) -> bytes:
        buf = io.BytesIO()
        subsampling = 0 if quality >= 85 else 2
        img.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=False)
        return buf.getvalue()

    def _grab_macos_screencapture_pil(self, scale: float, max_height: int = 0) -> Image.Image:
        """Fallback capture on macOS 14/15 via native ScreenCaptureKit-backed screencapture CLI."""
        if platform.system() != "Darwin" or not shutil.which("screencapture"):
            raise RuntimeError("macOS screencapture unavailable")
        cmd = ["screencapture", "-x", "-t", "jpg", "-"]
        if self.monitor_index >= 1:
            cmd = ["screencapture", "-x", "-D", str(self.monitor_index), "-t", "jpg", "-"]
        res = subprocess.run(cmd, capture_output=True, timeout=4)
        if res.returncode != 0 or not res.stdout:
            # Retry without display index
            res = subprocess.run(["screencapture", "-x", "-t", "jpg", "-"], capture_output=True, timeout=4)
        if res.returncode != 0 or not res.stdout:
            raise RuntimeError(
                "Mac 屏幕采集失败：请在「系统设置 → 隐私与安全性 → 屏幕录制」重新勾选 OmniDesk 后重启，并确认 Mac 未熄屏或已接入虚拟显示器"
            )
        img = Image.open(io.BytesIO(res.stdout)).convert("RGB")
        return self._resize_pil(img, scale, max_height=max_height)

    def _grab_pil_with_fallback(self, scale: float, max_height: int = 0) -> Image.Image:
        try:
            sct = self._get_sct()
            mon = self.current_monitor()
            shot = sct.grab(mon)
            if shot.size[0] <= 1 or shot.size[1] <= 1:
                raise RuntimeError("Empty display capture frame")
            return self._shot_to_pil(shot, scale, max_height=max_height)
        except Exception as exc:
            # Reset thread-local mss handle in case display topology changed (sleep/wake/monitor plug)
            self._tls.sct = None
            if platform.system() == "Darwin":
                logger.debug("mss capture failed on macOS (%s); falling back to native screencapture", exc)
                return self._grab_macos_screencapture_pil(scale, max_height=max_height)
            raise

    def grab_jpeg(self, scale: float, quality: int, max_height: int = 0) -> bytes:
        img = self._grab_pil_with_fallback(scale, max_height=max_height)
        return self._encode_jpeg(img, quality)

    def grab_jpeg_if_changed(
        self,
        scale: float,
        quality: int,
        last_digest: Optional[bytes],
        force: bool = False,
        max_height: int = 0,
    ) -> Tuple[Optional[bytes], bytes]:
        try:
            sct = self._get_sct()
            mon = self.current_monitor()
            shot = sct.grab(mon)
            if shot.size[0] <= 1 or shot.size[1] <= 1:
                raise RuntimeError("Empty display capture frame")
            digest = self._fast_shot_digest(shot, scale, quality, max_height=max_height)
            if not force and last_digest is not None and digest == last_digest:
                return None, digest
            img = self._shot_to_pil(shot, scale, max_height=max_height)
            return self._encode_jpeg(img, quality), digest
        except Exception as exc:
            self._tls.sct = None
            if platform.system() == "Darwin":
                logger.debug("mss capture failed on macOS (%s); falling back to native screencapture", exc)
                img = self._grab_macos_screencapture_pil(scale, max_height=max_height)
                raw = self._encode_jpeg(img, quality)
                digest = hashlib.blake2b(raw[:4096], digest_size=16).digest()
                if not force and last_digest is not None and digest == last_digest:
                    return None, digest
                return raw, digest
            raise

    def grab_rgb_array(self, scale: float, max_height: int = 0) -> Any:
        if np is None:
            raise RuntimeError("Missing 'numpy' for WebRTC video frames.")
        # Fast-path Windows DXGI capture on primary monitor for 120-144Hz 4K
        if self._dx_cam is not None and self.monitor_index == 1:
            try:
                frame = self._dx_cam.grab()
                if frame is not None:
                    h, w = frame.shape[0], frame.shape[1]
                    needs_resize = scale < 0.99 or (max_height > 0 and h > max_height)
                    if not needs_resize and (w % 2 == 0) and (h % 2 == 0):
                        return frame
                    img = Image.fromarray(frame, mode="RGB")
                    img = self._resize_pil(img, scale, max_height=max_height)
                    return np.asarray(img, dtype=np.uint8)
            except Exception:
                pass

        img = self._grab_pil_with_fallback(scale, max_height=max_height)
        return np.asarray(img, dtype=np.uint8)


_CODE_TO_CHAR = {
    **{f"Key{c}": c.lower() for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    **{f"Digit{d}": str(d) for d in range(10)},
    "Minus": "-",
    "Equal": "=",
    "BracketLeft": "[",
    "BracketRight": "]",
    "Backslash": "\\",
    "Semicolon": ";",
    "Quote": "'",
    "Comma": ",",
    "Period": ".",
    "Slash": "/",
    "Backquote": "`",
}


class InputController:
    """Cross-platform mouse (absolute + trackpad relative) & keyboard injector with stuck-key prevention."""

    def __init__(self, capturer: ScreenCapturer) -> None:
        self.mouse: Any = None
        self.keyboard: Any = None
        if MouseController is not None and KeyboardController is not None:
            try:
                self.mouse = MouseController()
                self.keyboard = KeyboardController()
            except Exception as exc:
                logger.warning("Input injector unavailable (view-only mode): %s", exc)
                self.mouse = None
                self.keyboard = None
        else:
            logger.warning("pynput unavailable (view-only mode)")
        self.capturer = capturer
        self.is_macos = platform.system() == "Darwin"
        self._lock = threading.Lock()
        self._pressed_keys: set[Any] = set()
        self._pressed_buttons: set[Any] = set()

        self.special_keys: dict[str, Any] = {}
        if Key is not None:
            self.special_keys = {
                "Enter": Key.enter,
                "Backspace": Key.backspace,
                "Tab": Key.tab,
                "Escape": Key.esc,
                "Space": Key.space,
                " ": Key.space,
                "ArrowUp": Key.up,
                "ArrowDown": Key.down,
                "ArrowLeft": Key.left,
                "ArrowRight": Key.right,
                "Delete": Key.delete,
                "Home": Key.home,
                "End": Key.end,
                "PageUp": Key.page_up,
                "PageDown": Key.page_down,
                "Shift": Key.shift,
                "Control": Key.ctrl,
                "Alt": Key.alt,
                "Meta": Key.cmd,
                "CapsLock": Key.caps_lock,
            }
            for i in range(1, 13):
                fk = getattr(Key, f"f{i}", None)
                if fk is not None:
                    self.special_keys[f"F{i}"] = fk

        self.button_map: dict[str, Any] = {}
        if Button is not None:
            self.button_map = {
                "left": Button.left,
                "right": Button.right,
                "middle": Button.middle,
            }

    def _to_abs(self, nx: float, ny: float) -> tuple[int, int]:
        mon = self.capturer.current_monitor()
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        x = int(mon["left"] + nx * mon["width"])
        y = int(mon["top"] + ny * mon["height"])
        return x, y

    def release_all(self) -> None:
        with self._lock:
            if self.keyboard is not None:
                for k in list(self._pressed_keys):
                    try:
                        self.keyboard.release(k)
                    except Exception:
                        pass
            self._pressed_keys.clear()
            if self.mouse is not None:
                for btn in list(self._pressed_buttons):
                    try:
                        self.mouse.release(btn)
                    except Exception:
                        pass
            self._pressed_buttons.clear()

    def handle_event(self, payload: dict[str, Any]) -> None:
        kind = payload.get("type")
        if kind == "release_all_keys":
            self.release_all()
            return
        if kind == "clipboard_set":
            text = str(payload.get("text", ""))[:MAX_CLIPBOARD_CHARS]
            if pyperclip is not None and text:
                pyperclip.copy(text)
            return
        if self.mouse is None or self.keyboard is None:
            return
        if kind == "mouse_move":
            self.mouse.position = self._to_abs(payload["x"], payload["y"])
        elif kind == "mouse_move_rel":
            dx = int(round(float(payload.get("dx", 0))))
            dy = int(round(float(payload.get("dy", 0))))
            if dx or dy:
                self.mouse.move(dx, dy)
        elif kind == "mouse_down":
            if "x" in payload and "y" in payload:
                self.mouse.position = self._to_abs(payload["x"], payload["y"])
            btn = self.button_map.get(payload.get("button", "left"), Button.left)
            with self._lock:
                self._pressed_buttons.add(btn)
            self.mouse.press(btn)
        elif kind == "mouse_up":
            if "x" in payload and "y" in payload:
                self.mouse.position = self._to_abs(payload["x"], payload["y"])
            btn = self.button_map.get(payload.get("button", "left"), Button.left)
            with self._lock:
                self._pressed_buttons.discard(btn)
            self.mouse.release(btn)
        elif kind == "mouse_click":
            if "x" in payload and "y" in payload:
                self.mouse.position = self._to_abs(payload["x"], payload["y"])
            btn = self.button_map.get(payload.get("button", "left"), Button.left)
            count = int(payload.get("count", 1))
            self.mouse.click(btn, count)
        elif kind == "mouse_scroll":
            self.mouse.scroll(int(payload.get("dx", 0)), int(payload.get("dy", 0)))
        elif kind == "key_down":
            k = self._resolve_key(str(payload.get("key", "")), str(payload.get("code", "")))
            if k is not None:
                with self._lock:
                    self._pressed_keys.add(k)
                self.keyboard.press(k)
        elif kind == "key_up":
            k = self._resolve_key(str(payload.get("key", "")), str(payload.get("code", "")))
            if k is not None:
                with self._lock:
                    self._pressed_keys.discard(k)
                self.keyboard.release(k)
        elif kind == "type_text":
            text = str(payload.get("text", ""))
            if text:
                self.keyboard.type(text)
        elif kind == "clipboard_set":
            text = str(payload.get("text", ""))[:MAX_CLIPBOARD_CHARS]
            if pyperclip is not None and text:
                pyperclip.copy(text)
        elif kind == "shortcut":
            self._trigger_shortcut(str(payload.get("name", "")))

    def _resolve_key(self, key_name: str, code_name: str = "") -> Any:
        if key_name in self.special_keys:
            return self.special_keys[key_name]
        with self._lock:
            has_command_mod = any(m in self._pressed_keys for m in (Key.ctrl, Key.alt, Key.cmd))
        if (has_command_mod or key_name in ("Process", "Unidentified", "")) and code_name in _CODE_TO_CHAR:
            return _CODE_TO_CHAR[code_name]
        if len(key_name) == 1:
            return key_name
        if code_name in _CODE_TO_CHAR:
            return _CODE_TO_CHAR[code_name]
        return None

    def _trigger_shortcut(self, name: str) -> None:
        primary = Key.cmd if self.is_macos else Key.ctrl
        mapping: Dict[str, Tuple[Any, ...]] = {
            "copy": (primary, "c"),
            "paste": (primary, "v"),
            "undo": (primary, "z"),
            "select_all": (primary, "a"),
            "switch_app": (Key.cmd if self.is_macos else Key.alt, Key.tab),
            "esc": (Key.esc,),
            "win": (Key.cmd,),
            "show_desktop": (Key.f11,) if self.is_macos else (Key.cmd, "d"),
            "lock": (Key.ctrl, Key.cmd, "q") if self.is_macos else (Key.cmd, "l"),
            "task_mgr": (Key.cmd, Key.alt, Key.esc) if self.is_macos else (Key.ctrl, Key.shift, Key.esc),
        }
        combo = mapping.get(name)
        if not combo:
            return
        if len(combo) == 1:
            self.keyboard.press(combo[0])
            self.keyboard.release(combo[0])
            return
        if len(combo) == 2:
            mod, key = combo
            with self.keyboard.pressed(mod):
                self.keyboard.press(key)
                self.keyboard.release(key)
            return
        mod1, mod2, key = combo[0], combo[1], combo[2]
        with self.keyboard.pressed(mod1):
            with self.keyboard.pressed(mod2):
                self.keyboard.press(key)
                self.keyboard.release(key)


class SessionState:
    def __init__(self, initial_cwd: Optional[Path] = None) -> None:
        self.preset = "balanced"
        self.fps = DEFAULT_FPS
        self.quality = DEFAULT_QUALITY
        self.scale = DEFAULT_SCALE
        self.max_height = 1080
        self.bitrate_kbps = 4500
        self.adaptive_quality = True
        self.true_color_444 = False
        self.last_rtt_ms = 0.0
        self.jpeg_streaming = False
        self.force_keyframe = True
        self.audio_enabled = False
        self.auto_lock_on_disconnect = False
        self.clipboard_sync = False
        self.last_clipboard_hash = ""
        self.terminal_cwd = (initial_cwd or Path.home()).resolve()

    def effective_quality(self) -> int:
        if self.true_color_444:
            return max(92, self.quality)
        if self.adaptive_quality:
            return compute_adaptive_quality(self.quality, self.last_rtt_ms)
        return self.quality


def collect_host_stats(file_root: Path, capturer: Optional[ScreenCapturer] = None) -> Dict[str, Any]:
    disk = shutil.disk_usage(str(file_root))
    load_avg: Optional[List[float]] = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load_avg = None
    return {
        "type": "host_stats",
        "hostname": socket.gethostname(),
        "platform": platform.system(),
        "platform_release": platform.release(),
        "arch": platform.machine(),
        "mac": detect_primary_mac(),
        "cpu_count": os.cpu_count() or 1,
        "load_avg": load_avg,
        "disk_free_bytes": disk.free,
        "disk_total_bytes": disk.total,
        "python_version": platform.python_version(),
        "max_fps": MAX_FPS,
        "capture_backend": "dxcam+mss" if (capturer and capturer._dx_cam is not None) else "mss",
        "hw_encoder": HW_ENCODER_NAME,
        "webrtc_available": WEBRTC_AVAILABLE,
        "audio_available": AUDIO_CAPTURE_AVAILABLE,
        "clipboard_available": pyperclip is not None,
    }


def _read_clipboard_safe() -> str:
    if pyperclip is None:
        return ""
    try:
        val = pyperclip.paste()
        return str(val or "")[:MAX_CLIPBOARD_CHARS]
    except Exception:
        return ""


def _clipboard_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


async def run_terminal_command(cmd: str, state: SessionState) -> Dict[str, Any]:
    stripped = cmd.strip()
    if not stripped:
        return {
            "type": "terminal_result",
            "cmd": cmd,
            "cwd": str(state.terminal_cwd),
            "stdout": "",
            "stderr": "",
            "returncode": 0,
        }

    if stripped == "cd" or stripped.startswith("cd "):
        arg = stripped[2:].strip()
        if not arg:
            target = Path.home().resolve()
        else:
            try:
                parts = shlex.split(arg)
                raw_target = parts[0] if parts else arg
            except ValueError:
                raw_target = arg
            expanded = Path(os.path.expanduser(raw_target))
            target = (expanded if expanded.is_absolute() else (state.terminal_cwd / expanded)).resolve()
        if target.exists() and target.is_dir():
            state.terminal_cwd = target
            return {
                "type": "terminal_result",
                "cmd": cmd,
                "cwd": str(state.terminal_cwd),
                "stdout": "",
                "stderr": "",
                "returncode": 0,
            }
        return {
            "type": "terminal_result",
            "cmd": cmd,
            "cwd": str(state.terminal_cwd),
            "stdout": "",
            "stderr": f"cd: no such directory: {arg}",
            "returncode": 1,
        }

    proc = await asyncio.create_subprocess_shell(
        stripped,
        cwd=str(state.terminal_cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_bytes, err_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=TERMINAL_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return {
            "type": "terminal_result",
            "cmd": cmd,
            "cwd": str(state.terminal_cwd),
            "stdout": "",
            "stderr": f"Command timed out after {int(TERMINAL_TIMEOUT_SECONDS)}s",
            "returncode": 124,
        }

    truncated_note = "\n... [output truncated]"
    if len(out_bytes) > MAX_TERMINAL_OUTPUT_BYTES:
        stdout = out_bytes[:MAX_TERMINAL_OUTPUT_BYTES].decode("utf-8", errors="replace") + truncated_note
    else:
        stdout = out_bytes.decode("utf-8", errors="replace")

    if len(err_bytes) > MAX_TERMINAL_OUTPUT_BYTES:
        stderr = err_bytes[:MAX_TERMINAL_OUTPUT_BYTES].decode("utf-8", errors="replace") + truncated_note
    else:
        stderr = err_bytes.decode("utf-8", errors="replace")

    return {
        "type": "terminal_result",
        "cmd": cmd,
        "cwd": str(state.terminal_cwd),
        "stdout": stdout,
        "stderr": stderr,
        "returncode": proc.returncode if proc.returncode is not None else 0,
    }


def _track_background_task(task_set: Set[asyncio.Task[Any]], coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    task_set.add(task)
    task.add_done_callback(task_set.discard)
    return task


async def _clipboard_watcher_loop(
    state: SessionState,
    send_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
) -> None:
    loop = asyncio.get_running_loop()
    initial = await loop.run_in_executor(None, _read_clipboard_safe)
    state.last_clipboard_hash = _clipboard_digest(initial)
    while state.clipboard_sync:
        await asyncio.sleep(1.2)
        if not state.clipboard_sync:
            break
        text = await loop.run_in_executor(None, _read_clipboard_safe)
        digest = _clipboard_digest(text)
        if text and digest != state.last_clipboard_hash:
            state.last_clipboard_hash = digest
            try:
                await send_json({"type": "clipboard_data", "text": text, "auto": True})
            except Exception:
                break


async def dispatch_authenticated_message(
    payload: Dict[str, Any],
    client_id: str,
    state: SessionState,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    tunnel_mgr: TunnelManager,
    send_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
    broadcast_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
    ensure_jpeg_loop: Callable[[], None],
    bg_tasks: Set[asyncio.Task[Any]],
    terminal_enabled: bool = True,
    is_direct_mode: bool = True,
) -> None:
    msg_type = payload.get("type")

    if msg_type == "ping":
        if "rtt_ms" in payload:
            try:
                state.last_rtt_ms = max(0.0, float(payload["rtt_ms"]))
            except (TypeError, ValueError):
                pass
        await send_json({"type": "pong", "ts": payload.get("ts")})
        return

    if msg_type == "host_stats_request":
        await send_json(collect_host_stats(file_mgr.root_dir, capturer))
        return

    if msg_type == "request_keyframe":
        state.force_keyframe = True
        return

    if msg_type == "config":
        if "preset" in payload:
            preset = resolve_quality_preset(str(payload.get("preset", "")))
            if preset is not None:
                state.preset = str(payload["preset"])
                state.fps = int(preset["fps"])
                state.quality = int(preset["quality"])
                state.scale = float(preset["scale"])
                state.max_height = int(preset["max_height"])
                state.bitrate_kbps = int(preset["bitrate_kbps"])
        state.fps, state.quality, state.scale = clamp_stream_config(
            payload.get("fps", state.fps),
            payload.get("quality", state.quality),
            payload.get("scale", state.scale),
        )
        if "max_height" in payload:
            try:
                state.max_height = clamp_max_height(int(payload["max_height"]))
            except (TypeError, ValueError):
                pass
        if "bitrate_kbps" in payload:
            try:
                state.bitrate_kbps = clamp_bitrate_kbps(int(payload["bitrate_kbps"]))
            except (TypeError, ValueError):
                pass
        if "adaptive_quality" in payload:
            state.adaptive_quality = bool(payload["adaptive_quality"])
        if "true_color_444" in payload:
            state.true_color_444 = bool(payload["true_color_444"])
            if state.true_color_444:
                state.bitrate_kbps = max(state.bitrate_kbps, 20000)
        if "audio" in payload:
            state.audio_enabled = bool(payload["audio"])
        if "monitor_index" in payload:
            try:
                capturer.monitor_index = int(payload["monitor_index"])
            except (TypeError, ValueError):
                pass
        state.force_keyframe = True
        return

    if msg_type == "stream_mode":
        mode = payload.get("mode", "jpeg")
        if mode == "jpeg":
            await webrtc_mgr.close_client(client_id)
            state.jpeg_streaming = True
            state.force_keyframe = True
            ensure_jpeg_loop()
        elif mode == "webrtc":
            state.jpeg_streaming = False
        return

    if msg_type == "webrtc_offer":
        state.jpeg_streaming = False
        enable_audio = bool(payload.get("audio", state.audio_enabled))
        state.audio_enabled = enable_audio
        reply = await webrtc_mgr.handle_offer(
            client_id=client_id,
            sdp=str(payload.get("sdp", "")),
            sdp_type=str(payload.get("sdp_type", "offer")),
            get_config=lambda: (state.fps, state.scale, state.max_height),
            send_signal=send_json,
            enable_audio=enable_audio,
            bitrate_kbps=state.bitrate_kbps,
        )
        await send_json(reply)
        if reply.get("type") == "webrtc_error":
            state.jpeg_streaming = True
            state.force_keyframe = True
            ensure_jpeg_loop()
        return

    if msg_type == "webrtc_ice":
        await webrtc_mgr.handle_ice(client_id, payload.get("candidate"))
        return

    # --- Privacy & Power Management ---
    if msg_type == "privacy_config":
        if "auto_lock_on_disconnect" in payload:
            state.auto_lock_on_disconnect = bool(payload["auto_lock_on_disconnect"])
        await send_json(
            {
                "type": "privacy_status",
                "auto_lock_on_disconnect": state.auto_lock_on_disconnect,
            }
        )
        return

    if msg_type == "host_audio_mute":
        muted = bool(payload.get("muted", True))
        ok, message = set_host_speaker_mute(muted)
        await send_json({"type": "action_result", "action": "host_audio_mute", "ok": ok, "muted": muted, "message": message})
        return

    if msg_type == "privacy_curtain":
        enabled = bool(payload.get("enabled", False))
        text = str(payload.get("text", "OmniDesk 隐私防窥保护中"))
        ok, message = _PRIVACY_CURTAIN.set_enabled(enabled, text=text)
        await send_json({"type": "action_result", "action": "privacy_curtain", "ok": ok, "enabled": enabled, "message": message})
        return

    if msg_type == "power_action":
        act = str(payload.get("action", ""))
        ok, message = execute_power_action(act)
        await send_json({"type": "action_result", "action": "power_action", "ok": ok, "message": message})
        return

    if msg_type == "wol_wake":
        try:
            mac = send_wol_magic_packet(
                str(payload.get("mac", "")),
                broadcast=str(payload.get("broadcast", "255.255.255.255")),
                port=int(payload.get("port", 9)),
            )
            await send_json({"type": "action_result", "action": "wol_wake", "ok": True, "message": f"已发送 WOL 唤醒包至 {mac}"})
        except Exception as exc:
            await send_json({"type": "action_result", "action": "wol_wake", "ok": False, "message": str(exc)})
        return

    # --- TCP Port Forwarding / Tunneling ---
    if msg_type == "tunnel_probe":
        res = await tunnel_mgr.probe_tcp(str(payload.get("host", "127.0.0.1")), int(payload.get("port", 80)))
        await send_json(res)
        return

    if msg_type == "tunnel_open":
        tid = str(payload.get("tunnel_id", ""))
        target_host = str(payload.get("host", "127.0.0.1"))
        target_port = int(payload.get("port", 0))
        _track_background_task(
            bg_tasks,
            tunnel_mgr.open_tunnel(client_id, tid, target_host, target_port, send_json),
        )
        return

    if msg_type == "tunnel_data":
        await tunnel_mgr.write_tunnel(str(payload.get("tunnel_id", "")), str(payload.get("data", "")))
        return

    if msg_type == "tunnel_close":
        await tunnel_mgr.close_tunnel(str(payload.get("tunnel_id", "")))
        return

    # --- Assist Chat & Whiteboard Annotation ---
    if msg_type == "chat_message":
        text = str(payload.get("text", "")).strip()[:2000]
        if text:
            sender = str(payload.get("sender", "控制端"))[:40]
            logger.info("[Assist Chat] %s: %s", sender, text)
            await broadcast_json(
                {
                    "type": "chat_message",
                    "sender": sender,
                    "text": text,
                    "ts": int(time.time() * 1000),
                }
            )
        return

    if msg_type in ("annotation_stroke", "annotation_clear"):
        await broadcast_json(payload)
        return

    # --- Two-Way Clipboard ---
    if msg_type == "clipboard_get":
        loop = asyncio.get_running_loop()
        text = await loop.run_in_executor(None, _read_clipboard_safe)
        state.last_clipboard_hash = _clipboard_digest(text)
        await send_json({"type": "clipboard_data", "text": text, "auto": False})
        return

    if msg_type == "clipboard_sync":
        enabled = bool(payload.get("enabled", False))
        was_enabled = state.clipboard_sync
        state.clipboard_sync = enabled and (pyperclip is not None)
        if state.clipboard_sync and not was_enabled:
            _track_background_task(bg_tasks, _clipboard_watcher_loop(state, send_json))
        return

    if msg_type == "clipboard_set":
        text = str(payload.get("text", ""))[:MAX_CLIPBOARD_CHARS]
        if pyperclip is not None and text:
            state.last_clipboard_hash = _clipboard_digest(text)
            try:
                pyperclip.copy(text)
            except Exception as exc:
                logger.debug("Clipboard copy failed: %s", exc)
        return

    # --- File Manager & Transfer Commands ---
    if msg_type == "file_list":
        try:
            res = file_mgr.list_dir(str(payload.get("path", "")))
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_mkdir":
        try:
            res = file_mgr.mkdir(str(payload.get("dir", "")), str(payload.get("name", "")))
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_rename":
        try:
            res = file_mgr.rename_item(str(payload.get("path", "")), str(payload.get("new_name", "")))
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_delete":
        try:
            res = file_mgr.delete_item(str(payload.get("path", "")))
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_upload_start":
        try:
            res = file_mgr.start_upload(
                str(payload.get("dir", "")),
                str(payload.get("filename", "")),
                int(payload.get("size", 0)),
                owner_id=client_id,
                resume=bool(payload.get("resume", False)),
            )
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_upload_chunk":
        try:
            res = file_mgr.write_upload_chunk(
                str(payload.get("transfer_id", "")),
                str(payload.get("data", "")),
            )
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_upload_finish":
        try:
            res = file_mgr.finish_upload(str(payload.get("transfer_id", "")))
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_upload_abort":
        file_mgr.abort_upload(str(payload.get("transfer_id", "")), keep_part=False)
        return

    if msg_type == "file_download_ticket_request":
        if not is_direct_mode:
            await send_json({"type": "file_download_ticket", "supported": False, "path": str(payload.get("path", ""))})
            return
        try:
            res = file_mgr.create_download_ticket(str(payload.get("path", "")))
            res["supported"] = True
            await send_json(res)
        except Exception as exc:
            await send_json({"type": "file_error", "message": str(exc)})
        return

    if msg_type == "file_download_request":
        rel_path = str(payload.get("path", ""))

        async def _run_download() -> None:
            try:
                await file_mgr.stream_download(rel_path, send_json)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await send_json({"type": "file_error", "message": str(exc)})

        _track_background_task(bg_tasks, _run_download())
        return

    # --- Remote Terminal ---
    if msg_type == "terminal_exec":
        if not terminal_enabled:
            await send_json(
                {
                    "type": "terminal_result",
                    "cmd": str(payload.get("cmd", "")),
                    "cwd": str(state.terminal_cwd),
                    "stdout": "",
                    "stderr": "被控端已禁用远程终端 (--disable-terminal)",
                    "returncode": 1,
                }
            )
            return

        cmd_str = str(payload.get("cmd", ""))

        async def _run_term() -> None:
            try:
                res = await run_terminal_command(cmd_str, state)
                await send_json(res)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await send_json(
                    {
                        "type": "terminal_result",
                        "cmd": cmd_str,
                        "cwd": str(state.terminal_cwd),
                        "stdout": "",
                        "stderr": str(exc),
                        "returncode": 1,
                    }
                )

        _track_background_task(bg_tasks, _run_term())
        return

    try:
        controller.handle_event(payload)
    except Exception as exc:
        logger.debug("Ignoring input event error (%s): %s", msg_type, exc)


@web.middleware
async def direct_cors_middleware(request: web.Request, handler):
    origin = request.headers.get("Origin", "")
    is_local_api = request.path.startswith("/api/local-")

    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)

    if is_local_api:
        if origin and is_allowed_local_origin(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    elif request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def _attach_local_control_routes(app: web.Application, host_cfg: HostRuntimeConfig) -> None:
    def _require_loopback(request: web.Request) -> None:
        if not is_direct_loopback_request(request.remote, request.headers):
            raise web.HTTPForbidden(text="Local control API is restricted to 127.0.0.1")
        origin = request.headers.get("Origin")
        if not is_allowed_local_origin(origin):
            raise web.HTTPForbidden(text="Disallowed origin for local control API")

    async def local_info_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        return web.json_response(host_cfg.to_local_info())

    async def local_refresh_pwd_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        persist = False
        try:
            body = await request.json()
            if isinstance(body, dict):
                persist = bool(body.get("persist", False))
        except Exception:
            pass
        host_cfg.refresh_password(persist=persist)
        return web.json_response(host_cfg.to_local_info())

    async def local_toggle_accept_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        enabled = not host_cfg.accepting_connections
        try:
            body = await request.json()
            if isinstance(body, dict) and "enabled" in body:
                enabled = bool(body["enabled"])
        except Exception:
            pass
        host_cfg.set_accepting(enabled)
        return web.json_response(host_cfg.to_local_info())

    async def local_wol_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        body = await request.json()
        mac = send_wol_magic_packet(
            str(body.get("mac", "")),
            broadcast=str(body.get("broadcast", "255.255.255.255")),
            port=int(body.get("port", 9)),
        )
        return web.json_response({"ok": True, "mac": mac, "message": f"已发送 WOL 唤醒包至 {mac}"})

    async def local_shutdown_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        logger.info("Received loopback shutdown request; exiting host agent cleanly.")

        async def _exit_soon() -> None:
            await asyncio.sleep(0.15)
            os._exit(0)

        asyncio.create_task(_exit_soon())
        return web.json_response({"ok": True})

    async def local_ws_proxy_handler(request: web.Request) -> web.WebSocketResponse:
        """Loopback-only WebSocket proxy so macOS WKWebView (tauri://) can connect to ws:// relays cleanly."""
        _require_loopback(request)
        target = request.query.get("target", "").strip()
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
            raise web.HTTPBadRequest(text="Invalid target WebSocket URL")

        client_ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=20)
        await client_ws.prepare(request)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                    target,
                    max_msg_size=16 * 1024 * 1024,
                    heartbeat=20,
                    timeout=10,
                ) as upstream_ws:
                    async def _c2u() -> None:
                        async for msg in client_ws:
                            if msg.type == WSMsgType.TEXT:
                                await upstream_ws.send_str(msg.data)
                            elif msg.type == WSMsgType.BINARY:
                                await upstream_ws.send_bytes(msg.data)
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                                break

                    async def _u2c() -> None:
                        async for msg in upstream_ws:
                            if msg.type == WSMsgType.TEXT:
                                await client_ws.send_str(msg.data)
                            elif msg.type == WSMsgType.BINARY:
                                await client_ws.send_bytes(msg.data)
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                                break

                    t1 = asyncio.create_task(_c2u())
                    t2 = asyncio.create_task(_u2c())
                    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    for task in done:
                        try:
                            task.result()
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning("Local WS proxy to %s failed: %s", target, exc)
        finally:
            if not client_ws.closed:
                await client_ws.close()
        return client_ws

    async def local_pwd_policy_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        host_cfg.set_password_policy(str(body.get("policy", "manual")))
        return web.json_response(host_cfg.to_local_info())

    async def local_lan_scan_handler(request: web.Request) -> web.Response:
        _require_loopback(request)
        loop = asyncio.get_running_loop()
        hosts = await loop.run_in_executor(None, discover_lan_hosts, 1.2, LAN_DISCOVERY_PORT)
        return web.json_response({"status": "ok", "hosts": hosts})

    app.router.add_get("/api/local-host-info", local_info_handler)
    app.router.add_post("/api/local-refresh-password", local_refresh_pwd_handler)
    app.router.add_post("/api/local-pwd-policy", local_pwd_policy_handler)
    app.router.add_get("/api/local-lan-scan", local_lan_scan_handler)
    app.router.add_post("/api/local-toggle-accept", local_toggle_accept_handler)
    app.router.add_post("/api/local-wol", local_wol_handler)
    app.router.add_post("/api/local-shutdown", local_shutdown_handler)
    app.router.add_get("/ws/proxy", local_ws_proxy_handler)


class _LanDiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, host_cfg: HostRuntimeConfig) -> None:
        self.host_cfg = host_cfg
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        if self.transport is None or data.strip() != LAN_DISCOVERY_MAGIC:
            return
        try:
            payload = build_lan_announce_payload(
                {
                    "device_id": self.host_cfg.device_id,
                    "device_id_formatted": format_device_id(self.host_cfg.device_id),
                    "hostname": socket.gethostname(),
                    "platform": platform.system(),
                    "port": self.host_cfg.port,
                    "mac": detect_primary_mac(),
                    "webrtc_available": WEBRTC_AVAILABLE,
                    "max_fps": MAX_FPS,
                }
            )
            self.transport.sendto(payload, addr)
        except Exception:
            pass


async def _start_lan_discovery_responder(host_cfg: HostRuntimeConfig) -> Optional[asyncio.DatagramTransport]:
    try:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _LanDiscoveryProtocol(host_cfg),
            local_addr=("0.0.0.0", LAN_DISCOVERY_PORT),
            allow_broadcast=True,
        )
        logger.info("LAN auto-discovery responder active on UDP :%d", LAN_DISCOVERY_PORT)
        return transport
    except OSError as exc:
        logger.debug("LAN discovery responder unavailable on UDP :%d (%s)", LAN_DISCOVERY_PORT, exc)
        return None


async def _start_loopback_control_sidecar(host_cfg: HostRuntimeConfig, port: int) -> Optional[web.AppRunner]:
    app = web.Application(middlewares=[direct_cors_middleware])
    _attach_local_control_routes(app, host_cfg)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        logger.info("Local UU Assist control API ready on http://127.0.0.1:%d", port)
        return runner
    except OSError as exc:
        logger.debug("Loopback control sidecar skipped on port %d: %s", port, exc)
        await runner.cleanup()
        return None


def create_direct_app(
    host_cfg: HostRuntimeConfig,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    tunnel_mgr: TunnelManager,
    ice_servers: List[Dict[str, Any]],
    terminal_enabled: bool = True,
) -> web.Application:
    app = web.Application(middlewares=[direct_cors_middleware])
    limiter = AuthRateLimiter()
    authed_sockets: Set[web.WebSocketResponse] = set()

    async def index_handler(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB_DIR / "index.html")

    async def manifest_handler(_request: web.Request) -> web.Response:
        manifest = WEB_DIR / "manifest.json"
        if manifest.exists():
            return web.FileResponse(manifest)
        raise web.HTTPNotFound()

    async def sw_handler(_request: web.Request) -> web.Response:
        sw = WEB_DIR / "sw.js"
        if sw.exists():
            return web.FileResponse(sw)
        raise web.HTTPNotFound()

    async def icon_handler(_request: web.Request) -> web.Response:
        icon = WEB_DIR / "icon.svg"
        if icon.exists():
            return web.FileResponse(icon)
        raise web.HTTPNotFound()

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "mode": "direct",
                "version": "3.0",
                "hostname": socket.gethostname(),
                "platform": platform.system(),
                "mac": detect_primary_mac(),
                "max_fps": MAX_FPS,
                "accepting_connections": host_cfg.accepting_connections,
                "webrtc_available": WEBRTC_AVAILABLE,
                "audio_available": AUDIO_CAPTURE_AVAILABLE,
                "terminal_enabled": terminal_enabled,
                "clipboard_available": pyperclip is not None,
            }
        )

    async def file_download_handler(request: web.Request) -> web.StreamResponse:
        """Zero-RAM HTTP streaming download authenticated by short-lived ticket."""
        ticket = request.query.get("ticket", "").strip()
        target = file_mgr.resolve_download_ticket(ticket)
        if target is None:
            raise web.HTTPForbidden(text="Invalid or expired download ticket")
        encoded_name = urllib.parse.quote(target.name)
        resp = web.FileResponse(target)
        resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_name}"
        return resp

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024, heartbeat=20)
        await ws.prepare(request)
        client_ip = extract_client_ip(request.remote, request.headers, trust_proxy=True)
        client_id = f"direct-{id(ws)}"
        state = SessionState(initial_cwd=file_mgr.root_dir)
        authed = False
        stream_task: Optional[asyncio.Task[None]] = None
        bg_tasks: Set[asyncio.Task[Any]] = set()

        async def send_json(data: Dict[str, Any]) -> None:
            if not ws.closed:
                await ws.send_json(data)

        async def broadcast_json(data: Dict[str, Any]) -> None:
            for sock in list(authed_sockets):
                if not sock.closed:
                    try:
                        await sock.send_json(data)
                    except Exception:
                        pass

        async def jpeg_loop() -> None:
            loop = asyncio.get_running_loop()
            last_digest: Optional[bytes] = None
            last_sent_ts = 0.0
            last_err_ts = 0.0
            while state.jpeg_streaming and not ws.closed:
                t0 = time.monotonic()
                force = state.force_keyframe or (t0 - last_sent_ts >= KEYFRAME_INTERVAL_SECONDS)
                state.force_keyframe = False
                try:
                    frame, last_digest = await loop.run_in_executor(
                        None,
                        capturer.grab_jpeg_if_changed,
                        state.scale,
                        state.effective_quality(),
                        last_digest,
                        force,
                        state.max_height,
                    )
                    if frame is not None:
                        await ws.send_bytes(frame)
                        last_sent_ts = time.monotonic()
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if ws.closed:
                        break
                    logger.warning("Screen capture error (direct): %s", exc)
                    if t0 - last_err_ts >= 4.0:
                        last_err_ts = t0
                        try:
                            await send_json({"type": "capture_error", "message": str(exc)})
                        except Exception:
                            break
                    await asyncio.sleep(1.0)
                    continue
                elapsed = time.monotonic() - t0
                await asyncio.sleep(max(0.002, (1.0 / state.fps) - elapsed))

        def ensure_jpeg_loop() -> None:
            nonlocal stream_task
            if stream_task is None or stream_task.done():
                stream_task = asyncio.create_task(jpeg_loop())

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue

                if payload.get("type") == "auth":
                    if not host_cfg.accepting_connections:
                        await send_json(
                            {"type": "auth_result", "ok": False, "message": "被控端已关闭「允许被远程协助」"}
                        )
                        continue
                    if limiter.is_blocked(client_ip):
                        await send_json(
                            {"type": "auth_result", "ok": False, "message": "尝试次数过多，请 1 分钟后再试"}
                        )
                        continue
                    host_cfg.maybe_rotate_if_due()
                    if verify_password(str(payload.get("password", "")), host_cfg.password):
                        limiter.reset(client_ip)
                        authed = True
                        authed_sockets.add(ws)
                        await send_json(
                            {
                                "type": "auth_result",
                                "ok": True,
                                "hostname": socket.gethostname(),
                                "platform": platform.system(),
                                "mac": detect_primary_mac(),
                                "monitors": capturer.list_monitors(),
                                "active_monitor": capturer.monitor_index,
                                "max_fps": MAX_FPS,
                                "presets": QUALITY_PRESETS,
                                "webrtc_available": WEBRTC_AVAILABLE,
                                "audio_available": AUDIO_CAPTURE_AVAILABLE,
                                "terminal_enabled": terminal_enabled,
                                "clipboard_available": pyperclip is not None,
                                "input_permission": check_macos_accessibility_permission(),
                                "http_download_supported": True,
                                "cwd": str(state.terminal_cwd),
                                "ice_servers": ice_servers,
                            }
                        )
                        if not WEBRTC_AVAILABLE:
                            state.jpeg_streaming = True
                            state.force_keyframe = True
                            ensure_jpeg_loop()
                    else:
                        limiter.record_failure(client_ip)
                        await send_json({"type": "auth_result", "ok": False, "message": "访问密码或验证码错误"})
                    continue

                if not authed:
                    await send_json({"type": "error", "message": "未认证连接"})
                    continue

                await dispatch_authenticated_message(
                    payload,
                    client_id,
                    state,
                    capturer,
                    controller,
                    webrtc_mgr,
                    file_mgr,
                    tunnel_mgr,
                    send_json,
                    broadcast_json,
                    ensure_jpeg_loop,
                    bg_tasks,
                    terminal_enabled=terminal_enabled,
                    is_direct_mode=True,
                )
        finally:
            authed_sockets.discard(ws)
            state.jpeg_streaming = False
            state.clipboard_sync = False
            if stream_task is not None:
                stream_task.cancel()
            for task in list(bg_tasks):
                task.cancel()
            controller.release_all()
            file_mgr.abort_client_uploads(client_id)
            await tunnel_mgr.close_client_tunnels(client_id)
            await webrtc_mgr.close_client(client_id)
            if authed and not authed_sockets:
                _PRIVACY_CURTAIN.close()
                host_cfg.on_session_disconnected()
                if state.auto_lock_on_disconnect:
                    execute_power_action("lock")
        return ws

    app.router.add_get("/", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/sw.js", sw_handler)
    app.router.add_get("/icon.svg", icon_handler)
    app.router.add_get("/api/health", health_handler)
    app.router.add_get("/api/file-download", file_download_handler)
    app.router.add_get("/ws/client", ws_handler)
    _attach_local_control_routes(app, host_cfg)
    if WEB_DIR.exists():
        app.router.add_static("/static/", WEB_DIR)
    return app


async def run_direct_server(
    host: str,
    port: int,
    host_cfg: HostRuntimeConfig,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    tunnel_mgr: TunnelManager,
    ice_servers: List[Dict[str, Any]],
    terminal_enabled: bool = True,
) -> None:
    app = create_direct_app(
        host_cfg=host_cfg,
        capturer=capturer,
        controller=controller,
        webrtc_mgr=webrtc_mgr,
        file_mgr=file_mgr,
        tunnel_mgr=tunnel_mgr,
        ice_servers=ice_servers,
        terminal_enabled=terminal_enabled,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    lan_transport = await _start_lan_discovery_responder(host_cfg)
    host_cfg.print_startup_banner()
    try:
        await asyncio.Event().wait()
    finally:
        if lan_transport is not None:
            lan_transport.close()


async def run_relay_agent(
    relay_url: str,
    host_cfg: HostRuntimeConfig,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    tunnel_mgr: TunnelManager,
    ice_servers: List[Dict[str, Any]],
    relay_token: str = "",
    terminal_enabled: bool = True,
    enable_local_api: bool = True,
    local_api_port: int = 8765,
) -> None:
    limiter = AuthRateLimiter()
    sep = "&" if "?" in relay_url else "?"
    encoded_id = urllib.parse.quote(host_cfg.device_id, safe="")
    full_url = f"{relay_url}{sep}device_id={encoded_id}"
    headers = {"X-Relay-Token": relay_token} if relay_token else {}

    sidecar: Optional[web.AppRunner] = None
    if enable_local_api:
        sidecar = await _start_loopback_control_sidecar(host_cfg, local_api_port)
    lan_transport = await _start_lan_discovery_responder(host_cfg)

    host_cfg.print_startup_banner()
    try:
        while True:
            try:
                async with aiohttp.ClientSession() as session:
                    logger.info("Connecting to relay: %s", full_url)
                    async with session.ws_connect(
                        full_url,
                        headers=headers,
                        heartbeat=20,
                        max_msg_size=8 * 1024 * 1024,
                    ) as ws:
                        # Announce rich device metadata to relay Cloud Device Registry
                        await ws.send_json(
                            {
                                "type": "host_hello",
                                "device_id": host_cfg.device_id,
                                "hostname": socket.gethostname(),
                                "platform": platform.system(),
                                "mac": detect_primary_mac(),
                                "max_fps": MAX_FPS,
                                "webrtc_available": WEBRTC_AVAILABLE,
                                "audio_available": AUDIO_CAPTURE_AVAILABLE,
                            }
                        )
                        host_cfg.set_relay_status(True, "")
                        logger.info("Connected to relay as '%s'", host_cfg.device_id)
                        active_ice_servers: List[Dict[str, Any]] = list(ice_servers)
                        authed_clients: set[str] = set()
                        client_states: Dict[str, SessionState] = {}
                        client_tasks: Dict[str, Set[asyncio.Task[Any]]] = {}
                        stream_task: Optional[asyncio.Task[None]] = None

                        def active_jpeg_state() -> Optional[SessionState]:
                            for cid in authed_clients:
                                st = client_states.get(cid)
                                if st is not None and st.jpeg_streaming:
                                    return st
                            return None

                        async def jpeg_loop() -> None:
                            loop = asyncio.get_running_loop()
                            last_digest: Optional[bytes] = None
                            last_sent_ts = 0.0
                            last_err_ts = 0.0
                            while not ws.closed:
                                st = active_jpeg_state()
                                if st is None:
                                    break
                                t0 = time.monotonic()
                                force = any(
                                    s.force_keyframe for s in client_states.values() if s.jpeg_streaming
                                ) or (t0 - last_sent_ts >= KEYFRAME_INTERVAL_SECONDS)
                                for s in client_states.values():
                                    s.force_keyframe = False
                                try:
                                    frame, last_digest = await loop.run_in_executor(
                                        None,
                                        capturer.grab_jpeg_if_changed,
                                        st.scale,
                                        st.effective_quality(),
                                        last_digest,
                                        force,
                                        st.max_height,
                                    )
                                    if frame is not None:
                                        await ws.send_bytes(frame)
                                        last_sent_ts = time.monotonic()
                                except asyncio.CancelledError:
                                    break
                                except Exception as exc:
                                    if ws.closed:
                                        break
                                    logger.warning("Screen capture error (relay): %s", exc)
                                    if t0 - last_err_ts >= 4.0:
                                        last_err_ts = t0
                                        try:
                                            await broadcast_to_all({"type": "capture_error", "message": str(exc)})
                                        except Exception:
                                            break
                                    await asyncio.sleep(1.0)
                                    continue
                                elapsed = time.monotonic() - t0
                                await asyncio.sleep(max(0.002, (1.0 / st.fps) - elapsed))

                        def ensure_jpeg_loop() -> None:
                            nonlocal stream_task
                            if active_jpeg_state() is not None and (stream_task is None or stream_task.done()):
                                stream_task = asyncio.create_task(jpeg_loop())

                        async def broadcast_to_all(data: Dict[str, Any]) -> None:
                            if not ws.closed:
                                out = dict(data)
                                out.pop("_client_id", None)
                                await ws.send_json(out)

                        try:
                            async for msg in ws:
                                if msg.type != WSMsgType.TEXT:
                                    continue
                                try:
                                    payload = json.loads(msg.data)
                                except json.JSONDecodeError:
                                    continue

                                msg_type = payload.get("type")
                                if msg_type == "relay_config":
                                    pushed_ice = payload.get("ice_servers")
                                    if isinstance(pushed_ice, list) and pushed_ice:
                                        active_ice_servers = merge_ice_servers(pushed_ice, ice_servers)
                                        webrtc_mgr.ice_servers = active_ice_servers
                                        logger.info(
                                            "Updated WebRTC ICE/TURN servers from relay (%d entries)",
                                            len(active_ice_servers),
                                        )
                                    continue

                                # Relay server can ask an online host to broadcast a WOL packet on its LAN
                                if msg_type == "relay_wol_proxy":
                                    try:
                                        send_wol_magic_packet(
                                            str(payload.get("mac", "")),
                                            broadcast=str(payload.get("broadcast", "255.255.255.255")),
                                            port=int(payload.get("port", 9)),
                                        )
                                    except Exception as exc:
                                        logger.warning("Relay WOL proxy failed: %s", exc)
                                    continue

                                client_id = str(payload.get("_client_id", "default"))

                                async def send_to_client(data: Dict[str, Any], cid: str = client_id) -> None:
                                    if not ws.closed:
                                        out = dict(data)
                                        out["_client_id"] = cid
                                        await ws.send_json(out)

                                if msg_type == "client_disconnected":
                                    was_authed = client_id in authed_clients
                                    authed_clients.discard(client_id)
                                    removed = client_states.pop(client_id, None)
                                    should_lock = False
                                    if removed is not None:
                                        removed.clipboard_sync = False
                                        should_lock = removed.auto_lock_on_disconnect
                                    for task in list(client_tasks.pop(client_id, set())):
                                        task.cancel()
                                    controller.release_all()
                                    file_mgr.abort_client_uploads(client_id)
                                    await tunnel_mgr.close_client_tunnels(client_id)
                                    await webrtc_mgr.close_client(client_id)
                                    if was_authed and not authed_clients:
                                        _PRIVACY_CURTAIN.close()
                                        host_cfg.on_session_disconnected()
                                        if should_lock:
                                            execute_power_action("lock")
                                    continue

                                if msg_type == "pause_stream":
                                    for st in client_states.values():
                                        st.jpeg_streaming = False
                                    continue

                                if msg_type == "auth":
                                    if not host_cfg.accepting_connections:
                                        await send_to_client(
                                            {"type": "auth_result", "ok": False, "message": "被控端已关闭「允许被远程协助」"}
                                        )
                                        continue
                                    client_ip = str(payload.get("client_ip", "relay-client"))
                                    if limiter.is_blocked(client_ip):
                                        await send_to_client(
                                            {"type": "auth_result", "ok": False, "message": "尝试次数过多，请稍后再试"}
                                        )
                                        continue
                                    host_cfg.maybe_rotate_if_due()
                                    if verify_password(str(payload.get("password", "")), host_cfg.password):
                                        limiter.reset(client_ip)
                                        authed_clients.add(client_id)
                                        st = client_states.setdefault(
                                            client_id, SessionState(initial_cwd=file_mgr.root_dir)
                                        )
                                        client_tasks.setdefault(client_id, set())
                                        await send_to_client(
                                            {
                                                "type": "auth_result",
                                                "ok": True,
                                                "hostname": socket.gethostname(),
                                                "platform": platform.system(),
                                                "mac": detect_primary_mac(),
                                                "monitors": capturer.list_monitors(),
                                                "active_monitor": capturer.monitor_index,
                                                "max_fps": MAX_FPS,
                                                "presets": QUALITY_PRESETS,
                                                "webrtc_available": WEBRTC_AVAILABLE,
                                                "audio_available": AUDIO_CAPTURE_AVAILABLE,
                                                "terminal_enabled": terminal_enabled,
                                                "clipboard_available": pyperclip is not None,
                                                "input_permission": check_macos_accessibility_permission(),
                                                "http_download_supported": False,
                                                "cwd": str(st.terminal_cwd),
                                                "ice_servers": active_ice_servers,
                                            }
                                        )
                                        if not WEBRTC_AVAILABLE:
                                            st.jpeg_streaming = True
                                            st.force_keyframe = True
                                            ensure_jpeg_loop()
                                    else:
                                        limiter.record_failure(client_ip)
                                        await send_to_client(
                                            {"type": "auth_result", "ok": False, "message": "访问密码或验证码错误"}
                                        )
                                    continue

                                if client_id not in authed_clients:
                                    await send_to_client({"type": "error", "message": "未认证连接"})
                                    continue

                                st = client_states.setdefault(
                                    client_id, SessionState(initial_cwd=file_mgr.root_dir)
                                )
                                bg_tasks = client_tasks.setdefault(client_id, set())
                                await dispatch_authenticated_message(
                                    payload,
                                    client_id,
                                    st,
                                    capturer,
                                    controller,
                                    webrtc_mgr,
                                    file_mgr,
                                    tunnel_mgr,
                                    send_to_client,
                                    broadcast_to_all,
                                    ensure_jpeg_loop,
                                    bg_tasks,
                                    terminal_enabled=terminal_enabled,
                                    is_direct_mode=False,
                                )
                        finally:
                            host_cfg.set_relay_status(False, "")
                            for st in client_states.values():
                                st.jpeg_streaming = False
                                st.clipboard_sync = False
                            if stream_task is not None:
                                stream_task.cancel()
                            for tasks in client_tasks.values():
                                for task in list(tasks):
                                    task.cancel()
                            controller.release_all()
                            file_mgr.cleanup_all()
                            await tunnel_mgr.close_all()
                            await webrtc_mgr.close_all()
            except Exception as exc:
                host_cfg.set_relay_status(False, str(exc))
                logger.warning("Relay connection lost (%s). Reconnecting in 5s...", exc)
                await asyncio.sleep(5)
    finally:
        if lan_transport is not None:
            lan_transport.close()
        if sidecar is not None:
            await sidecar.cleanup()


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(
        description="OmniDesk v3.0 Host Agent — run with zero arguments for UU-style auto ID/password!"
    )
    mode = parser.add_mutually_exclusive_group(required=False)
    mode.add_argument("--direct", action="store_true", help="Embedded Web/WS server (default if --relay is omitted)")
    mode.add_argument("--relay", type=str, help="Relay WebSocket URL (e.g. wss://remote.example.com/ws/host)")

    parser.add_argument("--host", default="0.0.0.0", help="Bind address for direct mode (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Port for direct mode / local control API (default: 8765)")
    parser.add_argument("--device-id", default="", help="Custom Device ID (empty = auto 9-digit UU-style ID)")
    parser.add_argument(
        "--relay-token",
        default=os.environ.get("OMNIDESK_RELAY_TOKEN", ""),
        help="Shared secret for relay registration (or set OMNIDESK_RELAY_TOKEN env var)",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("OMNIDESK_PASSWORD", ""),
        help="Access password (empty = auto-generate & save in ~/.omnidesk/host_config.json)",
    )
    parser.add_argument("--temp-password", action="store_true", help="Generate one-time temporary password")
    parser.add_argument("--rotate-password", action="store_true", help="Regenerate and persist new permanent password")
    parser.add_argument("--config-path", default="", help="Custom path for host_config.json")
    parser.add_argument("--file-root", default=str(Path.home()), help="Sandboxed root directory for file manager")
    parser.add_argument("--disable-terminal", action="store_true", help="Disable remote shell execution")
    parser.add_argument("--no-local-api", action="store_true", help="Disable loopback control sidecar in relay mode")
    parser.add_argument("--stun", action="append", help=f"STUN server URL (default: {DEFAULT_STUN_URL})")
    parser.add_argument("--turn", action="append", help="TURN spec: turn:host:port|username|credential")
    args = parser.parse_args()

    cfg_path = Path(args.config_path).expanduser() if args.config_path else default_host_config_path()
    creds = load_or_create_host_credentials(
        config_path=cfg_path,
        explicit_device_id=args.device_id,
        explicit_password=args.password,
        temp_password=args.temp_password,
        rotate_password=args.rotate_password,
    )

    is_relay = bool(args.relay)
    host_cfg = HostRuntimeConfig(
        mode="relay" if is_relay else "direct",
        device_id=creds["device_id"],
        password=creds["password"],
        password_source=creds["password_source"],
        port=args.port,
        relay_ws_url=args.relay or "",
        config_path=cfg_path,
        password_policy=creds.get("password_policy", "manual"),
        password_updated_at=creds.get("password_updated_at"),
    )

    stun_specs = list(args.stun or []) + parse_ice_env_specs(os.environ.get("OMNIDESK_STUN_URLS"))
    turn_specs = list(args.turn or []) + parse_ice_env_specs(os.environ.get("OMNIDESK_TURN_URLS"))
    ice_servers = parse_ice_servers(stun_specs or None, turn_specs or None)
    if platform.system() == "Darwin":
        if not check_macos_screen_permission():
            logger.warning(
                "macOS Screen Recording permission not granted yet; requesting system access..."
            )
            request_macos_screen_permission()
        if not check_macos_accessibility_permission():
            logger.warning(
                "macOS Accessibility permission not granted yet; mouse/keyboard control requires Accessibility access!"
            )
            request_macos_accessibility_permission()
    capturer = ScreenCapturer()
    controller = InputController(capturer)
    webrtc_mgr = WebRTCSessionManager(capturer, controller, ice_servers)
    file_mgr = FileTransferManager(Path(args.file_root))
    tunnel_mgr = TunnelManager()
    terminal_enabled = not args.disable_terminal

    try:
        if not is_relay:
            asyncio.run(
                run_direct_server(
                    args.host,
                    args.port,
                    host_cfg,
                    capturer,
                    controller,
                    webrtc_mgr,
                    file_mgr,
                    tunnel_mgr,
                    ice_servers,
                    terminal_enabled=terminal_enabled,
                )
            )
        else:
            asyncio.run(
                run_relay_agent(
                    args.relay,
                    host_cfg,
                    capturer,
                    controller,
                    webrtc_mgr,
                    file_mgr,
                    tunnel_mgr,
                    ice_servers,
                    relay_token=args.relay_token,
                    terminal_enabled=terminal_enabled,
                    enable_local_api=not args.no_local_api,
                    local_api_port=args.port,
                )
            )
    except KeyboardInterrupt:
        logger.info("OmniDesk v3.0 Host stopped.")
    finally:
        _PRIVACY_CURTAIN.close()
        controller.release_all()
        file_mgr.cleanup_all()


if __name__ == "__main__":
    main()
