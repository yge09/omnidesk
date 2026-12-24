"""TCP Port Forwarding / Tunneling engine multiplexed over OmniDesk WebSocket sessions."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Dict, Optional

logger = logging.getLogger("omnidesk.tunnel")

TUNNEL_READ_CHUNK = 32 * 1024
MAX_TUNNELS_PER_CLIENT = 32


@dataclass
class ActiveTunnel:
    tunnel_id: str
    owner_id: str
    target_host: str
    target_port: int
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    pump_task: Optional[asyncio.Task[None]] = None


class TunnelManager:
    """Manages host-side TCP tunnels opened by authenticated remote controllers."""

    def __init__(self) -> None:
        self._tunnels: Dict[str, ActiveTunnel] = {}

    async def probe_tcp(self, host: str, port: int, timeout: float = 2.5) -> Dict[str, Any]:
        """Check whether a remote TCP host:port is reachable and measure latency."""
        clean_host = (host or "127.0.0.1").strip()
        port_num = int(port)
        if not (1 <= port_num <= 65535):
            return {"type": "tunnel_probe_result", "host": clean_host, "port": port_num, "ok": False, "message": "端口范围无效 (1-65535)"}
        t0 = time.monotonic()
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(clean_host, port_num), timeout=timeout)
            ms = max(1, int((time.monotonic() - t0) * 1000))
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return {
                "type": "tunnel_probe_result",
                "host": clean_host,
                "port": port_num,
                "ok": True,
                "latency_ms": ms,
                "message": f"{clean_host}:{port_num} 可达 ({ms} ms)",
            }
        except Exception as exc:
            return {
                "type": "tunnel_probe_result",
                "host": clean_host,
                "port": port_num,
                "ok": False,
                "message": f"{clean_host}:{port_num} 不可达: {exc}",
            }

    async def open_tunnel(
        self,
        owner_id: str,
        tunnel_id: str,
        target_host: str,
        target_port: int,
        send_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
    ) -> None:
        owner_count = sum(1 for t in self._tunnels.values() if t.owner_id == owner_id)
        if owner_count >= MAX_TUNNELS_PER_CLIENT:
            await send_json(
                {
                    "type": "tunnel_opened",
                    "tunnel_id": tunnel_id,
                    "ok": False,
                    "message": f"单会话最多同时开启 {MAX_TUNNELS_PER_CLIENT} 条 TCP 隧道",
                }
            )
            return

        clean_host = (target_host or "127.0.0.1").strip()
        port_num = int(target_port)
        if not (1 <= port_num <= 65535):
            await send_json({"type": "tunnel_opened", "tunnel_id": tunnel_id, "ok": False, "message": "无效端口号"})
            return

        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(clean_host, port_num), timeout=5.0)
        except Exception as exc:
            await send_json(
                {
                    "type": "tunnel_opened",
                    "tunnel_id": tunnel_id,
                    "ok": False,
                    "message": f"无法连接 {clean_host}:{port_num}: {exc}",
                }
            )
            return

        tun = ActiveTunnel(
            tunnel_id=tunnel_id,
            owner_id=owner_id,
            target_host=clean_host,
            target_port=port_num,
            reader=reader,
            writer=writer,
        )
        self._tunnels[tunnel_id] = tun
        await send_json(
            {
                "type": "tunnel_opened",
                "tunnel_id": tunnel_id,
                "ok": True,
                "target": f"{clean_host}:{port_num}",
            }
        )

        async def _pump_remote_to_ws() -> None:
            try:
                while True:
                    chunk = await reader.read(TUNNEL_READ_CHUNK)
                    if not chunk:
                        break
                    await send_json(
                        {
                            "type": "tunnel_data",
                            "tunnel_id": tunnel_id,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Tunnel %s read ended: %s", tunnel_id, exc)
            finally:
                await self.close_tunnel(tunnel_id)
                try:
                    await send_json({"type": "tunnel_close", "tunnel_id": tunnel_id})
                except Exception:
                    pass

        tun.pump_task = asyncio.create_task(_pump_remote_to_ws())

    async def write_tunnel(self, tunnel_id: str, data_b64: str) -> None:
        tun = self._tunnels.get(tunnel_id)
        if tun is None:
            return
        try:
            raw = base64.b64decode(data_b64)
            if raw:
                tun.writer.write(raw)
                await tun.writer.drain()
        except Exception:
            await self.close_tunnel(tunnel_id)

    async def close_tunnel(self, tunnel_id: str) -> None:
        tun = self._tunnels.pop(tunnel_id, None)
        if tun is None:
            return
        if tun.pump_task is not None and not tun.pump_task.done() and tun.pump_task is not asyncio.current_task():
            tun.pump_task.cancel()
        try:
            tun.writer.close()
        except Exception:
            pass

    async def close_client_tunnels(self, owner_id: str) -> None:
        to_close = [tid for tid, t in self._tunnels.items() if t.owner_id == owner_id]
        for tid in to_close:
            await self.close_tunnel(tid)

    async def close_all(self) -> None:
        for tid in list(self._tunnels.keys()):
            await self.close_tunnel(tid)
