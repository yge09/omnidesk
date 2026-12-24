"""Shared protocol constants, security helpers, auto-credentials, IP discovery, and ICE/path utilities."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_FPS = 20
DEFAULT_QUALITY = 65
DEFAULT_SCALE = 0.85

MIN_FPS = 1
MAX_FPS = 30
MIN_QUALITY = 20
MAX_QUALITY = 95
MIN_SCALE = 0.25
MAX_SCALE = 1.0

FILE_CHUNK_SIZE = 256 * 1024  # 256 KiB binary chunk (base64 ~341 KiB per WS JSON frame)
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety cap
MAX_TERMINAL_OUTPUT_BYTES = 64 * 1024
TERMINAL_TIMEOUT_SECONDS = 30.0
MAX_CLIPBOARD_CHARS = 256 * 1024  # 256K chars safety cap for clipboard sync

DEFAULT_STUN_URL = "stun:stun.l.google.com:19302"

# Human-friendly alphabet without confusing characters (0/O/1/I/l)
_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")

_TRUSTED_PROXY_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)

_ALLOWED_LOCAL_ORIGIN_RE = re.compile(
    r"^(https?://(127\.0\.0\.1|localhost)(:\d+)?|tauri://localhost|https?://tauri\.localhost|file://)$",
    re.IGNORECASE,
)


def clamp_stream_config(fps: int, quality: int, scale: float) -> tuple[int, int, float]:
    """Clamp stream parameters to safe operating bounds."""
    safe_fps = max(MIN_FPS, min(MAX_FPS, int(fps)))
    safe_quality = max(MIN_QUALITY, min(MAX_QUALITY, int(quality)))
    safe_scale = max(MIN_SCALE, min(MAX_SCALE, float(scale)))
    return safe_fps, safe_quality, round(safe_scale, 2)


def compute_adaptive_quality(base_quality: int, rtt_ms: float) -> int:
    """Adapt JPEG quality based on measured round-trip latency (inspired by MeshCentral)."""
    q = max(MIN_QUALITY, min(MAX_QUALITY, int(base_quality)))
    if rtt_ms <= 0:
        return q
    if rtt_ms >= 350:
        return max(MIN_QUALITY, min(q, 42))
    if rtt_ms >= 220:
        return max(MIN_QUALITY, min(q, 55))
    if rtt_ms >= 130:
        return max(MIN_QUALITY, min(q, 65))
    return q


def generate_device_id() -> str:
    """Generate a 9-digit UU/RustDesk-style numeric device ID (never starts with 0)."""
    first = str(secrets.randbelow(9) + 1)
    rest = "".join(str(secrets.randbelow(10)) for _ in range(8))
    return first + rest


def format_device_id(device_id: str) -> str:
    """Format a 9-digit numeric ID as '842 910 356' for readability; leave custom IDs intact."""
    clean = re.sub(r"\s+", "", str(device_id or ""))
    if len(clean) == 9 and clean.isdigit():
        return f"{clean[:3]} {clean[3:6]} {clean[6:9]}"
    return clean


def generate_access_password(groups: int = 2, group_len: int = 4) -> str:
    """Generate a readable high-entropy access password such as 'K7M4-P9X2'."""
    parts = [
        "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(group_len))
        for _ in range(groups)
    ]
    return "-".join(parts)


def default_host_config_path() -> Path:
    return Path.home() / ".omnidesk" / "host_config.json"


def load_or_create_host_credentials(
    config_path: Optional[Path] = None,
    explicit_device_id: str = "",
    explicit_password: str = "",
    temp_password: bool = False,
    rotate_password: bool = False,
) -> Dict[str, Any]:
    """Load persistent device_id & password from disk, auto-generating any missing values."""
    path = config_path or default_host_config_path()
    stored: Dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                stored = data
        except Exception:
            stored = {}

    dirty = False
    device_id = re.sub(r"\s+", "", explicit_device_id or "") or str(stored.get("device_id", "")).strip()
    if not device_id:
        device_id = generate_device_id()
        stored["device_id"] = device_id
        dirty = True
    elif not stored.get("device_id"):
        stored["device_id"] = device_id
        dirty = True

    password_source = "saved"
    if explicit_password:
        password = explicit_password
        password_source = "cli"
    elif temp_password:
        password = generate_access_password(groups=2, group_len=4)
        password_source = "temporary"
    elif rotate_password or not str(stored.get("password", "")).strip():
        password = generate_access_password(groups=2, group_len=4)
        stored["password"] = password
        password_source = "generated"
        dirty = True
    else:
        password = str(stored["password"])

    if dirty:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass

    return {
        "device_id": device_id,
        "device_id_formatted": format_device_id(device_id),
        "password": password,
        "password_source": password_source,
        "config_path": str(path),
    }


def _collect_ipv4_candidates() -> List[str]:
    """Collect local IPv4 addresses using stdlib socket + OS interface query fallback."""
    ips: List[str] = []

    def _add(ip_str: str) -> None:
        try:
            ip = ipaddress.IPv4Address(ip_str.strip())
            if not ip.is_loopback and not ip.is_link_local and not ip.is_unspecified:
                s = str(ip)
                if s not in ips:
                    ips.append(s)
        except ValueError:
            pass

    # 1. Primary outbound interface IP (no packets actually sent on UDP connect)
    for target in (("100.100.100.100", 80), ("8.8.8.8", 80), ("192.168.1.1", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.2)
                s.connect(target)
                _add(s.getsockname()[0])
        except OSError:
            pass

    # 2. Hostname resolution
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    # 3. Interface listing via standard OS command (catches secondary LAN & Tailscale 100.x IPs)
    sys_name = platform.system()
    cmd: Optional[List[str]] = None
    if sys_name == "Darwin":
        cmd = ["ifconfig"]
    elif sys_name == "Linux":
        cmd = ["ip", "-4", "addr", "show"]
    elif sys_name == "Windows":
        cmd = ["ipconfig"]

    if cmd:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
            if proc.returncode == 0:
                for match in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", proc.stdout):
                    if match.startswith("255.") or match.endswith(".255") or match.endswith(".0"):
                        continue
                    _add(match)
        except Exception:
            pass

    return ips


def discover_host_addresses(port: int) -> Dict[str, Any]:
    """Discover connectable LAN, Tailscale, and loopback HTTP URLs for this host."""
    raw_ips = _collect_ipv4_candidates()
    lan_ips: List[str] = []
    tailscale_ips: List[str] = []
    other_ips: List[str] = []

    for ip_str in raw_ips:
        ip = ipaddress.IPv4Address(ip_str)
        if ip in _TAILSCALE_NET:
            tailscale_ips.append(ip_str)
        elif ip.is_private:
            lan_ips.append(ip_str)
        else:
            other_ips.append(ip_str)

    urls: List[Dict[str, str]] = []
    for ip_str in lan_ips:
        urls.append({"kind": "lan", "label": "局域网直连", "url": f"http://{ip_str}:{port}"})
    for ip_str in tailscale_ips:
        urls.append({"kind": "tailscale", "label": "Tailscale 直连", "url": f"http://{ip_str}:{port}"})
    for ip_str in other_ips:
        urls.append({"kind": "public", "label": "公网/其他", "url": f"http://{ip_str}:{port}"})
    urls.append({"kind": "local", "label": "本机访问", "url": f"http://127.0.0.1:{port}"})

    primary_url = urls[0]["url"] if urls else f"http://127.0.0.1:{port}"
    return {
        "primary_url": primary_url,
        "lan_ips": lan_ips,
        "tailscale_ips": tailscale_ips,
        "urls": urls,
    }


def relay_ws_to_http_base(relay_ws_url: str) -> str:
    """Convert wss://remote.example.com/ws/host to https://remote.example.com."""
    u = urllib.parse.urlparse(relay_ws_url.strip())
    scheme = "https" if u.scheme in ("wss", "https") else "http"
    return f"{scheme}://{u.netloc}" if u.netloc else relay_ws_url.strip()


def build_connect_code(
    mode: str,
    addr: str,
    password: str,
    device_id: str = "",
    name: str = "",
) -> str:
    """Build a single-line omnidesk:// quick-connect code for 1-click client paste."""
    params: List[Tuple[str, str]] = [
        ("mode", "relay" if mode == "relay" else "direct"),
        ("addr", addr.strip()),
    ]
    if device_id:
        params.append(("id", re.sub(r"\s+", "", device_id)))
    if password:
        params.append(("pwd", password))
    if name:
        params.append(("name", name))
    return "omnidesk://connect?" + urllib.parse.urlencode(params)


def is_direct_loopback_request(remote: str | None, headers: Mapping[str, str] | None = None) -> bool:
    """Return True ONLY for genuine local loopback requests (rejects LAN and reverse-proxied requests)."""
    peer = (remote or "").strip()
    if peer not in ("127.0.0.1", "::1", "localhost"):
        return False
    if headers:
        lowered = {k.lower() for k in headers.keys()}
        if "x-forwarded-for" in lowered or "x-real-ip" in lowered:
            return False
    return True


def is_allowed_local_origin(origin: str | None) -> bool:
    """Return True if HTTP Origin is absent (same-origin) or a trusted localhost/Tauri desktop shell."""
    if not origin:
        return True
    return bool(_ALLOWED_LOCAL_ORIGIN_RE.match(origin.strip()))


def hash_password(password: str, salt: str = "omnidesk-v2") -> str:
    """Derive a SHA-256 hex digest for password comparison."""
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def verify_password(provided: str, expected: str) -> bool:
    """Constant-time password verification."""
    if not expected:
        return False
    return hmac.compare_digest(hash_password(provided), hash_password(expected))


def verify_relay_token(provided: str, expected: str) -> bool:
    """Constant-time relay registration token verification."""
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(
        hash_password(provided, salt="omnidesk-relay"),
        hash_password(expected, salt="omnidesk-relay"),
    )


def _is_trusted_proxy_ip(addr: str) -> bool:
    """Return True if remote peer IP is loopback or RFC1918/ULA private network (e.g. Nginx/Docker)."""
    if not addr:
        return False
    if addr == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(addr)
        return any(ip in net for net in _TRUSTED_PROXY_NETWORKS)
    except ValueError:
        return False


def extract_client_ip(
    remote: str | None,
    headers: Mapping[str, str] | None = None,
    trust_proxy: bool = True,
) -> str:
    """Extract the real client IP, honoring proxy headers only from trusted local/private peers."""
    peer = (remote or "").strip()
    if trust_proxy and headers and _is_trusted_proxy_ip(peer):
        lowered = {k.lower(): v for k, v in headers.items()}
        real_ip = lowered.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        xff = lowered.get("x-forwarded-for", "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
    return peer or "unknown"


def resolve_safe_path(root: Path, rel_path: str = "") -> Path:
    """Resolve rel_path strictly inside root, blocking path traversal."""
    root_resolved = root.resolve()
    cleaned = (rel_path or "").strip().replace("\\", "/").lstrip("/")
    candidate = (root_resolved / cleaned).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"Path escapes file root: {rel_path}") from exc
    return candidate


def parse_ice_servers(
    stun_urls: list[str] | None = None,
    turn_specs: list[str] | None = None,
) -> List[Dict[str, Any]]:
    """Parse STUN URLs and TURN specs ('turn:host:port|user|pass') into WebRTC ICE dicts."""
    servers: List[Dict[str, Any]] = []
    for url in (stun_urls or [DEFAULT_STUN_URL]):
        url = url.strip()
        if url:
            servers.append({"urls": [url]})

    for spec in (turn_specs or []):
        spec = spec.strip()
        if not spec:
            continue
        parts = spec.split("|")
        entry: Dict[str, Any] = {"urls": [parts[0].strip()]}
        if len(parts) >= 2 and parts[1]:
            entry["username"] = parts[1]
        if len(parts) >= 3 and parts[2]:
            entry["credential"] = parts[2]
        servers.append(entry)
    return servers


@dataclass
class AuthRateLimiter:
    """Sliding-window rate limiter to mitigate brute-force login attempts."""

    max_failures: int = 5
    window_seconds: float = 60.0
    _failures: Dict[str, list[float]] = field(default_factory=dict)

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        timestamps = [t for t in self._failures.get(key, []) if t >= cutoff]
        if timestamps:
            self._failures[key] = timestamps
        else:
            self._failures.pop(key, None)
        return timestamps

    def is_blocked(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return len(self._prune(key, now)) >= self.max_failures

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        timestamps = self._prune(key, now)
        timestamps.append(now)
        self._failures[key] = timestamps

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)
