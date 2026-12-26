#!/usr/bin/env python3
"""OmniDesk v3.0 Relay Server — authenticated routing, cloud device sync registry, and WOL proxy."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from aiohttp import WSMsgType, web

from protocol import (
    AuthRateLimiter,
    extract_client_ip,
    format_device_id,
    merge_ice_servers,
    parse_ice_env_specs,
    parse_ice_servers,
    send_wol_magic_packet,
    verify_relay_token,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnidesk.relay")

WEB_DIR = Path(__file__).resolve().parent / "web"


class DeviceRegistry:
    """Lightweight cloud device directory (like UU account sync) persisted as JSON."""

    def __init__(self, store_path: Optional[Path] = None) -> None:
        self.store_path = store_path
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.store_path or not self.store_path.exists():
            return
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._devices = data
        except Exception as exc:
            logger.debug("Could not load device registry: %s", exc)

    def _save(self) -> None:
        if not self.store_path:
            return
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            self.store_path.write_text(json.dumps(self._devices, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.debug("Could not persist device registry: %s", exc)

    def upsert_host(self, device_id: str, meta: Dict[str, Any], online: bool = True) -> None:
        rec = dict(self._devices.get(device_id, {}))
        rec["device_id"] = device_id
        rec["device_id_formatted"] = format_device_id(device_id)
        if meta.get("hostname"):
            rec["hostname"] = str(meta["hostname"])
        if meta.get("platform"):
            rec["platform"] = str(meta["platform"])
        if meta.get("mac"):
            rec["mac"] = str(meta["mac"])
        if "webrtc_available" in meta:
            rec["webrtc_available"] = bool(meta["webrtc_available"])
        if "audio_available" in meta:
            rec["audio_available"] = bool(meta["audio_available"])
        if "max_fps" in meta:
            rec["max_fps"] = int(meta["max_fps"])
        rec["online"] = online
        rec["last_seen"] = int(time.time())
        self._devices[device_id] = rec
        self._save()

    def mark_offline(self, device_id: str) -> None:
        if device_id in self._devices:
            self._devices[device_id]["online"] = False
            self._devices[device_id]["last_seen"] = int(time.time())
            self._save()

    def list_devices(self, live_hosts: Set[str]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for did, rec in sorted(self._devices.items()):
            item = dict(rec)
            item["online"] = did in live_hosts
            out.append(item)
        # Ensure any connected host without host_hello is still represented
        for did in sorted(live_hosts):
            if did not in self._devices:
                out.append(
                    {
                        "device_id": did,
                        "device_id_formatted": format_device_id(did),
                        "hostname": did,
                        "platform": "Unknown",
                        "online": True,
                        "last_seen": int(time.time()),
                    }
                )
        return out


class RelayHub:
    """Manages active host agents and per-client authenticated controller sessions."""

    def __init__(self, registry: DeviceRegistry) -> None:
        self.registry = registry
        self.hosts: Dict[str, web.WebSocketResponse] = {}
        self.controllers: Dict[str, Dict[str, web.WebSocketResponse]] = {}
        self.authed_controllers: Dict[str, Set[str]] = {}

    async def register_host(self, device_id: str, ws: web.WebSocketResponse) -> None:
        old = self.hosts.get(device_id)
        if old is not None and not old.closed:
            await old.close(code=4000, message=b"Replaced by new host connection")
        self.hosts[device_id] = ws
        self.registry.upsert_host(device_id, {}, online=True)
        logger.info("Host registered: %s", device_id)

    async def unregister_host(self, device_id: str, ws: web.WebSocketResponse) -> None:
        if self.hosts.get(device_id) is ws:
            self.hosts.pop(device_id, None)
            self.registry.mark_offline(device_id)
            logger.info("Host disconnected: %s", device_id)
            for ctrl in list(self.controllers.get(device_id, {}).values()):
                if not ctrl.closed:
                    try:
                        await ctrl.send_json({"type": "error", "message": "被控端已离线"})
                        await ctrl.close()
                    except Exception:
                        pass
            self.controllers.pop(device_id, None)
            self.authed_controllers.pop(device_id, None)

    def attach_controller(self, device_id: str, client_id: str, ws: web.WebSocketResponse) -> None:
        self.controllers.setdefault(device_id, {})[client_id] = ws

    def mark_controller_authed(self, device_id: str, client_id: str) -> None:
        if client_id in self.controllers.get(device_id, {}):
            self.authed_controllers.setdefault(device_id, set()).add(client_id)

    def total_authed_controllers(self) -> int:
        return sum(len(s) for s in self.authed_controllers.values())

    def detach_controller(self, device_id: str, client_id: str) -> None:
        group = self.controllers.get(device_id)
        if group:
            group.pop(client_id, None)
            if not group:
                self.controllers.pop(device_id, None)
        authed = self.authed_controllers.get(device_id)
        if authed:
            authed.discard(client_id)
            if not authed:
                self.authed_controllers.pop(device_id, None)


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp: web.StreamResponse = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = exc
    if request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Relay-Token"
    return resp


def create_app(
    relay_token: str = "",
    expose_hosts: bool = False,
    trust_proxy: bool = True,
    data_dir: Optional[Path] = None,
    ice_servers: Optional[List[Dict[str, Any]]] = None,
) -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    store_path = (data_dir / "devices.json") if data_dir else None
    registry = DeviceRegistry(store_path=store_path)
    hub = RelayHub(registry)
    host_token_limiter = AuthRateLimiter(max_failures=10, window_seconds=120.0)
    relay_ice_servers: List[Dict[str, Any]] = list(ice_servers or [])
    has_turn = any(
        any(str(u).lower().startswith(("turn:", "turns:")) for u in (s.get("urls") or []))
        for s in relay_ice_servers
    )
    app["hub"] = hub

    def _is_token_authorized(request: web.Request) -> bool:
        if not relay_token:
            return True
        provided = request.headers.get("X-Relay-Token") or request.query.get("token", "")
        return verify_relay_token(provided, relay_token)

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

    async def health_handler(request: web.Request) -> web.Response:
        provided_token = request.headers.get("X-Relay-Token") or request.query.get("token", "")
        token_authed = bool(relay_token) and verify_relay_token(provided_token, relay_token)
        can_list_hosts = expose_hosts or token_authed
        body = {
            "status": "ok",
            "mode": "relay",
            "version": "4.1",
            "relay_token_required": bool(relay_token),
            "turn_enabled": has_turn,
            "online_host_count": len(hub.hosts),
        }
        if can_list_hosts:
            body["online_hosts"] = sorted(hub.hosts.keys())
            body["active_sessions"] = hub.total_authed_controllers()
        return web.json_response(body)

    async def cloud_devices_handler(request: web.Request) -> web.Response:
        """UU-style Cloud Device Sync API: returns all registered devices with live status."""
        if not _is_token_authorized(request):
            raise web.HTTPUnauthorized(text="Invalid or missing X-Relay-Token")
        return web.json_response(
            {
                "status": "ok",
                "devices": registry.list_devices(set(hub.hosts.keys())),
            }
        )

    async def relay_wol_handler(request: web.Request) -> web.Response:
        """Wake a sleeping PC either directly from relay LAN or via an online proxy host."""
        if not _is_token_authorized(request):
            raise web.HTTPUnauthorized(text="Invalid or missing X-Relay-Token")
        body = await request.json()
        mac = str(body.get("mac", "")).strip()
        broadcast = str(body.get("broadcast", "255.255.255.255"))
        port = int(body.get("port", 9))
        proxy_id = str(body.get("proxy_device_id", "")).strip()

        if proxy_id and proxy_id in hub.hosts and not hub.hosts[proxy_id].closed:
            await hub.hosts[proxy_id].send_json(
                {"type": "relay_wol_proxy", "mac": mac, "broadcast": broadcast, "port": port}
            )
            return web.json_response({"ok": True, "message": f"已通过在线节点 {proxy_id} 代发 WOL 唤醒包"})

        norm_mac = send_wol_magic_packet(mac, broadcast=broadcast, port=port)
        return web.json_response({"ok": True, "mac": norm_mac, "message": f"中继端已广播 WOL 唤醒包至 {norm_mac}"})

    async def host_ws_handler(request: web.Request) -> web.WebSocketResponse:
        peer_ip = extract_client_ip(request.remote, request.headers, trust_proxy)
        if relay_token:
            if host_token_limiter.is_blocked(peer_ip):
                raise web.HTTPTooManyRequests(text="Too many invalid relay token attempts")
            provided = request.headers.get("X-Relay-Token") or request.query.get("token", "")
            if not verify_relay_token(provided, relay_token):
                host_token_limiter.record_failure(peer_ip)
                logger.warning("Rejected unauthorized host registration from %s", peer_ip)
                raise web.HTTPUnauthorized(text="Invalid or missing relay token")
            host_token_limiter.reset(peer_ip)

        device_id = request.query.get("device_id", "").strip()
        if not device_id:
            raise web.HTTPBadRequest(text="Missing device_id query parameter")

        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=20)
        await ws.prepare(request)
        await hub.register_host(device_id, ws)
        if relay_ice_servers:
            try:
                await ws.send_json({"type": "relay_config", "ice_servers": relay_ice_servers})
            except Exception:
                pass

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    authed_ids = list(hub.authed_controllers.get(device_id, set()))
                    group = hub.controllers.get(device_id, {})
                    for cid in authed_ids:
                        ctrl = group.get(cid)
                        if ctrl is None or ctrl.closed:
                            hub.detach_controller(device_id, cid)
                            continue
                        try:
                            await ctrl.send_bytes(msg.data)
                        except Exception:
                            hub.detach_controller(device_id, cid)
                elif msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue

                    if payload.get("type") == "host_hello":
                        registry.upsert_host(device_id, payload, online=True)
                        continue

                    target_cid = payload.pop("_client_id", None)
                    if (
                        target_cid
                        and payload.get("type") == "auth_result"
                        and payload.get("ok") is True
                    ):
                        hub.mark_controller_authed(device_id, target_cid)
                        if relay_ice_servers:
                            payload["ice_servers"] = merge_ice_servers(
                                relay_ice_servers,
                                payload.get("ice_servers") or [],
                            )

                    group = hub.controllers.get(device_id, {})
                    if target_cid:
                        ctrl = group.get(target_cid)
                        if ctrl is not None and not ctrl.closed:
                            try:
                                await ctrl.send_json(payload)
                            except Exception:
                                hub.detach_controller(device_id, target_cid)
                    else:
                        for cid in list(hub.authed_controllers.get(device_id, set())):
                            ctrl = group.get(cid)
                            if ctrl is not None and not ctrl.closed:
                                try:
                                    await ctrl.send_json(payload)
                                except Exception:
                                    hub.detach_controller(device_id, cid)
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("Host WS error (%s): %s", device_id, ws.exception())
        finally:
            await hub.unregister_host(device_id, ws)
        return ws

    async def client_ws_handler(request: web.Request) -> web.WebSocketResponse:
        device_id = request.query.get("device_id", "").strip()
        ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024, heartbeat=20)
        await ws.prepare(request)

        host_ws = hub.hosts.get(device_id)
        if not device_id or host_ws is None or host_ws.closed:
            await ws.send_json(
                {
                    "type": "auth_result",
                    "ok": False,
                    "message": f"设备 '{device_id}' 不在线或未注册",
                }
            )
            await ws.close()
            return ws

        client_id = uuid.uuid4().hex[:12]
        real_client_ip = extract_client_ip(request.remote, request.headers, trust_proxy)
        hub.attach_controller(device_id, client_id, ws)
        logger.info("Controller %s (%s) attached to %s", client_id, real_client_ip, device_id)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    host_ws = hub.hosts.get(device_id)
                    if host_ws is None or host_ws.closed:
                        await ws.send_json({"type": "error", "message": "被控端已断开"})
                        break
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    payload["_client_id"] = client_id
                    if payload.get("type") == "auth":
                        payload["client_ip"] = real_client_ip
                    await host_ws.send_json(payload)
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("Client WS error: %s", ws.exception())
        finally:
            hub.detach_controller(device_id, client_id)
            host_ws = hub.hosts.get(device_id)
            if host_ws is not None and not host_ws.closed:
                try:
                    await host_ws.send_json({"type": "client_disconnected", "_client_id": client_id})
                    if not hub.authed_controllers.get(device_id):
                        await host_ws.send_json({"type": "pause_stream"})
                except Exception:
                    pass
            logger.info("Controller %s detached from %s", client_id, device_id)
        return ws

    app.router.add_get("/", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/sw.js", sw_handler)
    app.router.add_get("/icon.svg", icon_handler)
    app.router.add_get("/api/health", health_handler)
    app.router.add_get("/api/devices", cloud_devices_handler)
    app.router.add_post("/api/wol", relay_wol_handler)
    app.router.add_get("/ws/host", host_ws_handler)
    app.router.add_get("/ws/client", client_ws_handler)
    if WEB_DIR.exists():
        app.router.add_static("/static/", WEB_DIR)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDesk v3.0 Relay Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Listen port (default: 8765)")
    parser.add_argument(
        "--relay-token",
        default=os.environ.get("OMNIDESK_RELAY_TOKEN", ""),
        help="Shared secret for host registration & cloud device sync",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("OMNIDESK_DATA_DIR", ""),
        help="Optional directory to persist cloud device registry (devices.json)",
    )
    parser.add_argument("--expose-hosts", action="store_true", help="Expose online device IDs in public /api/health")
    parser.add_argument("--no-trust-proxy", action="store_true", help="Ignore X-Real-IP / X-Forwarded-For headers")
    parser.add_argument("--stun", action="append", help="STUN server URL (or set OMNIDESK_STUN_URLS)")
    parser.add_argument("--turn", action="append", help="TURN spec: turn:host:3478|user|pass (or set OMNIDESK_TURN_URLS)")
    args = parser.parse_args()

    if not args.relay_token:
        logger.warning(
            "Running relay WITHOUT --relay-token / OMNIDESK_RELAY_TOKEN. "
            "Set a token before exposing this relay to the public internet!"
        )
    stun_specs = list(args.stun or []) + parse_ice_env_specs(os.environ.get("OMNIDESK_STUN_URLS"))
    turn_specs = list(args.turn or []) + parse_ice_env_specs(os.environ.get("OMNIDESK_TURN_URLS"))
    relay_ice = parse_ice_servers(stun_specs or None, turn_specs or None) if (stun_specs or turn_specs) else []
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else None
    logger.info(
        "Starting OmniDesk v4.1 Relay Server on http://%s:%d (TURN: %s)",
        args.host,
        args.port,
        "enabled" if turn_specs else "disabled",
    )
    app = create_app(
        relay_token=args.relay_token,
        expose_hosts=args.expose_hosts,
        trust_proxy=not args.no_trust_proxy,
        data_dir=data_dir,
        ice_servers=relay_ice,
    )
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
