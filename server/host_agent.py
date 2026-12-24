#!/usr/bin/env python3
"""OmniDesk v2.2 Cross-Platform Host Agent (WebRTC + Smart Adaptive JPEG + Full File Manager + Two-Way Clipboard + Terminal)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import platform
import shlex
import shutil
import socket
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
from protocol import (
    AuthRateLimiter,
    DEFAULT_FPS,
    DEFAULT_QUALITY,
    DEFAULT_SCALE,
    DEFAULT_STUN_URL,
    MAX_CLIPBOARD_CHARS,
    MAX_TERMINAL_OUTPUT_BYTES,
    TERMINAL_TIMEOUT_SECONDS,
    clamp_stream_config,
    compute_adaptive_quality,
    extract_client_ip,
    parse_ice_servers,
    verify_password,
)
from webrtc_engine import WEBRTC_AVAILABLE, WebRTCSessionManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnidesk.host")

WEB_DIR = Path(__file__).resolve().parent / "web"
KEYFRAME_INTERVAL_SECONDS = 2.0

try:
    import mss
except ImportError:
    mss = None  # type: ignore

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore

try:
    from pynput.keyboard import Controller as KeyboardController, Key
    from pynput.mouse import Button, Controller as MouseController
except ImportError:
    KeyboardController = None  # type: ignore
    MouseController = None  # type: ignore
    Key = None  # type: ignore
    Button = None  # type: ignore

try:
    import pyperclip
except ImportError:
    pyperclip = None  # type: ignore


class ScreenCapturer:
    """Thread-safe cross-platform screen capture with fast frame-change deduplication and smart subsampling."""

    def __init__(self) -> None:
        if mss is None:
            raise RuntimeError("Missing dependency 'mss'. Run: pip install -r requirements-host.txt")
        self._tls = threading.local()
        self.monitor_index = 1
        self._monitors_cache = self._get_sct().monitors

    def _get_sct(self) -> Any:
        """Return a per-thread mss instance (required for Windows GDI thread safety)."""
        sct = getattr(self._tls, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._tls.sct = sct
        return sct

    def list_monitors(self) -> list[dict[str, int]]:
        sct = self._get_sct()
        self._monitors_cache = sct.monitors
        monitors = []
        for idx, mon in enumerate(sct.monitors):
            if idx == 0 and len(sct.monitors) > 1:
                continue
            monitors.append(
                {
                    "index": idx,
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

    def _shot_to_pil(self, shot: Any, scale: float) -> Image.Image:
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if scale < 0.99:
            new_w = max(320, int(img.width * scale))
            new_h = max(180, int(img.height * scale))
            # Ensure even dimensions for H.264 / YUV420p encoders
            new_w -= new_w % 2
            new_h -= new_h % 2
            img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)
        else:
            even_w = img.width - (img.width % 2)
            even_h = img.height - (img.height % 2)
            if even_w != img.width or even_h != img.height:
                img = img.crop((0, 0, even_w, even_h))
        return img

    def _fast_shot_digest(self, shot: Any, scale: float, quality: int) -> bytes:
        """Sample raw BGRA buffer with stride to detect screen updates in <1ms."""
        h = hashlib.blake2b(digest_size=16)
        h.update(f"{self.monitor_index}:{shot.size}:{scale:.2f}:{quality}".encode("ascii"))
        mv = memoryview(shot.bgra)
        # Stride 256 bytes (~64 pixels) catches cursor, typing, and window changes with minimal CPU
        h.update(mv[::256])
        return h.digest()

    def _encode_jpeg(self, img: Image.Image, quality: int) -> bytes:
        buf = io.BytesIO()
        # High quality >= 85 uses 4:4:4 subsampling=0 for crisp text/code; lower uses 4:2:0 for smaller payloads
        subsampling = 0 if quality >= 85 else 2
        img.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=False)
        return buf.getvalue()

    def grab_jpeg(self, scale: float, quality: int) -> bytes:
        sct = self._get_sct()
        mon = self.current_monitor()
        shot = sct.grab(mon)
        img = self._shot_to_pil(shot, scale)
        return self._encode_jpeg(img, quality)

    def grab_jpeg_if_changed(
        self,
        scale: float,
        quality: int,
        last_digest: Optional[bytes],
        force: bool = False,
    ) -> Tuple[Optional[bytes], bytes]:
        """Skip JPEG encoding and network transmission when screen content is unchanged."""
        sct = self._get_sct()
        mon = self.current_monitor()
        shot = sct.grab(mon)
        digest = self._fast_shot_digest(shot, scale, quality)
        if not force and last_digest is not None and digest == last_digest:
            return None, digest
        img = self._shot_to_pil(shot, scale)
        return self._encode_jpeg(img, quality), digest

    def grab_rgb_array(self, scale: float) -> Any:
        sct = self._get_sct()
        mon = self.current_monitor()
        shot = sct.grab(mon)
        img = self._shot_to_pil(shot, scale)
        if np is None:
            raise RuntimeError("Missing 'numpy' for WebRTC video frames.")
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
    """Cross-platform mouse & keyboard injector with stuck-key prevention and event.code fallback."""

    def __init__(self, capturer: ScreenCapturer) -> None:
        if MouseController is None or KeyboardController is None:
            raise RuntimeError("Missing dependency 'pynput'. Run: pip install -r requirements-host.txt")
        self.mouse = MouseController()
        self.keyboard = KeyboardController()
        self.capturer = capturer
        self.is_macos = platform.system() == "Darwin"
        self._lock = threading.Lock()
        self._pressed_keys: set[Any] = set()
        self._pressed_buttons: set[Any] = set()
        self._modifier_keys = {Key.ctrl, Key.alt, Key.cmd, Key.shift}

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
        """Release all tracked held keys and mouse buttons (prevents stuck modifiers on blur/disconnect)."""
        with self._lock:
            for k in list(self._pressed_keys):
                try:
                    self.keyboard.release(k)
                except Exception:
                    pass
            self._pressed_keys.clear()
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
        if kind == "mouse_move":
            self.mouse.position = self._to_abs(payload["x"], payload["y"])
        elif kind == "mouse_down":
            self.mouse.position = self._to_abs(payload["x"], payload["y"])
            btn = self.button_map.get(payload.get("button", "left"), Button.left)
            with self._lock:
                self._pressed_buttons.add(btn)
            self.mouse.press(btn)
        elif kind == "mouse_up":
            self.mouse.position = self._to_abs(payload["x"], payload["y"])
            btn = self.button_map.get(payload.get("button", "left"), Button.left)
            with self._lock:
                self._pressed_buttons.discard(btn)
            self.mouse.release(btn)
        elif kind == "mouse_click":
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
        # When Ctrl/Alt/Cmd is pressed (or IME is active), physical `event.code` is far more reliable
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
        self.fps = DEFAULT_FPS
        self.quality = DEFAULT_QUALITY
        self.scale = DEFAULT_SCALE
        self.adaptive_quality = True
        self.last_rtt_ms = 0.0
        self.jpeg_streaming = False
        self.force_keyframe = True
        self.clipboard_sync = False
        self.last_clipboard_hash = ""
        self.terminal_cwd = (initial_cwd or Path.home()).resolve()

    def effective_quality(self) -> int:
        if self.adaptive_quality:
            return compute_adaptive_quality(self.quality, self.last_rtt_ms)
        return self.quality


def collect_host_stats(file_root: Path) -> Dict[str, Any]:
    """Collect lightweight host diagnostics using Python stdlib only."""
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
        "cpu_count": os.cpu_count() or 1,
        "load_avg": load_avg,
        "disk_free_bytes": disk.free,
        "disk_total_bytes": disk.total,
        "python_version": platform.python_version(),
        "webrtc_available": WEBRTC_AVAILABLE,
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
    """Execute a shell command asynchronously with per-session cwd persistence and safety caps."""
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
    """Poll host clipboard when client enables two-way sync and push external changes."""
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
    send_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
    ensure_jpeg_loop: Callable[[], None],
    bg_tasks: Set[asyncio.Task[Any]],
    terminal_enabled: bool = True,
) -> None:
    """Unified handler for WebRTC signaling, file CRUD/transfer, clipboard, stats, terminal, and input events."""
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
        await send_json(collect_host_stats(file_mgr.root_dir))
        return

    if msg_type == "request_keyframe":
        state.force_keyframe = True
        return

    if msg_type == "config":
        state.fps, state.quality, state.scale = clamp_stream_config(
            payload.get("fps", state.fps),
            payload.get("quality", state.quality),
            payload.get("scale", state.scale),
        )
        if "adaptive_quality" in payload:
            state.adaptive_quality = bool(payload["adaptive_quality"])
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
        reply = await webrtc_mgr.handle_offer(
            client_id=client_id,
            sdp=str(payload.get("sdp", "")),
            sdp_type=str(payload.get("sdp_type", "offer")),
            get_config=lambda: (state.fps, state.scale),
            send_signal=send_json,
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
        file_mgr.abort_upload(str(payload.get("transfer_id", "")))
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

    # Fallback: mouse / keyboard / shortcut events
    try:
        controller.handle_event(payload)
    except Exception as exc:
        logger.debug("Ignoring input event error (%s): %s", msg_type, exc)


@web.middleware
async def direct_cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    if request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def create_direct_app(
    password: str,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    ice_servers: List[Dict[str, Any]],
    terminal_enabled: bool = True,
) -> web.Application:
    app = web.Application(middlewares=[direct_cors_middleware])
    limiter = AuthRateLimiter()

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
                "version": "2.2",
                "hostname": socket.gethostname(),
                "platform": platform.system(),
                "webrtc_available": WEBRTC_AVAILABLE,
                "terminal_enabled": terminal_enabled,
                "clipboard_available": pyperclip is not None,
            }
        )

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

        async def jpeg_loop() -> None:
            loop = asyncio.get_running_loop()
            last_digest: Optional[bytes] = None
            last_sent_ts = 0.0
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
                    )
                    if frame is not None:
                        await ws.send_bytes(frame)
                        last_sent_ts = time.monotonic()
                except asyncio.CancelledError:
                    break
                except Exception:
                    break
                elapsed = time.monotonic() - t0
                await asyncio.sleep(max(0.005, (1.0 / state.fps) - elapsed))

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
                    if limiter.is_blocked(client_ip):
                        await send_json(
                            {"type": "auth_result", "ok": False, "message": "尝试次数过多，请 1 分钟后再试"}
                        )
                        continue
                    if verify_password(str(payload.get("password", "")), password):
                        limiter.reset(client_ip)
                        authed = True
                        await send_json(
                            {
                                "type": "auth_result",
                                "ok": True,
                                "hostname": socket.gethostname(),
                                "platform": platform.system(),
                                "monitors": capturer.list_monitors(),
                                "active_monitor": capturer.monitor_index,
                                "webrtc_available": WEBRTC_AVAILABLE,
                                "terminal_enabled": terminal_enabled,
                                "clipboard_available": pyperclip is not None,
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
                        await send_json({"type": "auth_result", "ok": False, "message": "访问密码错误"})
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
                    send_json,
                    ensure_jpeg_loop,
                    bg_tasks,
                    terminal_enabled=terminal_enabled,
                )
        finally:
            state.jpeg_streaming = False
            state.clipboard_sync = False
            if stream_task is not None:
                stream_task.cancel()
            for task in list(bg_tasks):
                task.cancel()
            controller.release_all()
            file_mgr.abort_client_uploads(client_id)
            await webrtc_mgr.close_client(client_id)
        return ws

    app.router.add_get("/", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/sw.js", sw_handler)
    app.router.add_get("/icon.svg", icon_handler)
    app.router.add_get("/api/health", health_handler)
    app.router.add_get("/ws/client", ws_handler)
    if WEB_DIR.exists():
        app.router.add_static("/static/", WEB_DIR)
    return app


async def run_direct_server(
    host: str,
    port: int,
    password: str,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    ice_servers: List[Dict[str, Any]],
    terminal_enabled: bool = True,
) -> None:
    app = create_direct_app(
        password=password,
        capturer=capturer,
        controller=controller,
        webrtc_mgr=webrtc_mgr,
        file_mgr=file_mgr,
        ice_servers=ice_servers,
        terminal_enabled=terminal_enabled,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("OmniDesk v2.2 Direct Host listening on http://%s:%d", host, port)
    logger.info(
        "Platform: %s | WebRTC: %s | Terminal: %s | Clipboard: %s | File Root: %s",
        platform.system(),
        "enabled" if WEBRTC_AVAILABLE else "JPEG fallback",
        "enabled" if terminal_enabled else "disabled",
        "enabled" if pyperclip is not None else "unavailable",
        file_mgr.root_dir,
    )
    await asyncio.Event().wait()


async def run_relay_agent(
    relay_url: str,
    device_id: str,
    password: str,
    capturer: ScreenCapturer,
    controller: InputController,
    webrtc_mgr: WebRTCSessionManager,
    file_mgr: FileTransferManager,
    ice_servers: List[Dict[str, Any]],
    relay_token: str = "",
    terminal_enabled: bool = True,
) -> None:
    limiter = AuthRateLimiter()
    sep = "&" if "?" in relay_url else "?"
    encoded_id = urllib.parse.quote(device_id, safe="")
    full_url = f"{relay_url}{sep}device_id={encoded_id}"
    headers = {"X-Relay-Token": relay_token} if relay_token else {}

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
                    logger.info(
                        "Connected to relay as '%s' (WebRTC: %s | Terminal: %s | File Root: %s)",
                        device_id,
                        "enabled" if WEBRTC_AVAILABLE else "JPEG fallback",
                        "enabled" if terminal_enabled else "disabled",
                        file_mgr.root_dir,
                    )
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
                                )
                                if frame is not None:
                                    await ws.send_bytes(frame)
                                    last_sent_ts = time.monotonic()
                            except asyncio.CancelledError:
                                break
                            except Exception:
                                break
                            elapsed = time.monotonic() - t0
                            await asyncio.sleep(max(0.005, (1.0 / st.fps) - elapsed))

                    def ensure_jpeg_loop() -> None:
                        nonlocal stream_task
                        if active_jpeg_state() is not None and (stream_task is None or stream_task.done()):
                            stream_task = asyncio.create_task(jpeg_loop())

                    try:
                        async for msg in ws:
                            if msg.type != WSMsgType.TEXT:
                                continue
                            try:
                                payload = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue

                            client_id = str(payload.get("_client_id", "default"))

                            async def send_to_client(data: Dict[str, Any], cid: str = client_id) -> None:
                                if not ws.closed:
                                    out = dict(data)
                                    out["_client_id"] = cid
                                    await ws.send_json(out)

                            msg_type = payload.get("type")
                            if msg_type == "client_disconnected":
                                authed_clients.discard(client_id)
                                removed = client_states.pop(client_id, None)
                                if removed is not None:
                                    removed.clipboard_sync = False
                                for task in list(client_tasks.pop(client_id, set())):
                                    task.cancel()
                                controller.release_all()
                                file_mgr.abort_client_uploads(client_id)
                                await webrtc_mgr.close_client(client_id)
                                continue

                            if msg_type == "pause_stream":
                                for st in client_states.values():
                                    st.jpeg_streaming = False
                                continue

                            if msg_type == "auth":
                                client_ip = str(payload.get("client_ip", "relay-client"))
                                if limiter.is_blocked(client_ip):
                                    await send_to_client(
                                        {"type": "auth_result", "ok": False, "message": "尝试次数过多，请稍后再试"}
                                    )
                                    continue
                                if verify_password(str(payload.get("password", "")), password):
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
                                            "monitors": capturer.list_monitors(),
                                            "active_monitor": capturer.monitor_index,
                                            "webrtc_available": WEBRTC_AVAILABLE,
                                            "terminal_enabled": terminal_enabled,
                                            "clipboard_available": pyperclip is not None,
                                            "cwd": str(st.terminal_cwd),
                                            "ice_servers": ice_servers,
                                        }
                                    )
                                    if not WEBRTC_AVAILABLE:
                                        st.jpeg_streaming = True
                                        st.force_keyframe = True
                                        ensure_jpeg_loop()
                                else:
                                    limiter.record_failure(client_ip)
                                    await send_to_client(
                                        {"type": "auth_result", "ok": False, "message": "访问密码错误"}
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
                                send_to_client,
                                ensure_jpeg_loop,
                                bg_tasks,
                                terminal_enabled=terminal_enabled,
                            )
                    finally:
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
                        await webrtc_mgr.close_all()
        except Exception as exc:
            logger.warning("Relay connection lost (%s). Reconnecting in 5s...", exc)
            await asyncio.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDesk v2.2 Cross-Platform Host Agent")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--direct", action="store_true", help="Embedded Web/WS server (LAN/Tailscale)")
    mode.add_argument("--relay", type=str, help="Relay WebSocket URL (e.g. wss://remote.example.com/ws/host)")

    parser.add_argument("--host", default="0.0.0.0", help="Bind address for direct mode (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Port for direct mode (default: 8765)")
    parser.add_argument("--device-id", default=socket.gethostname(), help="Device ID for relay mode")
    parser.add_argument(
        "--relay-token",
        default=os.environ.get("OMNIDESK_RELAY_TOKEN", ""),
        help="Shared secret for relay registration (or set OMNIDESK_RELAY_TOKEN env var)",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("OMNIDESK_PASSWORD", ""),
        help="Access password (or set OMNIDESK_PASSWORD env var)",
    )
    parser.add_argument(
        "--file-root",
        default=str(Path.home()),
        help="Root directory exposed to remote file transfer (default: user home)",
    )
    parser.add_argument(
        "--disable-terminal",
        action="store_true",
        help="Disable the built-in remote shell execution feature",
    )
    parser.add_argument(
        "--stun",
        action="append",
        help=f"STUN server URL (repeatable; default: {DEFAULT_STUN_URL})",
    )
    parser.add_argument(
        "--turn",
        action="append",
        help="TURN server spec: turn:host:port|username|credential (repeatable)",
    )
    args = parser.parse_args()

    if not args.password:
        logger.error("Please provide --password or set OMNIDESK_PASSWORD environment variable.")
        sys.exit(1)

    ice_servers = parse_ice_servers(args.stun, args.turn)
    capturer = ScreenCapturer()
    controller = InputController(capturer)
    webrtc_mgr = WebRTCSessionManager(capturer, controller, ice_servers)
    file_mgr = FileTransferManager(Path(args.file_root))
    terminal_enabled = not args.disable_terminal

    try:
        if args.direct:
            asyncio.run(
                run_direct_server(
                    args.host,
                    args.port,
                    args.password,
                    capturer,
                    controller,
                    webrtc_mgr,
                    file_mgr,
                    ice_servers,
                    terminal_enabled=terminal_enabled,
                )
            )
        else:
            asyncio.run(
                run_relay_agent(
                    args.relay,
                    args.device_id,
                    args.password,
                    capturer,
                    controller,
                    webrtc_mgr,
                    file_mgr,
                    ice_servers,
                    relay_token=args.relay_token,
                    terminal_enabled=terminal_enabled,
                )
            )
    except KeyboardInterrupt:
        logger.info("OmniDesk v2.2 Host stopped.")
    finally:
        controller.release_all()
        file_mgr.cleanup_all()


if __name__ == "__main__":
    main()
