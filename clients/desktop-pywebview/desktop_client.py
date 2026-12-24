#!/usr/bin/env python3
"""Native desktop window wrapper (Windows / macOS / Linux) for OmniDesk Client."""

from __future__ import annotations

import argparse
import functools
import http.server
import socketserver
import threading
from pathlib import Path
from typing import Optional, Tuple

import webview


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class _ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_local_ui_server(ui_dir: Path, preferred_port: int) -> Tuple[_ReusableThreadingHTTPServer, str]:
    """Serve bundled clients/ui over localhost so localStorage, WebRTC & WS work reliably."""
    handler = functools.partial(_QuietHandler, directory=str(ui_dir))
    try:
        server = _ReusableThreadingHTTPServer(("127.0.0.1", preferred_port), handler)
    except OSError:
        server = _ReusableThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/index.html"


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniDesk Desktop Client (PyWebView)")
    parser.add_argument(
        "--url",
        default="",
        help="Remote OmniDesk server URL (leave empty to open bundled multi-device dashboard)",
    )
    parser.add_argument(
        "--local-port",
        type=int,
        default=18765,
        help="Local loopback port for bundled UI (default: 18765, keeps localStorage persistent)",
    )
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=800)
    args = parser.parse_args()

    local_server: Optional[_ReusableThreadingHTTPServer] = None
    target = args.url.strip()
    if not target:
        ui_dir = (Path(__file__).resolve().parent.parent / "ui").resolve()
        local_server, target = _start_local_ui_server(ui_dir, args.local_port)

    try:
        webview.create_window(
            "OmniDesk 远程控制",
            url=target,
            width=args.width,
            height=args.height,
            min_size=(900, 620),
            background_color="#0b0f17",
        )
        webview.start()
    finally:
        if local_server is not None:
            local_server.shutdown()
            local_server.server_close()


if __name__ == "__main__":
    main()
