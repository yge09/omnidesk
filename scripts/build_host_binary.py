#!/usr/bin/env python3
"""Build standalone omnidesk-host binary via PyInstaller for Tauri Desktop bundling."""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "server"
OUT_DIR = ROOT / "clients" / "desktop-tauri" / "src-tauri" / "binaries"
WORK_DIR = ROOT / "build" / "pyinstaller-work"
SPEC_DIR = ROOT / "build" / "pyinstaller-spec"


def has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def smoke_test_binary(binary: Path) -> None:
    print(f"==> Smoke testing {binary} ...")
    res = subprocess.run(
        [str(binary), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"--help failed (code {res.returncode}): {res.stderr}")

    tmp_cfg = Path(tempfile.gettempdir()) / "omnidesk_smoke_host_config.json"
    if tmp_cfg.exists():
        tmp_cfg.unlink()

    port = 18769
    proc = subprocess.Popen(
        [
            str(binary),
            "--direct",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--config-path",
            str(tmp_cfg),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        url = f"http://127.0.0.1:{port}/api/local-host-info"
        deadline = time.monotonic() + 20.0
        last_err = ""
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                raise RuntimeError(f"omnidesk-host exited prematurely ({proc.returncode}):\n{out}\n{err}")
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("status") == "ok" and len(str(data.get("device_id", ""))) == 9 and data.get("password"):
                        print(
                            f"    OK! Auto-generated ID={data['device_id_formatted']}, "
                            f"WebRTC={data.get('webrtc_available')}, primary={data.get('primary_url')}"
                        )
                        return
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.5)
        raise RuntimeError(f"Timed out waiting for {url}: {last_err}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if tmp_cfg.exists():
            try:
                tmp_cfg.unlink()
            except OSError:
                pass


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    SPEC_DIR.mkdir(parents=True, exist_ok=True)

    sep = os.pathsep
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--noconfirm",
        "--clean",
        "--name",
        "omnidesk-host",
        "--paths",
        str(SERVER_DIR),
        "--distpath",
        str(OUT_DIR),
        "--workpath",
        str(WORK_DIR),
        "--specpath",
        str(SPEC_DIR),
        "--add-data",
        f"{SERVER_DIR / 'web'}{sep}web",
        "--collect-submodules",
        "aiohttp",
        "--hidden-import",
        "pynput.keyboard._win32",
        "--hidden-import",
        "pynput.mouse._win32",
        "--hidden-import",
        "pynput.keyboard._darwin",
        "--hidden-import",
        "pynput.mouse._darwin",
        "--hidden-import",
        "pynput.keyboard._xorg",
        "--hidden-import",
        "pynput.mouse._xorg",
        "--hidden-import",
        "mss.windows",
        "--hidden-import",
        "mss.darwin",
        "--hidden-import",
        "mss.linux",
        "--hidden-import",
        "protocol",
        "--hidden-import",
        "file_manager",
        "--hidden-import",
        "port_forward",
        "--hidden-import",
        "webrtc_engine",
    ]

    for opt_pkg in ("aiortc", "av", "pylibsrtp", "sounddevice"):
        if has_module(opt_pkg):
            cmd.extend(["--collect-all", opt_pkg])

    cmd.append(str(SERVER_DIR / "host_agent.py"))

    print("==> Building omnidesk-host binary:")
    print("   ", " ".join(cmd))
    subprocess.run(cmd, check=True)

    ext = ".exe" if platform.system() == "Windows" else ""
    binary = OUT_DIR / f"omnidesk-host{ext}"
    if not binary.is_file():
        raise FileNotFoundError(f"Expected bundled host binary not found: {binary}")

    size_mb = binary.stat().st_size / (1024 * 1024)
    print(f"==> Built {binary} ({size_mb:.1f} MB)")

    smoke_test_binary(binary)

    # Clean intermediate PyInstaller build dir so Tauri build stays clean
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    shutil.rmtree(SPEC_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
