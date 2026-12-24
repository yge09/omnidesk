"""Unit & integration tests for OmniDesk v2.2 protocol, security helpers, adaptive quality, and sandboxed file manager."""

import asyncio
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path

from file_manager import FileTransferManager
from protocol import (
    AuthRateLimiter,
    build_connect_code,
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
    parse_ice_servers,
    relay_ws_to_http_base,
    resolve_safe_path,
    verify_password,
    verify_relay_token,
)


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
        self.assertEqual(len(servers), 2)
        self.assertEqual(servers[0]["urls"], ["stun:stun.l.google.com:19302"])
        self.assertEqual(servers[1]["username"], "alice")
        self.assertEqual(servers[1]["credential"], "s3cr3t")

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
        self.assertEqual(clamp_stream_config(120, 10, 5.0), (30, 20, 1.0))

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


if __name__ == "__main__":
    unittest.main()
