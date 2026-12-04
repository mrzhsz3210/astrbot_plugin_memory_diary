"""Local share PDF storage uses the already authorized day and final browser bytes."""
import asyncio
import base64
import os
import subprocess
from pathlib import Path
from unittest import mock

from harness import compare
from harness.fakes import FakeWebRequest
from harness.world import World
from test_web import OTHER, SENDER, _call, _seed_diary


def _pdf():
    # Minimal complete PDF with a page tree, page and the classic xref emitted by the view.
    data = b"%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 419.528 595.276] >>",
    ], 1):
        offsets.append(len(data))
        data += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    return (data + b"xref\n0 4\n0000000000 65535 f \n"
            + b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets)
            + f"trailer\n<< /Root 1 0 R /Size 4 >>\nstartxref\n{xref}\n%%EOF\n".encode())


async def test_web_share_local_saves_exact_bytes_and_preserves_collisions():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        _seed_diary(inst)
        key = plugin._diary_file_key(SENDER)
        original_archive = inst.diary_path(SENDER).read_bytes()
        pdf = _pdf()
        payload = {"file_key": key, "day": "20261023", "pdf": base64.b64encode(pdf).decode(),
                   "filename": "../unsafe-name.pdf"}  # ignored
        user_home = inst.data_dir / "fake-home"
        dest = user_home / "Downloads"
        dest.mkdir(parents=True)
        existing = dest / "记忆日记-2026-10-23.pdf"
        existing.write_bytes(b"preexisting download")

        def submit():
            return _call(plugin.web_share_local, FakeWebRequest(method="POST", payload=payload))

        with mock.patch.object(Path, "home", return_value=user_home):
            with mock.patch.object(plugin, "_open_file_location", return_value=True) as reveal:
                results = await asyncio.gather(submit(), submit())
                assert reveal.call_count == 2
            for result in results:
                assert result["status"] == 200
                assert result["body"]["revealed"] is True
                saved = Path(result["body"]["saved_to"])
                assert saved.read_bytes() == pdf
                assert saved.parent == dest and saved.name == result["body"]["filename"]
            names = {r["body"]["filename"] for r in results}
            assert names == {"记忆日记-2026-10-23_1.pdf", "记忆日记-2026-10-23_2.pdf"}
            assert existing.read_bytes() == b"preexisting download"
            with mock.patch.object(subprocess, "Popen", side_effect=OSError("no file manager")):
                result = await submit()
            assert result["body"]["revealed"] is False
            assert Path(result["body"]["saved_to"]).read_bytes() == pdf
        assert original_archive == inst.diary_path(SENDER).read_bytes()


async def test_web_share_local_rechecks_authorization_and_rejects_invalid_files():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        _seed_diary(inst)
        key = plugin._diary_file_key(SENDER)
        plugin._save_pref_data(SENDER, {"view_password": plugin._make_view_password("share-test-pw")})
        token = plugin._web_issue_token(SENDER, key)
        pdf = _pdf()
        payload = {"file_key": key, "day": "20261023", "tk": token, "pdf": base64.b64encode(pdf).decode()}

        async def submit(extra=None, **request):
            return await _call(plugin.web_share_local, FakeWebRequest(method="POST", payload={**payload, **(extra or {})}, **request))

        cap = await _call(plugin.web_share_capabilities, FakeWebRequest())
        assert cap["body"] == {"local_save": True, "max_pdf_bytes": 16 * 1024 * 1024}
        with mock.patch.object(plugin, "_save_share_pdf", side_effect=AssertionError("should not save")):
            for request in ({"client_host": "192.0.2.12"}, {"forwarded_for": "192.0.2.12"}):
                assert (await submit(**request))["status"] == 403
                cap = await _call(plugin.web_share_capabilities, FakeWebRequest(**request))
                assert cap["body"]["local_save"] is False
            for extra, status in [
                ({"file_key": "../invalid"}, 400), ({"file_key": "a" * 16}, 404),
                ({"day": "20260231"}, 400), ({"day": "20260201"}, 404),
                ({"tk": plugin._web_issue_token(OTHER, plugin._diary_file_key(OTHER))}, 403),
                ({"pdf": ""}, 400), ({"pdf": "%%%%%%%%%"}, 400),
                ({"pdf": base64.b64encode(pdf[:-9]).decode()}, 400),
                ({"pdf": base64.b64encode(b"unrelated data").decode()}, 400),
            ]:
                assert (await submit(extra))["status"] == status
            # Neither a legacy URL credential nor a raw password should authorize this POST.
            denied = await submit({"tk": "", "pw": "share-test-pw"}, query={"pw": "share-test-pw", "tk": token})
            assert denied["status"] == 403
            with mock.patch.object(plugin, "_allowed_user_ids", return_value={OTHER}):
                assert (await submit())["status"] == 403
            with mock.patch.object(plugin, "_SHARE_PDF_MAX_BYTES", len(pdf) - 1):
                assert (await submit())["status"] == 413
            entries = compare.zip_entries(inst.diary_path(SENDER))
            entry = plugin._md_entry("20261023")
            entries[entry] += b"\nmodified source\n"
            plugin._write_zip_atomic(inst.diary_path(SENDER), entries)
            assert (await submit())["status"] == 409


async def test_web_share_local_removes_incomplete_writes():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        dest = inst.data_dir / "download-test"
        dest.mkdir()
        raw_fdopen = os.fdopen

        class FailingWriter:
            def __init__(self, fd, mode):
                self.stream = raw_fdopen(fd, mode)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.stream.close()

            def write(self, data):
                self.stream.write(data[:12])
                raise OSError("disk full")

        with mock.patch.object(os, "fdopen", FailingWriter):
            try:
                inst.plugin._save_share_pdf(dest, "记忆日记", _pdf())
            except OSError:
                pass
            else:
                raise AssertionError("expected incomplete write to fail")
        assert not list(dest.iterdir())
