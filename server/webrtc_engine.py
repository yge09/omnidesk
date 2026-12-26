"""WebRTC ultra-high-refresh (up to 4K 144Hz) video, optional system audio & DataChannel input engine."""

from __future__ import annotations

import asyncio
import fractions
import json
import logging
import re
import time
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple

logger = logging.getLogger("omnidesk.webrtc")

VIDEO_CLOCK_RATE = 90000
VIDEO_TIME_BASE = fractions.Fraction(1, VIDEO_CLOCK_RATE)
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_SAMPLES_PER_FRAME = 960  # 20ms Opus frame at 48kHz

try:
    import numpy as np
    from av import AudioFrame, VideoFrame
    from aiortc import (
        MediaStreamTrack,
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
    MediaStreamTrack = object  # type: ignore
    RTCRtpSender = None  # type: ignore
    np = None  # type: ignore
    AudioFrame = None  # type: ignore

try:
    import sounddevice as sd

    AUDIO_CAPTURE_AVAILABLE = WEBRTC_AVAILABLE
except Exception:
    sd = None  # type: ignore
    AUDIO_CAPTURE_AVAILABLE = False


def detect_hw_h264_encoder() -> str:
    """Detect available hardware H.264 encoder in PyAV/FFmpeg (VideoToolbox / NVENC / QSV / AMF)."""
    if not WEBRTC_AVAILABLE:
        return "none"
    try:
        import av as _av

        for name, label in (
            ("h264_videotoolbox", "Apple VideoToolbox"),
            ("h264_nvenc", "NVIDIA NVENC"),
            ("h264_qsv", "Intel QuickSync"),
            ("h264_amf", "AMD AMF"),
        ):
            try:
                _av.codec.Codec(name, "w")
                return label
            except Exception:
                continue
    except Exception:
        pass
    return "Software H.264/VP8"


HW_ENCODER_NAME = detect_hw_h264_encoder()


def inject_sdp_bitrate(sdp: str, bitrate_kbps: int) -> str:
    """Inject b=AS / x-google-max-bitrate hints into video media section for 2K/4K 144Hz quality."""
    if not sdp or bitrate_kbps <= 0:
        return sdp
    kbps = max(500, min(50000, int(bitrate_kbps)))
    min_kbps = max(300, kbps // 4)
    start_kbps = max(500, kbps // 2)

    lines = sdp.splitlines()
    out: List[str] = []
    in_video = False
    inserted_as = False

    for line in lines:
        if line.startswith("m=video"):
            in_video = True
            inserted_as = False
            out.append(line)
            continue
        if line.startswith("m=") and not line.startswith("m=video"):
            in_video = False
            out.append(line)
            continue
        if in_video and line.startswith("b=AS:"):
            # Replace existing AS line
            out.append(f"b=AS:{kbps}")
            inserted_as = True
            continue
        if in_video and line.startswith("c=") and not inserted_as:
            out.append(line)
            out.append(f"b=AS:{kbps}")
            inserted_as = True
            continue
        if in_video and line.startswith("a=fmtp:") and "apt=" not in line and "x-google-max-bitrate" not in line:
            out.append(
                f"{line};x-google-min-bitrate={min_kbps};x-google-start-bitrate={start_kbps};x-google-max-bitrate={kbps}"
            )
            continue
        out.append(line)

    # Preserve SDP CRLF ending
    sep = "\r\n" if "\r\n" in sdp else "\n"
    result = sep.join(out)
    if sdp.endswith(sep):
        result += sep
    return result


class ScreenVideoStreamTrack(VideoStreamTrack):  # type: ignore[misc]
    """Streams live desktop frames up to 4K 144Hz using true monotonic 90kHz RTP timestamps."""

    kind = "video"

    def __init__(self, capturer: Any, get_config: Callable[[], Tuple[int, float, int]]) -> None:
        super().__init__()
        self.capturer = capturer
        self.get_config = get_config
        self._start_ts: Optional[float] = None
        self._last_frame_ts = 0.0
        self._last_pts = 0
        self._last_rgb: Any = None

    async def recv(self) -> Any:
        fps, scale, max_height = self.get_config()
        target_fps = max(1, min(144, int(fps)))
        interval = 1.0 / target_fps

        now = time.monotonic()
        if self._start_ts is None:
            self._start_ts = now
        else:
            wait = interval - (now - self._last_frame_ts)
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
        self._last_frame_ts = now

        # True wall-clock 90kHz RTP timestamp (breaks aiortc's default 30 FPS next_timestamp() cap!)
        pts = int((now - self._start_ts) * VIDEO_CLOCK_RATE)
        if pts <= self._last_pts:
            pts = self._last_pts + max(1, int(VIDEO_CLOCK_RATE / target_fps))
        self._last_pts = pts

        loop = asyncio.get_running_loop()
        try:
            rgb_array = await loop.run_in_executor(
                None,
                self.capturer.grab_rgb_array,
                scale,
                max_height,
            )
            self._last_rgb = rgb_array
        except Exception as exc:
            if self._last_rgb is not None:
                logger.debug("Transient capture error (%s); reusing last frame", exc)
                rgb_array = self._last_rgb
            else:
                logger.warning("Initial WebRTC capture error (%s); retrying...", exc)
                await asyncio.sleep(0.5)
                raise

        frame = VideoFrame.from_ndarray(rgb_array, format="rgb24")
        frame.pts = pts
        frame.time_base = VIDEO_TIME_BASE
        return frame


class HostAudioStreamTrack(MediaStreamTrack):  # type: ignore[misc]
    """Captures host audio (system loopback / default input via sounddevice) into WebRTC stereo Opus."""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._pts = 0
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=25)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stream: Any = None
        self._closed = False

    def _ensure_stream(self) -> None:
        if self._stream is not None or self._closed or sd is None or np is None:
            return
        self._loop = asyncio.get_running_loop()

        def _callback(indata: Any, frames: int, _time_info: Any, _status: Any) -> None:
            if self._closed or self._loop is None:
                return
            pcm = np.clip(indata, -1.0, 1.0)
            pcm_i16 = (pcm * 32767.0).astype(np.int16)
            try:
                self._loop.call_soon_threadsafe(self._enqueue_nowait, pcm_i16)
            except Exception:
                pass

        try:
            self._stream = sd.InputStream(
                samplerate=AUDIO_SAMPLE_RATE,
                channels=AUDIO_CHANNELS,
                blocksize=AUDIO_SAMPLES_PER_FRAME,
                dtype="float32",
                callback=_callback,
            )
            self._stream.start()
        except Exception as exc:
            logger.warning("Host audio capture could not start (%s); sending silence", exc)
            self._stream = None

    def _enqueue_nowait(self, pcm_i16: Any) -> None:
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._queue.put_nowait(pcm_i16)
        except asyncio.QueueFull:
            pass

    async def recv(self) -> Any:
        self._ensure_stream()
        try:
            pcm_i16 = await asyncio.wait_for(self._queue.get(), timeout=0.05)
        except asyncio.TimeoutError:
            pcm_i16 = np.zeros((AUDIO_SAMPLES_PER_FRAME, AUDIO_CHANNELS), dtype=np.int16)

        # Packed stereo s16 expects shape (1, samples * channels)
        packed = pcm_i16.reshape(1, -1)
        frame = AudioFrame.from_ndarray(packed, format="s16", layout="stereo")
        frame.sample_rate = AUDIO_SAMPLE_RATE
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, AUDIO_SAMPLE_RATE)
        self._pts += AUDIO_SAMPLES_PER_FRAME
        return frame

    def stop(self) -> None:
        self._closed = True
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        super().stop()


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
        self._tracks: Dict[str, List[Any]] = {}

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
        get_config: Callable[[], Tuple[int, float, int]],
        send_signal: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
        enable_audio: bool = False,
        bitrate_kbps: int = 8000,
    ) -> Dict[str, Any]:
        if not WEBRTC_AVAILABLE:
            return {
                "type": "webrtc_error",
                "message": "被控端未安装 aiortc / av，已自动使用 JPEG 模式",
            }

        await self.close_client(client_id)
        pc = RTCPeerConnection(configuration=self._build_rtc_config())
        self._pcs[client_id] = pc
        tracks: List[Any] = []
        self._tracks[client_id] = tracks

        @pc.on("connectionstatechange")
        async def on_state_change() -> None:
            logger.info("WebRTC [%s] state: %s", client_id, pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await self.close_client(client_id)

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

        @pc.on("track")
        def on_remote_track(track: Any) -> None:
            """Play incoming remote microphone audio track from controller on host speaker."""
            if getattr(track, "kind", "") != "audio" or sd is None or np is None:
                return
            logger.info("WebRTC [%s] Remote microphone audio track attached", client_id)

            async def _consume_mic() -> None:
                out_stream = None
                try:
                    out_stream = sd.OutputStream(
                        samplerate=AUDIO_SAMPLE_RATE,
                        channels=1,
                        dtype="int16",
                    )
                    out_stream.start()
                    while True:
                        frame = await track.recv()
                        arr = frame.to_ndarray()
                        if arr.ndim == 2:
                            arr = arr.mean(axis=0) if arr.shape[0] <= 2 else arr[:, 0]
                        if arr.dtype != np.int16:
                            if np.issubdtype(arr.dtype, np.floating):
                                arr = np.clip(arr, -1.0, 1.0)
                                arr = (arr * 32767.0).astype(np.int16)
                            else:
                                arr = arr.astype(np.int16)
                        out_stream.write(arr.reshape(-1, 1))
                except Exception:
                    pass
                finally:
                    if out_stream is not None:
                        try:
                            out_stream.stop()
                            out_stream.close()
                        except Exception:
                            pass

            asyncio.create_task(_consume_mic())

        # Attach high-refresh video track (up to 4K 144Hz)
        video_track = ScreenVideoStreamTrack(self.capturer, get_config)
        tracks.append(video_track)
        pc.addTrack(video_track)

        # Optionally attach host audio track when requested and supported
        audio_attached = False
        if enable_audio and AUDIO_CAPTURE_AVAILABLE and "m=audio" in sdp:
            try:
                audio_track = HostAudioStreamTrack()
                tracks.append(audio_track)
                pc.addTrack(audio_track)
                audio_attached = True
            except Exception as exc:
                logger.warning("Skipping audio track: %s", exc)

        self._prefer_low_latency_codecs(pc)

        offer = RTCSessionDescription(sdp=sdp, type=sdp_type)
        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        answer = RTCSessionDescription(
            sdp=inject_sdp_bitrate(answer.sdp, bitrate_kbps),
            type=answer.type,
        )
        await pc.setLocalDescription(answer)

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

        final_sdp = inject_sdp_bitrate(pc.localDescription.sdp, bitrate_kbps)
        return {
            "type": "webrtc_answer",
            "sdp": final_sdp,
            "sdp_type": pc.localDescription.type,
            "audio_attached": audio_attached,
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
        for track in self._tracks.pop(client_id, []):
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
