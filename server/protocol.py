"""Shared protocol constants, 4K/144Hz quality presets, WOL, security helpers, auto-credentials, IP discovery, and ICE/path utilities."""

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

DEFAULT_FPS = 30
DEFAULT_QUALITY = 68
DEFAULT_SCALE = 0.85

MIN_FPS = 1
MAX_FPS = 144
MIN_QUALITY = 20
MAX_QUALITY = 95
MIN_SCALE = 0.25
MAX_SCALE = 1.0
MIN_BITRATE_KBPS = 500
MAX_BITRATE_KBPS = 50000

# Selectable quality presets (matching NetEase UU Remote tiers up to 4K 144Hz)
QUALITY_PRESETS: Dict[str, Dict[str, Any]] = {
    "eco": {
        "label": "省流流畅 (720p · 30Hz)",
        "fps": 30,
        "quality": 45,
        "scale": 0.65,
        "max_height": 720,
        "bitrate_kbps": 1500,
    },
    "balanced": {
        "label": "高清均衡 (1080p · 60Hz)",
        "fps": 60,
        "quality": 68,
        "scale": 0.85,
        "max_height": 1080,
        "bitrate_kbps": 4500,
    },
    "hd_2k": {
        "label": "2K 超清 (1440p · 60Hz)",
        "fps": 60,
        "quality": 82,
        "scale": 1.0,
        "max_height": 1440,
        "bitrate_kbps": 10000,
    },
    "ultra_4k60": {
        "label": "4K 原画 (2160p · 60Hz)",
        "fps": 60,
        "quality": 90,
        "scale": 1.0,
        "max_height": 2160,
        "bitrate_kbps": 20000,
    },
    "esports_4k144": {
        "label": "4K 144Hz 超高刷 (2160p · 144Hz)",
        "fps": 144,
        "quality": 90,
        "scale": 1.0,
        "max_height": 2160,
        "bitrate_kbps": 40000,
    },
}

FILE_CHUNK_SIZE = 256 * 1024  # 256 KiB binary chunk (base64 ~341 KiB per WS JSON frame)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB safety cap (supports resumable large files)
MAX_TERMINAL_OUTPUT_BYTES = 64 * 1024
TERMINAL_TIMEOUT_SECONDS = 30.0
MAX_CLIPBOARD_CHARS = 256 * 1024
DOWNLOAD_TICKET_TTL_SECONDS = 180.0

DEFAULT_STUN_URL = "stun:stun.l.google.com:19302"
DEFAULT_STUN_URLS = (
    "stun:stun.miwifi.com:3478",
    "stun:stun.l.google.com:19302",
)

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


def clamp_stream_config(
    fps: int,
    quality: int,
    scale: float,
    max_height: int = 0,
    bitrate_kbps: int = 0,
) -> tuple[int, int, float]:
    """Clamp stream parameters to safe operating bounds (up to 4K 144Hz)."""
    safe_fps = max(MIN_FPS, min(MAX_FPS, int(fps)))
    safe_quality = max(MIN_QUALITY, min(MAX_QUALITY, int(quality)))
    safe_scale = max(MIN_SCALE, min(MAX_SCALE, float(scale)))
    return safe_fps, safe_quality, round(safe_scale, 2)


def clamp_bitrate_kbps(bitrate_kbps: int) -> int:
    return max(MIN_BITRATE_KBPS, min(MAX_BITRATE_KBPS, int(bitrate_kbps)))


def clamp_max_height(max_height: int) -> int:
    val = int(max_height)
    if val <= 0:
        return 0  # 0 = native/unbounded
    return max(360, min(4320, val))


def resolve_quality_preset(preset_name: str) -> Optional[Dict[str, Any]]:
    return QUALITY_PRESETS.get((preset_name or "").strip().lower())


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


def normalize_mac_address(mac: str) -> str:
    """Validate and normalize MAC address to AA:BB:CC:DD:EE:FF."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(mac or ""))
    if len(cleaned) != 12:
        raise ValueError(f"无效的 MAC 地址: {mac}")
    pairs = [cleaned[i : i + 2].upper() for i in range(0, 12, 2)]
    return ":".join(pairs)


def build_wol_magic_packet(mac: str) -> bytes:
    """Construct a standard 102-byte Wake-on-LAN Magic Packet."""
    norm = normalize_mac_address(mac)
    mac_bytes = bytes.fromhex(norm.replace(":", ""))
    return b"\xff" * 6 + mac_bytes * 16


def send_wol_magic_packet(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> str:
    """Broadcast a Wake-on-LAN magic packet on the local network."""
    norm = normalize_mac_address(mac)
    packet = build_wol_magic_packet(norm)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast or "255.255.255.255", int(port)))
    return norm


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
        "password_policy": normalize_password_policy(str(stored.get("password_policy", "manual"))),
        "password_updated_at": float(stored.get("password_updated_at", time.time())),
        "config_path": str(path),
    }


PASSWORD_ROTATION_POLICIES = ("manual", "on_disconnect", "12h", "24h")
LAN_DISCOVERY_PORT = 8766
LAN_DISCOVERY_MAGIC = b"OMNIDESK_DISCOVER_V1"


def normalize_password_policy(policy: str) -> str:
    val = (policy or "manual").strip().lower()
    return val if val in PASSWORD_ROTATION_POLICIES else "manual"


def should_rotate_password(policy: str, updated_at: float, now: Optional[float] = None) -> bool:
    norm = normalize_password_policy(policy)
    cur = time.time() if now is None else float(now)
    if norm == "12h":
        return (cur - float(updated_at)) >= 12 * 3600
    if norm == "24h":
        return (cur - float(updated_at)) >= 24 * 3600
    return False


def build_lan_announce_payload(meta: Mapping[str, Any]) -> bytes:
    """Serialize safe LAN discovery response (never contains passwords or tokens)."""
    body = {
        "magic": "OMNIDESK_HOST_V1",
        "device_id": str(meta.get("device_id", "")),
        "device_id_formatted": str(meta.get("device_id_formatted", "")),
        "hostname": str(meta.get("hostname", "")),
        "platform": str(meta.get("platform", "")),
        "port": int(meta.get("port", 8765)),
        "mac": str(meta.get("mac", "")),
        "webrtc_available": bool(meta.get("webrtc_available", False)),
        "max_fps": int(meta.get("max_fps", MAX_FPS)),
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def parse_lan_announce_payload(data: bytes, sender_ip: str) -> Optional[Dict[str, Any]]:
    try:
        obj = json.loads(data.decode("utf-8"))
        if not isinstance(obj, dict) or obj.get("magic") != "OMNIDESK_HOST_V1":
            return None
        port = max(1, min(65535, int(obj.get("port", 8765))))
        return {
            "ip": sender_ip,
            "addr": f"http://{sender_ip}:{port}",
            "port": port,
            "device_id": str(obj.get("device_id", "")),
            "device_id_formatted": str(obj.get("device_id_formatted", "")),
            "hostname": str(obj.get("hostname", sender_ip)),
            "platform": str(obj.get("platform", "Unknown")),
            "mac": str(obj.get("mac", "")),
            "webrtc_available": bool(obj.get("webrtc_available", False)),
            "max_fps": int(obj.get("max_fps", MAX_FPS)),
        }
    except Exception:
        return None


def discover_lan_hosts(timeout: float = 1.2, port: int = LAN_DISCOVERY_PORT) -> List[Dict[str, Any]]:
    """Broadcast UDP discovery probe on local LAN and collect responding OmniDesk hosts."""
    found: Dict[str, Dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.25)
        for target in ("255.255.255.255", "127.0.0.1"):
            try:
                sock.sendto(LAN_DISCOVERY_MAGIC, (target, int(port)))
            except OSError:
                pass
        deadline = time.monotonic() + max(0.3, min(3.0, float(timeout)))
        while time.monotonic() < deadline:
            try:
                data, (sender_ip, _) = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            parsed = parse_lan_announce_payload(data, sender_ip)
            if parsed:
                key = parsed["device_id"] or parsed["addr"]
                # Prefer non-loopback IP if host replied on both 127.0.0.1 and LAN IP
                if key not in found or found[key]["ip"] == "127.0.0.1":
                    found[key] = parsed
    finally:
        sock.close()
    return list(found.values())


def _collect_ipv4_candidates() -> List[str]:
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

    for target in (("100.100.100.100", 80), ("8.8.8.8", 80), ("192.168.1.1", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.2)
                s.connect(target)
                _add(s.getsockname()[0])
        except OSError:
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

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


def detect_primary_mac() -> str:
    """Best-effort detection of host MAC address for WOL convenience."""
    try:
        import uuid as _uuid

        node = _uuid.getnode()
        if (node >> 40) % 2 == 0:  # Real IEEE 802 MAC (not random multicast)
            hex_str = f"{node:012X}"
            return ":".join(hex_str[i : i + 2] for i in range(0, 12, 2))
    except Exception:
        pass
    return ""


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
        "mac": detect_primary_mac(),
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
    peer = (remote or "").strip()
    if peer not in ("127.0.0.1", "::1", "localhost"):
        return False
    if headers:
        lowered = {k.lower() for k in headers.keys()}
        if "x-forwarded-for" in lowered or "x-real-ip" in lowered:
            return False
    return True


def is_allowed_local_origin(origin: str | None) -> bool:
    if not origin:
        return True
    return bool(_ALLOWED_LOCAL_ORIGIN_RE.match(origin.strip()))


def hash_password(password: str, salt: str = "omnidesk-v2") -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def verify_password(provided: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(hash_password(provided), hash_password(expected))


def verify_relay_token(provided: str, expected: str) -> bool:
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(
        hash_password(provided, salt="omnidesk-relay"),
        hash_password(expected, salt="omnidesk-relay"),
    )


def _is_trusted_proxy_ip(addr: str) -> bool:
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
    root_resolved = root.resolve()
    cleaned = (rel_path or "").strip().replace("\\", "/").lstrip("/")
    candidate = (root_resolved / cleaned).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"Path escapes file root: {rel_path}") from exc
    return candidate


def parse_ice_env_specs(raw: Optional[str]) -> List[str]:
    """Split comma/semicolon/newline-separated STUN or TURN specs from env vars."""
    if not raw:
        return []
    out: List[str] = []
    for part in re.split(r"[,;\n]+", raw):
        s = part.strip()
        if s:
            out.append(s)
    return out


def parse_ice_servers(
    stun_urls: list[str] | None = None,
    turn_specs: list[str] | None = None,
) -> List[Dict[str, Any]]:
    servers: List[Dict[str, Any]] = []
    seen_stun: set[str] = set()
    derived_stuns: List[str] = []
    turn_entries: List[Dict[str, Any]] = []

    for spec in (turn_specs or []):
        spec = spec.strip()
        if not spec:
            continue
        parts = spec.split("|")
        raw_url = parts[0].strip()
        if not raw_url:
            continue
        user = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else ""
        cred = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else ""

        # Derive matching STUN server from self-hosted coturn (low-latency China STUN!)
        if raw_url.lower().startswith("turn:"):
            host_port = raw_url[5:].split("?", 1)[0].strip()
            if host_port:
                derived_stuns.append(f"stun:{host_port}")

        # Expand bare turn:host:port into both UDP and TCP transports so proxies/firewalls
        # that drop UDP can still relay WebRTC over TCP :3478!
        if raw_url.lower().startswith("turn:") and "?transport=" not in raw_url.lower():
            urls_to_add = [f"{raw_url}?transport=udp", f"{raw_url}?transport=tcp"]
        else:
            urls_to_add = [raw_url]

        for u in urls_to_add:
            entry: Dict[str, Any] = {"urls": [u]}
            if user:
                entry["username"] = user
            if cred:
                entry["credential"] = cred
            turn_entries.append(entry)

    raw_stuns = derived_stuns + list(stun_urls if stun_urls else DEFAULT_STUN_URLS)
    for url in raw_stuns:
        url = url.strip()
        if url and url not in seen_stun:
            seen_stun.add(url)
            servers.append({"urls": [url]})

    servers.extend(turn_entries)
    return servers


def merge_ice_servers(
    primary: List[Dict[str, Any]],
    extra: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merge ICE server lists while deduplicating by (urls, username) and preserving priority."""
    merged: List[Dict[str, Any]] = []
    seen: set[tuple[tuple[str, ...], str]] = set()
    for item in list(primary) + list(extra):
        if not isinstance(item, dict):
            continue
        urls_raw = item.get("urls", [])
        if isinstance(urls_raw, str):
            urls_list = [urls_raw.strip()] if urls_raw.strip() else []
        elif isinstance(urls_raw, list):
            urls_list = [str(u).strip() for u in urls_raw if str(u).strip()]
        else:
            continue
        if not urls_list:
            continue
        key = (tuple(urls_list), str(item.get("username") or ""))
        if key in seen:
            continue
        seen.add(key)
        clean: Dict[str, Any] = {"urls": urls_list}
        if item.get("username"):
            clean["username"] = str(item["username"])
        if item.get("credential"):
            clean["credential"] = str(item["credential"])
        merged.append(clean)
    return merged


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
