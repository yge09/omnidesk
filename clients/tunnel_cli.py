#!/usr/bin/env python3
"""OmniDesk v3.0 TCP Port Forwarding CLI — maps a remote host TCP port to localhost over OmniDesk WS."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import urllib.parse
import uuid
from typing import Dict

import aiohttp

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("omnidesk.tunnel_cli")


def _build_ws_url(raw_url: str, device_id: str) -> str:
    url = raw_url.strip()
    if "://" not in url:
        url = "http://" + url
    u = urllib.parse.urlparse(url)
    scheme = "wss" if u.scheme in ("https", "wss") else "ws"
    ws_url = f"{scheme}://{u.netloc}/ws/client"
    clean_id = device_id.replace(" ", "").strip()
    if clean_id:
        ws_url += f"?device_id={urllib.parse.quote(clean_id)}"
    return ws_url


async def run_port_forward(
    ws_url: str,
    password: str,
    local_host: str,
    local_port: int,
    remote_host: str,
    remote_port: int,
) -> None:
    writers: Dict[str, asyncio.StreamWriter] = {}
    opened_events: Dict[str, asyncio.Event] = {}
    opened_ok: Dict[str, bool] = {}

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(ws_url, heartbeat=20, max_msg_size=8 * 1024 * 1024) as ws:
            await ws.send_json({"type": "auth", "password": password})
            auth_msg = await ws.receive_json()
            if auth_msg.get("type") != "auth_result" or not auth_msg.get("ok"):
                raise RuntimeError(f"认证失败: {auth_msg.get('message', auth_msg)}")
            # Pause video stream for pure TCP tunnel session
            await ws.send_json({"type": "stream_mode", "mode": "webrtc"})
            logger.info(
                "隧道已认证 (%s) — 映射 127.0.0.1:%d -> 远端 %s:%d",
                auth_msg.get("hostname", "host"),
                local_port,
                remote_host,
                remote_port,
            )

            async def handle_local_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                tid = uuid.uuid4().hex[:12]
                writers[tid] = writer
                ev = asyncio.Event()
                opened_events[tid] = ev
                opened_ok[tid] = False

                await ws.send_json(
                    {
                        "type": "tunnel_open",
                        "tunnel_id": tid,
                        "host": remote_host,
                        "port": remote_port,
                    }
                )
                try:
                    await asyncio.wait_for(ev.wait(), timeout=8.0)
                except asyncio.TimeoutError:
                    opened_ok[tid] = False

                if not opened_ok.get(tid):
                    writers.pop(tid, None)
                    writer.close()
                    return

                try:
                    while True:
                        chunk = await reader.read(32 * 1024)
                        if not chunk:
                            break
                        await ws.send_json(
                            {
                                "type": "tunnel_data",
                                "tunnel_id": tid,
                                "data": base64.b64encode(chunk).decode("ascii"),
                            }
                        )
                except Exception:
                    pass
                finally:
                    writers.pop(tid, None)
                    opened_events.pop(tid, None)
                    opened_ok.pop(tid, None)
                    if not ws.closed:
                        await ws.send_json({"type": "tunnel_close", "tunnel_id": tid})
                    writer.close()

            server = await asyncio.start_server(handle_local_client, local_host, local_port)
            logger.info("本地监听已启动: %s:%d (Ctrl+C 退出)", local_host, local_port)

            try:
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    mtype = data.get("type")
                    tid = str(data.get("tunnel_id", ""))

                    if mtype == "tunnel_opened":
                        opened_ok[tid] = bool(data.get("ok"))
                        if not data.get("ok"):
                            logger.warning("隧道 %s 打开失败: %s", tid, data.get("message"))
                        ev = opened_events.get(tid)
                        if ev:
                            ev.set()
                    elif mtype == "tunnel_data":
                        w = writers.get(tid)
                        if w is not None:
                            try:
                                w.write(base64.b64decode(data.get("data", "")))
                                await w.drain()
                            except Exception:
                                writers.pop(tid, None)
                                w.close()
                    elif mtype == "tunnel_close":
                        w = writers.pop(tid, None)
                        if w is not None:
                            w.close()
            finally:
                server.close()
                await server.wait_closed()
                for w in list(writers.values()):
                    w.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDesk v3.0 TCP Port Forwarding Client")
    parser.add_argument("--url", required=True, help="Direct host or relay URL (e.g. https://remote.example.com)")
    parser.add_argument("--device-id", default="", help="Target device ID (required for relay mode)")
    parser.add_argument("--password", required=True, help="Remote host access password")
    parser.add_argument("--local-host", default="127.0.0.1", help="Local bind host (default: 127.0.0.1)")
    parser.add_argument("--local-port", type=int, required=True, help="Local port to listen on (e.g. 2222)")
    parser.add_argument("--remote", required=True, help="Remote target host:port (e.g. 127.0.0.1:22)")
    args = parser.parse_args()

    if ":" not in args.remote:
        raise SystemExit("--remote 必须为 host:port 格式，例如 127.0.0.1:22")
    r_host, r_port_str = args.remote.rsplit(":", 1)
    ws_url = _build_ws_url(args.url, args.device_id)
    try:
        asyncio.run(
            run_port_forward(
                ws_url=ws_url,
                password=args.password,
                local_host=args.local_host,
                local_port=args.local_port,
                remote_host=r_host.strip() or "127.0.0.1",
                remote_port=int(r_port_str),
            )
        )
    except KeyboardInterrupt:
        logger.info("端口映射已停止")


if __name__ == "__main__":
    main()
