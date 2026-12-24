"""Sandboxed directory browser, CRUD operations, and chunked bidirectional file transfer manager."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict

from protocol import FILE_CHUNK_SIZE, MAX_UPLOAD_BYTES, resolve_safe_path


@dataclass
class ActiveUpload:
    transfer_id: str
    owner_id: str
    target_path: Path
    temp_path: Path
    expected_size: int
    received_bytes: int
    hasher: Any
    file_obj: Any


class FileTransferManager:
    """Handles directory listing, mkdir/rename/delete, chunked upload, and chunked download within a root folder."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._uploads: Dict[str, ActiveUpload] = {}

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

    def start_upload(
        self,
        dir_rel_path: str,
        filename: str,
        expected_size: int,
        owner_id: str = "",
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
        temp_path = target_path.with_name(f".{target_path.name}.{transfer_id[:8]}.part")
        fobj = open(temp_path, "wb")

        self._uploads[transfer_id] = ActiveUpload(
            transfer_id=transfer_id,
            owner_id=owner_id,
            target_path=target_path,
            temp_path=temp_path,
            expected_size=expected_size,
            received_bytes=0,
            hasher=hashlib.sha256(),
            file_obj=fobj,
        )
        return {
            "type": "file_upload_ready",
            "transfer_id": transfer_id,
            "chunk_size": FILE_CHUNK_SIZE,
        }

    def write_upload_chunk(self, transfer_id: str, data_b64: str) -> Dict[str, Any]:
        up = self._uploads.get(transfer_id)
        if up is None:
            raise KeyError("Unknown upload transfer_id")
        raw = base64.b64decode(data_b64)
        if up.received_bytes + len(raw) > MAX_UPLOAD_BYTES:
            self.abort_upload(transfer_id)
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

    def abort_upload(self, transfer_id: str) -> None:
        up = self._uploads.pop(transfer_id, None)
        if up is not None:
            try:
                up.file_obj.close()
            except Exception:
                pass
            try:
                if up.temp_path.exists():
                    up.temp_path.unlink()
            except OSError:
                pass

    def abort_client_uploads(self, owner_id: str) -> None:
        """Abort and remove temporary files for all incomplete uploads owned by a client."""
        if not owner_id:
            return
        to_abort = [tid for tid, up in self._uploads.items() if up.owner_id == owner_id]
        for tid in to_abort:
            self.abort_upload(tid)

    def cleanup_all(self) -> None:
        for tid in list(self._uploads.keys()):
            self.abort_upload(tid)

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
