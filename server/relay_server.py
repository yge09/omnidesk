#!/usr/bin/env python3
"""OmniDesk v2 Relay Server — authenticated routing for WebRTC signaling, JPEG frames, and file transfers."""

from __future__ import annotations

import argparse
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Dict, Set

from aiohttp import WSMsgType, web

from protocol import AuthRateLimiter, extract_client_ip, verify_relay_token

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnidesk.relay")

WEB_DIR = Path(__file__).resolve().parent / "web"


class RelayHub:
    """Manages active host agents and per-client authenticated controller sessions."""

    def __init__(self) -> None:
        self.hosts: Dict[str, web.WebSocketResponse] = {}
        # device_id -> {client_id -> ws}
        self.controllers: Dict[str, Dict[str, web.WebSocketResponse]] = {}
        # device_id -> set of client_ids that have passed host password auth
        self.authed_controllers: Dict[str, Set[str]] = {}

    async def register_host(self, device_id: str, ws: web.WebSocketResponse) -> None:
        old = self.hosts.get(device_id)
        if old is not None and not old.closed:
            await old.close(code=4000, message=b"Replaced by new host connection")
        self.hosts[device_id] = ws
        logger.info("Host registered: %s", device_id)

    async def unregister_host(self, device_id: str, ws: web.WebSocketResponse) -> None:
        if self.hosts.get(device_id) is ws:
            self.hosts.pop(device_id, None)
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

    def is_controller_authed(self, device_id: str, client_id: str) -> bool:
        return client_id in self.authed_controllers.get(device_id, set())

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
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    if request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Relay-Token"
    return resp


def create_app(
    relay_token: str = "",
    expose_hosts: bool = False,
    trust_proxy: bool = True,
) -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    hub = RelayHub()
    host_token_limiter = AuthRateLimiter(max_failures=10, window_seconds=120.0)
    app["hub"] = hub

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
            "version": "2.2",
            "relay_token_required": bool(relay_token),
            "online_host_count": len(hub.hosts),
        }
        if can_list_hosts:
            body["online_hosts"] = sorted(hub.hosts.keys())
            body["active_sessions"] = hub.total_authed_controllers()
        return web.json_response(body)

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

        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    # SECURITY: Broadcast JPEG frames ONLY to authenticated controllers on this device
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
                    target_cid = payload.pop("_client_id", None)
                    if (
                        target_cid
                        and payload.get("type") == "auth_result"
                        and payload.get("ok") is True
                    ):
                        hub.mark_controller_authed(device_id, target_cid)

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
    app.router.add_get("/ws/host", host_ws_handler)
    app.router.add_get("/ws/client", client_ws_handler)
    if WEB_DIR.exists():
        app.router.add_static("/static/", WEB_DIR)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDesk v2 Relay Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Listen port (default: 8765)")
    parser.add_argument(
        "--relay-token",
        default=os.environ.get("OMNIDESK_RELAY_TOKEN", ""),
        help="Shared secret required for host agents to register (or set OMNIDESK_RELAY_TOKEN)",
    )
    parser.add_argument(
        "--expose-hosts",
        action="store_true",
        help="Expose online device IDs in public /api/health (off by default for privacy)",
    )
    parser.add_argument(
        "--no-trust-proxy",
        action="store_true",
        help="Ignore X-Real-IP / X-Forwarded-For headers even from localhost/private proxies",
    )
    args = parser.parse_args()

    if not args.relay_token:
        logger.warning(
            "Running relay WITHOUT --relay-token / OMNIDESK_RELAY_TOKEN. "
            "Set a token before exposing this relay to the public internet!"
        )
    logger.info("Starting OmniDesk v2.2 Relay Server on http://%s:%d", args.host, args.port)
    app = create_app(
        relay_token=args.relay_token,
        expose_hosts=args.expose_hosts,
        trust_proxy=not args.no_trust_proxy,
    )
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
