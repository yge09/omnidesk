"""Sandboxed directory browser, CRUD operations, resumable chunked upload, and streaming download manager."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import secrets
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple

from protocol import (
    DOWNLOAD_TICKET_TTL_SECONDS,
    FILE_CHUNK_SIZE,
    MAX_UPLOAD_BYTES,
    resolve_safe_path,
)


@dataclass
class ActiveUpload:
    transfer_id: str
    owner_id: str
    target_path: Path
    temp_path: Path
    expected_size: int
    received_bytes: int
    resumable: bool
    hasher: Any
    file_obj: Any


class FileTransferManager:
    """Handles directory listing, mkdir/rename/delete, resumable chunked upload, and chunked/streaming download."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._uploads: Dict[str, ActiveUpload] = {}
        # token -> (resolved_path, expires_monotonic)
        self._download_tickets: Dict[str, Tuple[Path, float]] = {}

    def _validate_single_name(self, name: str) -> str:
        clean = (name or "").strip()
        if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean:
            raise ValueError("无效的文件或目录名称")
        return clean

    def list_dir(self, rel_path: str = "") -> Dict[str, Any]:
        target = resolve_safe_path(self.root_dir, rel_path)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {rel_path}")

        entries = []
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if item.name.startswith(".omnidesk.") and item.name.endswith(".part"):
                continue
            try:
                st = item.stat()
                entries.append(
                    {
                        "name": item.name,
                        "is_dir": item.is_dir(),
                        "size": 0 if item.is_dir() else st.st_size,
                        "mtime": int(st.st_mtime),
                    }
                )
            except OSError:
                continue

        rel_current = "" if target == self.root_dir else target.relative_to(self.root_dir).as_posix()
        parent = ""
        if target != self.root_dir:
            parent_path = target.parent
            parent = "" if parent_path == self.root_dir else parent_path.relative_to(self.root_dir).as_posix()

        return {
            "type": "file_list_result",
            "path": rel_current,
            "parent": parent,
            "root_name": self.root_dir.name or str(self.root_dir),
            "entries": entries,
        }

    def mkdir(self, dir_rel_path: str, folder_name: str) -> Dict[str, Any]:
        clean = self._validate_single_name(folder_name)
        parent = resolve_safe_path(self.root_dir, dir_rel_path)
        if not parent.exists() or not parent.is_dir():
            raise FileNotFoundError(f"Parent directory not found: {dir_rel_path}")
        new_rel = f"{dir_rel_path}/{clean}" if dir_rel_path else clean
        target = resolve_safe_path(self.root_dir, new_rel)
        if target.exists():
            raise FileExistsError(f"目标已存在: {clean}")
        target.mkdir(parents=False, exist_ok=False)
        return {
            "type": "file_op_result",
            "op": "mkdir",
            "ok": True,
            "path": target.relative_to(self.root_dir).as_posix(),
            "message": f"已创建文件夹: {clean}",
        }

    def rename_item(self, rel_path: str, new_name: str) -> Dict[str, Any]:
        clean_new = self._validate_single_name(new_name)
        src = resolve_safe_path(self.root_dir, rel_path)
        if src == self.root_dir:
            raise PermissionError("不能重命名根目录")
        if not src.exists():
            raise FileNotFoundError(f"目标不存在: {rel_path}")
        dst = (src.parent / clean_new).resolve()
        dst.relative_to(self.root_dir)
        if dst.exists():
            raise FileExistsError(f"目标名称已存在: {clean_new}")
        src.rename(dst)
        return {
            "type": "file_op_result",
            "op": "rename",
            "ok": True,
            "path": dst.relative_to(self.root_dir).as_posix(),
            "message": f"已重命名为: {clean_new}",
        }

    def delete_item(self, rel_path: str) -> Dict[str, Any]:
        target = resolve_safe_path(self.root_dir, rel_path)
        if target == self.root_dir:
            raise PermissionError("不能删除根目录")
        if not target.exists():
            raise FileNotFoundError(f"目标不存在: {rel_path}")
        name = target.name
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return {
            "type": "file_op_result",
            "op": "delete",
            "ok": True,
            "path": rel_path,
            "message": f"已删除: {name}",
        }

    def create_download_ticket(self, rel_path: str) -> Dict[str, Any]:
        """Issue a short-lived HTTP streaming download ticket (zero browser RAM for multi-GB files)."""
        target = resolve_safe_path(self.root_dir, rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        self._prune_tickets()
        token = secrets.token_urlsafe(24)
        self._download_tickets[token] = (target, time.monotonic() + DOWNLOAD_TICKET_TTL_SECONDS)
        return {
            "type": "file_download_ticket",
            "ticket": token,
            "filename": target.name,
            "size": target.stat().st_size,
            "path": rel_path,
        }

    def _prune_tickets(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, (_, exp) in self._download_tickets.items() if exp <= now]
        for tok in expired:
            self._download_tickets.pop(tok, None)

    def resolve_download_ticket(self, token: str) -> Optional[Path]:
        """Resolve a valid (non-expired) streaming download ticket."""
        self._prune_tickets()
        entry = self._download_tickets.get(token)
        if entry is None:
            return None
        path, exp = entry
        if time.monotonic() > exp or not path.exists() or not path.is_file():
            self._download_tickets.pop(token, None)
            return None
        return path

    def start_upload(
        self,
        dir_rel_path: str,
        filename: str,
        expected_size: int,
        owner_id: str = "",
        resume: bool = False,
    ) -> Dict[str, Any]:
        clean_name = Path(filename).name
        if not clean_name or clean_name in {".", ".."}:
            raise ValueError("Invalid filename")
        if expected_size < 0 or expected_size > MAX_UPLOAD_BYTES:
            raise ValueError("File size exceeds allowed limit")

        target_dir = resolve_safe_path(self.root_dir, dir_rel_path)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = resolve_safe_path(
            self.root_dir,
            f"{dir_rel_path}/{clean_name}" if dir_rel_path else clean_name,
        )

        transfer_id = uuid.uuid4().hex
        hasher = hashlib.sha256()
        resume_offset = 0

        if resume:
            key_hash = hashlib.sha1(f"{target_path}:{expected_size}".encode("utf-8")).hexdigest()[:12]
            temp_path = target_path.with_name(f".omnidesk.{key_hash}.part")
            if temp_path.exists() and temp_path.is_file():
                existing_size = temp_path.stat().st_size
                if 0 < existing_size <= expected_size:
                    with open(temp_path, "rb") as rf:
                        while True:
                            blk = rf.read(256 * 1024)
                            if not blk:
                                break
                            hasher.update(blk)
                    resume_offset = existing_size
                    fobj = open(temp_path, "ab")
                else:
                    fobj = open(temp_path, "wb")
            else:
                fobj = open(temp_path, "wb")
        else:
            temp_path = target_path.with_name(f".{target_path.name}.{transfer_id[:8]}.part")
            fobj = open(temp_path, "wb")

        self._uploads[transfer_id] = ActiveUpload(
            transfer_id=transfer_id,
            owner_id=owner_id,
            target_path=target_path,
            temp_path=temp_path,
            expected_size=expected_size,
            received_bytes=resume_offset,
            resumable=resume,
            hasher=hasher,
            file_obj=fobj,
        )
        return {
            "type": "file_upload_ready",
            "transfer_id": transfer_id,
            "chunk_size": FILE_CHUNK_SIZE,
            "resume_offset": resume_offset,
        }

    def write_upload_chunk(self, transfer_id: str, data_b64: str) -> Dict[str, Any]:
        up = self._uploads.get(transfer_id)
        if up is None:
            raise KeyError("Unknown upload transfer_id")
        raw = base64.b64decode(data_b64)
        if up.received_bytes + len(raw) > MAX_UPLOAD_BYTES:
            self.abort_upload(transfer_id, keep_part=False)
            raise ValueError("Upload exceeded maximum allowed size")
        up.file_obj.write(raw)
        up.hasher.update(raw)
        up.received_bytes += len(raw)
        return {
            "type": "file_upload_ack",
            "transfer_id": transfer_id,
            "received": up.received_bytes,
            "total": up.expected_size,
        }

    def finish_upload(self, transfer_id: str) -> Dict[str, Any]:
        up = self._uploads.pop(transfer_id, None)
        if up is None:
            raise KeyError("Unknown upload transfer_id")
        try:
            up.file_obj.flush()
            up.file_obj.close()
            os.replace(up.temp_path, up.target_path)
        except Exception:
            try:
                if up.temp_path.exists():
                    up.temp_path.unlink()
            except OSError:
                pass
            raise
        return {
            "type": "file_upload_done",
            "transfer_id": transfer_id,
            "filename": up.target_path.name,
            "size": up.received_bytes,
            "sha256": up.hasher.hexdigest(),
        }

    def abort_upload(self, transfer_id: str, keep_part: bool = False) -> None:
        up = self._uploads.pop(transfer_id, None)
        if up is not None:
            try:
                up.file_obj.flush()
                up.file_obj.close()
            except Exception:
                pass
            if not keep_part:
                try:
                    if up.temp_path.exists():
                        up.temp_path.unlink()
                except OSError:
                    pass

    def abort_client_uploads(self, owner_id: str) -> None:
        """Close handles for a disconnected client; preserve resumable .part files for resume, delete non-resumable ones."""
        if not owner_id:
            return
        to_abort = [(tid, up.resumable) for tid, up in self._uploads.items() if up.owner_id == owner_id]
        for tid, is_resumable in to_abort:
            self.abort_upload(tid, keep_part=is_resumable)

    def cleanup_all(self) -> None:
        for tid, up in list(self._uploads.items()):
            self.abort_upload(tid, keep_part=up.resumable)

    async def stream_download(
        self,
        rel_path: str,
        send_json: Callable[[Dict[str, Any]], Coroutine[Any, Any, None]],
        chunk_size: int = FILE_CHUNK_SIZE,
    ) -> None:
        target = resolve_safe_path(self.root_dir, rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")

        transfer_id = uuid.uuid4().hex
        total_size = target.stat().st_size
        hasher = hashlib.sha256()

        await send_json(
            {
                "type": "file_download_start",
                "transfer_id": transfer_id,
                "filename": target.name,
                "size": total_size,
            }
        )

        sent = 0
        seq = 0
        loop = asyncio.get_running_loop()
        with open(target, "rb") as f:
            while True:
                chunk = await loop.run_in_executor(None, f.read, chunk_size)
                if not chunk:
                    break
                hasher.update(chunk)
                sent += len(chunk)
                await send_json(
                    {
                        "type": "file_download_chunk",
                        "transfer_id": transfer_id,
                        "seq": seq,
                        "data": base64.b64encode(chunk).decode("ascii"),
                        "sent": sent,
                        "total": total_size,
                    }
                )
                seq += 1
                await asyncio.sleep(0.002)

        await send_json(
            {
                "type": "file_download_end",
                "transfer_id": transfer_id,
                "filename": target.name,
                "size": sent,
                "sha256": hasher.hexdigest(),
            }
        )
