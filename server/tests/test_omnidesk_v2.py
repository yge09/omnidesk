"""Unit & integration tests for OmniDesk v2.2 protocol, security helpers, adaptive quality, and sandboxed file manager."""

import asyncio
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path

from file_manager import FileTransferManager
from port_forward import TunnelManager
from protocol import (
    AuthRateLimiter,
    QUALITY_PRESETS,
    build_connect_code,
    build_lan_announce_payload,
    build_wol_magic_packet,
    clamp_stream_config,
    compute_adaptive_quality,
    discover_host_addresses,
    extract_client_ip,
    format_device_id,
    generate_access_password,
    generate_device_id,
    is_allowed_local_origin,
    is_direct_loopback_request,
    load_or_create_host_credentials,
    merge_ice_servers,
    normalize_mac_address,
    normalize_password_policy,
    parse_ice_env_specs,
    parse_ice_servers,
    parse_lan_announce_payload,
    relay_ws_to_http_base,
    resolve_quality_preset,
    resolve_safe_path,
    should_rotate_password,
    verify_password,
    verify_relay_token,
)
from webrtc_engine import detect_hw_h264_encoder, inject_sdp_bitrate


class TestOmniDeskV2(unittest.TestCase):
    def test_auth_and_rate_limiter(self) -> None:
        self.assertTrue(verify_password("Pass#2026", "Pass#2026"))
        self.assertFalse(verify_password("wrong", "Pass#2026"))
        self.assertFalse(verify_password("", ""))
        limiter = AuthRateLimiter(max_failures=2, window_seconds=30.0)
        limiter.record_failure("10.0.0.1", now=10.0)
        self.assertFalse(limiter.is_blocked("10.0.0.1", now=11.0))
        limiter.record_failure("10.0.0.1", now=12.0)
        self.assertTrue(limiter.is_blocked("10.0.0.1", now=13.0))
        self.assertFalse(limiter.is_blocked("10.0.0.1", now=45.0))

    def test_relay_token_verification(self) -> None:
        self.assertTrue(verify_relay_token("", ""))
        self.assertTrue(verify_relay_token("secret-token", "secret-token"))
        self.assertFalse(verify_relay_token("", "secret-token"))
        self.assertFalse(verify_relay_token("wrong-token", "secret-token"))

    def test_extract_client_ip_proxy_headers(self) -> None:
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"X-Real-IP": "203.0.113.5"}),
            "203.0.113.5",
        )
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"X-Forwarded-For": "198.51.100.8, 127.0.0.1"}),
            "198.51.100.8",
        )
        # Direct public peer MUST NOT spoof X-Forwarded-For
        self.assertEqual(
            extract_client_ip("203.0.113.99", {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "5.6.7.8"}),
            "203.0.113.99",
        )
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"X-Real-IP": "203.0.113.5"}, trust_proxy=False),
            "127.0.0.1",
        )

    def test_adaptive_quality_by_rtt(self) -> None:
        self.assertEqual(compute_adaptive_quality(85, 20), 85)
        self.assertEqual(compute_adaptive_quality(85, 150), 65)
        self.assertEqual(compute_adaptive_quality(85, 250), 55)
        self.assertEqual(compute_adaptive_quality(85, 400), 42)
        # Never raises quality above user's base setting
        self.assertEqual(compute_adaptive_quality(45, 250), 45)

    def test_ice_server_parsing(self) -> None:
        servers = parse_ice_servers(
            stun_urls=["stun:stun.l.google.com:19302"],
            turn_specs=["turn:turn.example.com:3478|alice|s3cr3t"],
        )
        # Auto-derives stun:turn.example.com:3478 + explicit STUN + UDP TURN + TCP TURN
        self.assertEqual(len(servers), 4)
        self.assertEqual(servers[0]["urls"], ["stun:turn.example.com:3478"])
        self.assertEqual(servers[1]["urls"], ["stun:stun.l.google.com:19302"])
        self.assertEqual(servers[2]["urls"], ["turn:turn.example.com:3478?transport=udp"])
        self.assertEqual(servers[2]["username"], "alice")
        self.assertEqual(servers[2]["credential"], "s3cr3t")
        self.assertEqual(servers[3]["urls"], ["turn:turn.example.com:3478?transport=tcp"])

        self.assertEqual(
            parse_ice_env_specs("turn:1.2.3.4:3478|u|p, turn:5.6.7.8:3478|u2|p2"),
            ["turn:1.2.3.4:3478|u|p", "turn:5.6.7.8:3478|u2|p2"],
        )
        merged = merge_ice_servers(servers, [{"urls": ["stun:stun.l.google.com:19302"]}])
        self.assertEqual(len(merged), 4)

    def test_path_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            safe = resolve_safe_path(root, "sub/hello.txt")
            self.assertTrue(str(safe).startswith(str(root.resolve())))
            with self.assertRaises(PermissionError):
                resolve_safe_path(root, "../../etc/passwd")

    def test_file_mkdir_rename_delete_and_root_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = FileTransferManager(root)

            res_mk = mgr.mkdir("", "project")
            self.assertTrue(res_mk["ok"])
            self.assertTrue((root / "project").is_dir())

            # Create a file inside and rename it
            (root / "project" / "a.txt").write_text("hello", encoding="utf-8")
            res_ren = mgr.rename_item("project/a.txt", "b.txt")
            self.assertTrue(res_ren["ok"])
            self.assertFalse((root / "project" / "a.txt").exists())
            self.assertTrue((root / "project" / "b.txt").exists())

            # Reject illegal names and root deletion/rename
            with self.assertRaises(ValueError):
                mgr.mkdir("", "../escape")
            with self.assertRaises(PermissionError):
                mgr.delete_item("")
            with self.assertRaises(PermissionError):
                mgr.rename_item("", "hacked")

            # Delete file and recursive folder
            self.assertTrue(mgr.delete_item("project/b.txt")["ok"])
            self.assertTrue(mgr.delete_item("project")["ok"])
            self.assertFalse((root / "project").exists())

    def test_chunked_upload_and_download_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = FileTransferManager(root)

            payload = b"OmniDesk-v2-WebRTC-FileTransfer!" * 4000
            expected_sha = hashlib.sha256(payload).hexdigest()

            ready = mgr.start_upload("docs", "sample.bin", len(payload), owner_id="client-1")
            tid = ready["transfer_id"]
            chunk_sz = 45000
            for i in range(0, len(payload), chunk_sz):
                ack = mgr.write_upload_chunk(tid, base64.b64encode(payload[i : i + chunk_sz]).decode("ascii"))
                self.assertGreater(ack["received"], 0)
            done = mgr.finish_upload(tid)
            self.assertEqual(done["sha256"], expected_sha)
            self.assertEqual(done["size"], len(payload))

            listing = mgr.list_dir("docs")
            self.assertEqual(listing["path"], "docs")
            self.assertEqual(len(listing["entries"]), 1)
            self.assertEqual(listing["entries"][0]["name"], "sample.bin")

            received_msgs = []

            async def fake_send(msg):
                received_msgs.append(msg)

            asyncio.run(mgr.stream_download("docs/sample.bin", fake_send, chunk_size=32768))
            chunks = [base64.b64decode(m["data"]) for m in received_msgs if m["type"] == "file_download_chunk"]
            reassembled = b"".join(chunks)
            self.assertEqual(reassembled, payload)
            end_msg = [m for m in received_msgs if m["type"] == "file_download_end"][0]
            self.assertEqual(end_msg["sha256"], expected_sha)

    def test_abort_client_uploads_cleans_temp_part_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = FileTransferManager(root)

            ready = mgr.start_upload("", "incomplete.bin", 1024, owner_id="client-a")
            tid = ready["transfer_id"]
            mgr.write_upload_chunk(tid, base64.b64encode(b"partial-data").decode("ascii"))
            self.assertEqual(len(list(root.glob(".*.part"))), 1)

            mgr.abort_client_uploads("client-b")
            self.assertEqual(len(list(root.glob(".*.part"))), 1)

            mgr.abort_client_uploads("client-a")
            self.assertEqual(len(list(root.glob(".*.part"))), 0)
            with self.assertRaises(KeyError):
                mgr.finish_upload(tid)

    def test_stream_config_clamp(self) -> None:
        self.assertEqual(clamp_stream_config(240, 10, 5.0), (144, 20, 1.0))
        self.assertEqual(clamp_stream_config(144, 90, 1.0), (144, 90, 1.0))

    def test_4k144_presets_and_sdp_bitrate(self) -> None:
        p = resolve_quality_preset("esports_4k144")
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["fps"], 144)
        self.assertEqual(p["max_height"], 2160)
        self.assertEqual(p["bitrate_kbps"], 40000)
        self.assertIn("eco", QUALITY_PRESETS)

        sample_sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96 97\r\n"
            "c=IN IP4 0.0.0.0\r\n"
            "a=fmtp:96 level-asymmetry-allowed=1\r\n"
            "a=fmtp:97 apt=96\r\n"
        )
        boosted = inject_sdp_bitrate(sample_sdp, 40000)
        self.assertIn("b=AS:40000", boosted)
        self.assertIn("x-google-max-bitrate=40000", boosted)
        self.assertIn("a=fmtp:97 apt=96\r\n", boosted)

    def test_wol_magic_packet_builder(self) -> None:
        self.assertEqual(normalize_mac_address("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")
        pkt = build_wol_magic_packet("aa:bb:cc:dd:ee:ff")
        self.assertEqual(len(pkt), 102)
        self.assertTrue(pkt.startswith(b"\xff" * 6))
        with self.assertRaises(ValueError):
            normalize_mac_address("invalid-mac")

    def test_resumable_upload_and_streaming_download_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = FileTransferManager(root)
            payload = b"0123456789ABCDEF" * 5000  # 80 KB
            expected_sha = hashlib.sha256(payload).hexdigest()

            # First attempt uploads half then disconnects (resumable preserves .part)
            r1 = mgr.start_upload("big", "archive.bin", len(payload), owner_id="c1", resume=True)
            self.assertEqual(r1["resume_offset"], 0)
            half = len(payload) // 2
            mgr.write_upload_chunk(r1["transfer_id"], base64.b64encode(payload[:half]).decode("ascii"))
            mgr.abort_client_uploads("c1")

            # Second attempt resumes cleanly from midpoint
            r2 = mgr.start_upload("big", "archive.bin", len(payload), owner_id="c2", resume=True)
            self.assertEqual(r2["resume_offset"], half)
            mgr.write_upload_chunk(r2["transfer_id"], base64.b64encode(payload[half:]).decode("ascii"))
            done = mgr.finish_upload(r2["transfer_id"])
            self.assertEqual(done["sha256"], expected_sha)
            self.assertEqual(done["size"], len(payload))

            # Zero-RAM HTTP streaming download ticket
            ticket = mgr.create_download_ticket("big/archive.bin")
            resolved = mgr.resolve_download_ticket(ticket["ticket"])
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved.read_bytes(), payload)

    def test_tcp_port_forward_tunnel_roundtrip(self) -> None:
        from unittest.mock import patch

        class _FakeWriter:
            def __init__(self, reader: asyncio.StreamReader) -> None:
                self._reader = reader
                self.written = bytearray()
                self.closed = False

            def write(self, data: bytes) -> None:
                self.written.extend(data)
                self._reader.feed_data(b"ECHO:" + data)

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                if not self.closed:
                    self.closed = True
                    self._reader.feed_eof()

            async def wait_closed(self) -> None:
                pass

        async def _run() -> None:
            mgr = TunnelManager()
            received = []

            async def fake_send(msg):
                received.append(msg)

            async def fake_open_connection(_host, _port):
                r = asyncio.StreamReader()
                w = _FakeWriter(r)
                return r, w

            # Invalid port check
            bad = await mgr.probe_tcp("127.0.0.1", 70000)
            self.assertFalse(bad["ok"])

            with patch("asyncio.open_connection", side_effect=fake_open_connection):
                probe = await mgr.probe_tcp("127.0.0.1", 22)
                self.assertTrue(probe["ok"])

                await mgr.open_tunnel("client-1", "tun-1", "127.0.0.1", 22, fake_send)
                self.assertTrue(any(m.get("type") == "tunnel_opened" and m.get("ok") for m in received))
                await mgr.write_tunnel("tun-1", base64.b64encode(b"ping-omnidesk").decode("ascii"))
                await asyncio.sleep(0.05)
                data_msgs = [base64.b64decode(m["data"]) for m in received if m.get("type") == "tunnel_data"]
                self.assertIn(b"ECHO:ping-omnidesk", b"".join(data_msgs))
                await mgr.close_client_tunnels("client-1")

        asyncio.run(_run())

    def test_uu_style_auto_credentials_and_persistence(self) -> None:
        dev_id = generate_device_id()
        self.assertEqual(len(dev_id), 9)
        self.assertTrue(dev_id.isdigit())
        self.assertNotEqual(dev_id[0], "0")
        self.assertEqual(len(format_device_id(dev_id).split(" ")), 3)

        pwd = generate_access_password()
        self.assertRegex(pwd, r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "host_config.json"
            first = load_or_create_host_credentials(config_path=cfg)
            self.assertTrue(cfg.exists())
            second = load_or_create_host_credentials(config_path=cfg)
            self.assertEqual(first["device_id"], second["device_id"])
            self.assertEqual(first["password"], second["password"])

            # Temporary password does not overwrite saved permanent password
            temp = load_or_create_host_credentials(config_path=cfg, temp_password=True)
            self.assertEqual(temp["password_source"], "temporary")
            third = load_or_create_host_credentials(config_path=cfg)
            self.assertEqual(third["password"], first["password"])

    def test_connect_code_and_host_discovery(self) -> None:
        code = build_connect_code(
            mode="relay",
            addr="https://remote.example.com",
            password="K7M4-P9X2",
            device_id="842 910 356",
            name="office-pc",
        )
        self.assertTrue(code.startswith("omnidesk://connect?"))
        self.assertIn("id=842910356", code)
        self.assertIn("pwd=K7M4-P9X2", code)
        self.assertEqual(relay_ws_to_http_base("wss://remote.example.com/ws/host"), "https://remote.example.com")

        net = discover_host_addresses(8765)
        self.assertTrue(net["primary_url"].startswith("http://"))
        self.assertTrue(any(u["kind"] == "local" for u in net["urls"]))

    def test_local_control_api_security_guards(self) -> None:
        self.assertTrue(is_direct_loopback_request("127.0.0.1", {}))
        self.assertTrue(is_direct_loopback_request("::1", {}))
        # Reject LAN peers and reverse-proxied requests even when remote is 127.0.0.1
        self.assertFalse(is_direct_loopback_request("192.168.1.50", {}))
        self.assertFalse(is_direct_loopback_request("127.0.0.1", {"X-Forwarded-For": "203.0.113.5"}))
        self.assertFalse(is_direct_loopback_request("127.0.0.1", {"X-Real-IP": "203.0.113.5"}))

        self.assertTrue(is_allowed_local_origin(None))
        self.assertTrue(is_allowed_local_origin("http://127.0.0.1:18765"))
        self.assertTrue(is_allowed_local_origin("tauri://localhost"))
        self.assertTrue(is_allowed_local_origin("http://tauri.localhost"))
        self.assertFalse(is_allowed_local_origin("https://evil.example.com"))

    def test_v4_password_policy_lan_discovery_and_hw_encoder(self) -> None:
        self.assertEqual(normalize_password_policy("on_disconnect"), "on_disconnect")
        self.assertEqual(normalize_password_policy("12h"), "12h")
        self.assertEqual(normalize_password_policy("24h"), "24h")
        self.assertEqual(normalize_password_policy("invalid"), "manual")

        self.assertFalse(should_rotate_password("manual", 0.0, now=100000.0))
        self.assertFalse(should_rotate_password("on_disconnect", 0.0, now=100000.0))
        self.assertFalse(should_rotate_password("12h", 1000.0, now=1000.0 + 3600.0))
        self.assertTrue(should_rotate_password("12h", 1000.0, now=1000.0 + 12 * 3600.0 + 1.0))
        self.assertFalse(should_rotate_password("24h", 1000.0, now=1000.0 + 12 * 3600.0))
        self.assertTrue(should_rotate_password("24h", 1000.0, now=1000.0 + 24 * 3600.0 + 1.0))

        raw = build_lan_announce_payload(
            {
                "device_id": "842910356",
                "device_id_formatted": "842 910 356",
                "hostname": "studio-mac",
                "platform": "Darwin",
                "port": 8765,
                "mac": "AA:BB:CC:DD:EE:FF",
                "password": "SHOULD-NEVER-LEAK",
                "webrtc_available": True,
                "max_fps": 144,
            }
        )
        self.assertNotIn(b"SHOULD-NEVER-LEAK", raw)
        parsed = parse_lan_announce_payload(raw, "192.168.1.88")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["addr"], "http://192.168.1.88:8765")
        self.assertEqual(parsed["device_id"], "842910356")
        self.assertEqual(parsed["hostname"], "studio-mac")
        self.assertIsNone(parse_lan_announce_payload(b"not-json", "192.168.1.88"))

        enc = detect_hw_h264_encoder()
        self.assertIsInstance(enc, str)
        self.assertTrue(len(enc) > 0)


if __name__ == "__main__":
    unittest.main()
