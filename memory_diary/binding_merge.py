"""Opt-in, copy-only import from a linked endpoint's former book.

The shared book is the only live file replaced. Originals and a byte-verified
pre-merge snapshot are retained. No import authorization checks are bypassed.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

from .binding import BindingError, _code, _digest
from .log import logger


def _snapshot(core, owner):
    path = core._diary_path(owner)
    if not path.exists():
        if any(p.exists() for p in core._legacy_diary_paths(owner)):
            raise BindingError("发现旧格式日记，请先回原入口完成升级和验签。")
        return {}, None
    fingerprint = hashlib.sha256(path.read_bytes()).digest()
    with core._diary_zip(path) as archive:
        core._check_zip_limits(archive, "待合并日记")
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise BindingError("日记包里有重复条目，已停止合并。")
        if any(core._LEGACY_DAY_RE.fullmatch(n) or core._V3_ENTRY_RE.fullmatch(n) for n in names):
            raise BindingError("发现旧格式日记，请先回原入口完成升级和验签。")
        data = {n: archive.read(n) for n in names}
    if core._snapshot_signature_error(owner, data):
        raise BindingError("日记或附件验签失败，未合并。请管理员检查原件。")
    return data, fingerprint


def _combine(core, target, old, live, days):
    out = dict(live)
    out.setdefault(core.README_ZIP_ENTRY, core._readme_text(target, "").encode("utf-8"))
    for name, payload in old.items():
        if core.ENTRY_NAME_RE.fullmatch(name) and core._entry_day(name) in days:
            out[name] = payload
            out[core._sig_entry(name)] = core._entry_sig(target, name, payload.decode()).encode()
        elif core.IMAGE_NAME_RE.fullmatch(name) and Path(name).name[:8] in days:
            if name in live and live[name] != payload:
                raise BindingError("两本日记有重名但内容不同的插图，未合并。")
            out[name] = payload
            out[core._image_sig_entry(name)] = core._image_sig(target, name, payload).encode()
    if core.ANNOTATIONS_ENTRY in old:
        additions = [item for item in json.loads(old[core.ANNOTATIONS_ENTRY])["annotations"]
                     if Path(item["entry"]).name[:8] in days]
        if additions:
            before = json.loads(live.get(core.ANNOTATIONS_ENTRY, b'{"annotations":[]}'))["annotations"]
            if (not core._merge_annotations_slice(target, out, additions)
                    or len(json.loads(out[core.ANNOTATIONS_ENTRY])["annotations"]) != len(before) + len(additions)):
                raise BindingError("批注编号冲突或超出上限，未合并。")
    if core.PROVENANCE_ENTRY in old:
        additions = {k: v for k, v in json.loads(old[core.PROVENANCE_ENTRY])["entries"].items()
                     if k[:8] in days}
        if additions:
            before = json.loads(live.get(core.PROVENANCE_ENTRY, b'{"entries":{}}'))["entries"]
            expected = dict(before)
            expected.update(additions)
            if (set(before) & set(additions) or not core._merge_provenance_slice(target, out, additions)
                    or json.loads(out[core.PROVENANCE_ENTRY])["entries"] != expected):
                raise BindingError("来源记录冲突或超出上限，未合并。")
    if core._snapshot_signature_error(target, out):
        raise BindingError("合并结果未通过验签，原件未变。")
    return out


def _save_backup(core, path, fingerprint):
    if fingerprint is None:
        return
    folder = core.data_dir / "link_backups" / secrets.token_hex(12)
    folder.mkdir(mode=0o700, parents=True)
    # Keep the exact filename so encrypted snapshots retain the original AAD.
    dest = folder / path.name
    payload = path.read_bytes()
    if hashlib.sha256(payload).digest() != fingerprint:
        raise BindingError("日记已更新，请重新预览。")
    with dest.open("xb") as file:
        file.write(payload)
        file.flush()
        os.fsync(file.fileno())
    if dest.read_bytes() != payload:
        raise BindingError("合并前备份未通过校验，未写入。")


def merge_linked_book(core, link, source, target, receipt=None):
    """Caller must authorize both identities using the current peer event."""
    if core._binding_busy(link.primary.user, link.peer.user):
        raise BindingError("日记正在写入，请稍后重试。")
    if not core._secret_key():
        raise BindingError("本机密钥不可用，无法合并。")
    expected = None
    if receipt is not None:
        expected = core._links.previews.pop(link.peer, None)
        if (not expected or expected[0] <= time.monotonic() or expected[1] != _digest(receipt)
                or expected[2:5] != (link.number, source, target)):
            raise BindingError("确认码失效或人格已变更，请先发 /绑定日记 合并 重新预览。")
    old, old_hash = _snapshot(core, source)
    live, live_hash = _snapshot(core, target)
    if expected and expected[5:] != (old_hash, live_hash):
        raise BindingError("预览后日记有变化，请重新预览。")
    before = {core._entry_day(n) for n in old if core.ENTRY_NAME_RE.fullmatch(n)}
    existing = {core._entry_day(n) for n in live if core.ENTRY_NAME_RE.fullmatch(n)}
    days = before - existing
    skipped = sorted(before & existing)
    conflict = ""
    if skipped:
        conflict = f"共享本已有 {len(skipped)} 天同日日记，保留两边原文并跳过（{'、'.join(skipped[:4])}等）。"
    if not days:
        return "📖 当前人格没有可补入的日期。" + conflict
    if receipt is None:
        code = _code()
        core._links.previews[link.peer] = (
            time.monotonic() + 300, _digest(code), link.number, source, target, old_hash, live_hash,
        )
        return (f"📖 将从此入口绑定前的旧本向共享本补入当前人格的 {len(days)} 天日记、相关插图、批注和来源信息。"
                + conflict + "\n保留旧本。不会并入交接信、待处理素材、备忘、密码或设置。"
                "复制的内容对原入口和其他已绑定入口可见，解绑后仍留在共享本。\n"
                f"同意请在本私聊 5 分钟内发送\n/绑定日记 确认合并 {code}")
    out = _combine(core, target, old, live, days)
    path = core._diary_path(target)
    _save_backup(core, path, live_hash)
    if live_hash is None and path.exists():
        raise BindingError("共享本已更新，请重新预览。")
    core._write_zip_atomic(path, out)
    core._invalidate_search_index(target)
    try:
        core._registry_mark(target)
    except Exception:
        logger.warning("[memory_diary] 日记已合并，登记册更新失败")
    return f"📖 已补入 {len(days)} 天日记，绑定前的旧本保留。" + conflict
