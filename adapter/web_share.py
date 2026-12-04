# -*- coding: utf-8 -*-
"""Save the browser's finished share PDF on a local Dashboard host."""
import asyncio
import base64
import binascii
import os
import re
from datetime import date
from itertools import count
from pathlib import Path

from .compat import _web_error, _web_json, _web_request


class WebShareApiMixin:
    _SHARE_PDF_MAX_BYTES = 16 * 1024 * 1024

    async def web_share_capabilities(self):
        return _web_json({
            "local_save": self._web_is_local_panel(),
            "max_pdf_bytes": self._SHARE_PDF_MAX_BYTES,
        }, headers={"Cache-Control": "no-store"})

    def _check_share_source(self, file_key, day, token):
        if not isinstance(file_key, str) or not self._valid_file_key(file_key):
            return _web_error("无效的日记本", status_code=400)
        path = self.data_dir / f"diary_{file_key}.zip"
        if not path.is_file():
            return _web_error("日记本已不存在，请重新打开阅读页", status_code=404)
        # Reading a legacy book already confirmed and cached its owner.
        owner, _ = self._resolve_zip_owner(path, file_key)
        if not owner:
            return _web_error("无法确认日记主人，请重新打开阅读页", status_code=403)
        gate = self._check_web_password(owner, file_key, for_download=True, pw="", tk=token or "")
        if gate is not None:
            return gate
        entry = self._md_entry(day)
        try:
            # Verify the bytes in this exact book, including encrypted archives.
            with self._diary_zip(path) as archive:
                if entry not in archive.namelist():
                    return _web_error("这一天的日记已不存在，请刷新目录", status_code=404)
                content, tampered = self._load_entry(owner, entry, archive=archive)
        except Exception:
            return _web_error("无法校验这一天的日记，请重新打开阅读页", status_code=409)
        if tampered or not content:
            return _web_error("这一天的正文为空或验签失败，未保存 PDF", status_code=409)
        return None

    @staticmethod
    def _save_share_pdf(directory: Path, stem: str, data: bytes) -> Path:
        # Exclusive creation preserves other downloads, even for simultaneous saves.
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        for index in count():
            name = f"{stem}_{index}.pdf" if index else f"{stem}.pdf"
            target = directory / name
            try:
                fd = os.open(target, flags, 0o600)
            except FileExistsError:
                continue
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
            except Exception:
                target.unlink(missing_ok=True)
                raise
            return target

    async def web_share_local(self):
        if not self._web_is_local_panel():
            return _web_error("REMOTE_PANEL：请在当前设备使用浏览器下载", status_code=403)

        # The v4.29.3 upload bridge accepts only one file. apiPost carries both
        # PDF and read token in a single request body, with a bounded base64 size.
        limit = self._SHARE_PDF_MAX_BYTES
        max_encoded = ((limit + 2) // 3) * 4
        length = _web_request.headers.get("content-length", "")
        if length and str(length).isdigit() and int(length) > max_encoded + 4096:
            return _web_error("PDF 太大，请使用浏览器下载", status_code=413)
        payload = await _web_request.json(default={})
        if not isinstance(payload, dict):
            return _web_error("无效的分享请求", status_code=400)
        day = payload.get("day")
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day):
            return _web_error("无效的归档日期", status_code=400)
        try:
            archived = date.fromisoformat(f"{day[:4]}-{day[4:6]}-{day[6:]}")
        except ValueError:
            return _web_error("无效的归档日期", status_code=400)
        error = self._check_share_source(payload.get("file_key"), day, payload.get("tk"))
        if error is not None:
            return error
        encoded = payload.get("pdf")
        if not isinstance(encoded, str) or not encoded:
            return _web_error("没有收到分享 PDF", status_code=400)
        if len(encoded) > max_encoded:
            return _web_error("PDF 太大，请使用浏览器下载", status_code=413)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            return _web_error("PDF 传输不完整，请重新生成", status_code=400)
        if len(data) > limit:
            return _web_error("PDF 太大，请使用浏览器下载", status_code=413)
        # The page writer emits PDF 1.4 and a classic xref. Catch truncated or
        # unrelated payloads without interpreting, executing, or opening files.
        trailer = re.search(rb"startxref\s+([0-9]{1,10})\s+%%EOF\s*\Z", data[-100:])
        if not (data.startswith(b"%PDF-1.4") and trailer
                and data.startswith(b"xref", int(trailer[1]))):
            return _web_error("收到的文件不是完整的分享 PDF，请重新生成", status_code=400)
        try:
            target = await asyncio.to_thread(
                self._save_share_pdf, self._local_download_directory(),
                f"记忆日记-{archived.isoformat()}", data,
            )
        except OSError:
            return _web_error("无法写入本机下载目录，请检查磁盘空间和权限", status_code=500)
        revealed = self._open_file_location(target)
        return _web_json({
            "saved_to": str(target), "filename": target.name, "revealed": revealed,
        }, headers={"Cache-Control": "no-store"})
