"""WebRTC low-latency video streaming & DataChannel input engine using aiortc."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, Coroutine, Dict, List, Optional

logger = logging.getLogger("omnidesk.webrtc")

try:
    import numpy as np  # noqa: F401
    from av import VideoFrame
    from aiortc import (
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
        VideoStreamTrack,
    )
    from aiortc.sdp import candidate_from_sdp

    WEBRTC_AVAILABLE = True
except ImportError:
    WEBRTC_AVAILABLE = False
    VideoStreamTrack = object  # type: ignore
    RTCRtpSender = None  # type: ignore


class ScreenVideoStreamTrack(VideoStreamTrack):  # type: ignore[misc]
    """Streams live desktop frames from ScreenCapturer into WebRTC with resilience."""

    kind = "video"

    def __init__(self, capturer: Any, get_config: Callable[[], tuple[int, float]]) -> None:
        super().__init__()
        self.capturer = capturer
        self.get_config = get_config
        self._last_frame_ts = 0.0
        self._last_rgb: Any = None

    async def recv(self) -> Any:
        fps, scale = self.get_config()
        interval = 1.0 / max(1, fps)
        now = time.monotonic()
        wait = interval - (now - self._last_frame_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_frame_ts = time.monotonic()

        pts, time_base = await self.next_timestamp()
        loop = asyncio.get_running_loop()
        try:
            rgb_array = await loop.run_in_executor(None, self.capturer.grab_rgb_array, scale)
            self._last_rgb = rgb_array
        except Exception as exc:
            if self._last_rgb is not None:
                logger.debug("Transient capture error (%s); reusing last frame", exc)
                rgb_array = self._last_rgb
            else:
                raise
        frame = VideoFrame.from_ndarray(rgb_array, format="rgb24")
        frame.pts = pts
        frame.time_base = time_base
        return frame


class WebRTCSessionManager:
    """Manages per-client RTCPeerConnection lifecycles on the host agent."""

    def __init__(
        self,
        capturer: Any,
        input_controller: Any,
        ice_servers: List[Dict[str, Any]],
    ) -> None:
        self.capturer = capturer
        self.input_controller = input_controller
        self.ice_servers = ice_servers
        self._pcs: Dict[str, Any] = {}
        self._tracks: Dict[str, Any] = {}

    def _build_rtc_config(self) -> Any:
        servers = []
        for s in self.ice_servers:
            servers.append(
                RTCIceServer(
                    urls=s.get("urls", []),
                    username=s.get("username"),
                    credential=s.get("credential"),
                )
            )
        return RTCConfiguration(iceServers=servers)

    def _prefer_low_latency_codecs(self, pc: Any) -> None:
        """Prefer H.264 then VP8 for broad browser hardware decode & low latency."""
        if RTCRtpSender is None:
            return
        try:
            caps = RTCRtpSender.getCapabilities("video")
            if not caps or not getattr(caps, "codecs", None):
                return
            h264 = [c for c in caps.codecs if c.mimeType.lower() == "video/h264"]
            vp8 = [c for c in caps.codecs if c.mimeType.lower() == "video/vp8"]
            others = [c for c in caps.codecs if c.mimeType.lower() not in ("video/h264", "video/vp8")]
            ordered = h264 + vp8 + others
            for transceiver in pc.getTransceivers():
                if transceiver.kind == "video" and hasattr(transceiver, "setCodecPreferences"):
                    transceiver.setCodecPreferences(ordered)
        except Exception as exc:
            logger.debug("Codec preference hint skipped: %s", exc)

    async def handle_offer(
        self,
        client_id: str,
        sdp: str,
        sdp_type: str,
        get_config: Callable[[], tuple[int, float]],
        send_signal: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
    ) -> Dict[str, Any]:
        if not WEBRTC_AVAILABLE:
            return {
                "type": "webrtc_error",
                "message": "被控端未安装 aiortc / av，已自动使用 JPEG 模式",
            }

        await self.close_client(client_id)
        pc = RTCPeerConnection(configuration=self._build_rtc_config())
        self._pcs[client_id] = pc

        @pc.on("connectionstatechange")
        async def on_state_change() -> None:
            logger.info("WebRTC [%s] state: %s", client_id, pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await self.close_client(client_id)

        @pc.on("iceconnectionstatechange")
        async def on_ice_state_change() -> None:
            logger.debug("WebRTC [%s] ICE state: %s", client_id, pc.iceConnectionState)

        @pc.on("datachannel")
        def on_datachannel(channel: Any) -> None:
            logger.info("WebRTC [%s] DataChannel opened: %s", client_id, channel.label)

            @channel.on("message")
            def on_message(message: Any) -> None:
                if not isinstance(message, str):
                    return
                try:
                    payload = json.loads(message)
                    self.input_controller.handle_event(payload)
                except Exception as exc:
                    logger.debug("DataChannel event error: %s", exc)

        # Attach live screen video track
        video_track = ScreenVideoStreamTrack(self.capturer, get_config)
        self._tracks[client_id] = video_track
        pc.addTrack(video_track)
        self._prefer_low_latency_codecs(pc)

        offer = RTCSessionDescription(sdp=sdp, type=sdp_type)
        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # Wait up to 5 seconds for ICE gathering (including cross-region STUN/TURN candidates)
        gathering_done = asyncio.Event()
        if pc.iceGatheringState == "complete":
            gathering_done.set()

        @pc.on("icegatheringstatechange")
        def on_gathering_state_change() -> None:
            if pc.iceGatheringState == "complete":
                gathering_done.set()

        try:
            await asyncio.wait_for(gathering_done.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("WebRTC [%s] ICE gathering timed out; proceeding with gathered candidates", client_id)

        return {
            "type": "webrtc_answer",
            "sdp": pc.localDescription.sdp,
            "sdp_type": pc.localDescription.type,
        }

    async def handle_ice(self, client_id: str, candidate_dict: Optional[Dict[str, Any]]) -> None:
        if not WEBRTC_AVAILABLE or not candidate_dict:
            return
        pc = self._pcs.get(client_id)
        if pc is None:
            return
        cand_str = candidate_dict.get("candidate", "")
        if not cand_str:
            return
        try:
            raw = cand_str.split("candidate:", 1)[-1] if "candidate:" in cand_str else cand_str
            cand = candidate_from_sdp(raw)
            cand.sdpMid = candidate_dict.get("sdpMid")
            cand.sdpMLineIndex = candidate_dict.get("sdpMLineIndex")
            await pc.addIceCandidate(cand)
        except Exception as exc:
            logger.debug("Ignoring ICE candidate for %s: %s", client_id, exc)

    async def close_client(self, client_id: str) -> None:
        track = self._tracks.pop(client_id, None)
        if track is not None:
            try:
                track.stop()
            except Exception:
                pass
        pc = self._pcs.pop(client_id, None)
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    async def close_all(self) -> None:
        for cid in list(self._pcs.keys()):
            await self.close_client(cid)
