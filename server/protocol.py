"""Shared protocol constants, security helpers, and ICE/path utilities."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping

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

_TRUSTED_PROXY_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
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
