"""从当前 AstrBot 窗口接收插件活动。所有入口共用原有签名素材队列。"""

from __future__ import annotations

import hashlib
import json
import re

from ..memory_diary.constants import PLUGIN_NAME


_REPORTERS = "memory_diary.activity_reporters.v1"
_TOOL_ECHOES = "memory_diary.activity_tool_echoes.v1"
_SECRET = re.compile(
    r"mdw_[A-Za-z0-9_-]+|\b(?:Bearer|Basic)\s+[A-Za-z0-9+/_.=-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,})|"
    r"(?:password|secret|token|api[_ -]?key|密码|密钥|凭证)[\"']?\s*[:=：]\s*\S+",
    re.IGNORECASE,
)


def _enabled_in_window(name, allowed):
    return allowed is None or "*" in allowed or name in allowed


def _tool_text(result):
    if isinstance(result, str):
        return result
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and isinstance(structured.get("summary"), str):
        return structured["summary"]
    chunks = []
    size = 0
    for part in getattr(result, "content", ()) or ():
        if getattr(part, "type", None) == "text" and isinstance(getattr(part, "text", None), str):
            size += len(part.text) + bool(chunks)
            if size > 800:
                return ""
            chunks.append(part.text)
    return "\n".join(chunks)


class PluginActivityMixin:
    def _activity_sources(self):
        names = self.config.get("plugin_activity_sources", [])
        if self._terminated or not isinstance(names, (list, tuple)):
            return set()
        return {name.strip() for name in names if isinstance(name, str) and name.strip()}

    def _activity_stars(self):
        getter = getattr(self.context, "get_all_stars", None)
        return (getter() or ()) if callable(getter) else ()

    def _activity_window_allows(self, umo, source):
        """延迟回报按原窗口重新检查来源和日记插件。旧宿主沿用绑定时的事件检查。"""
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return True
        try:
            config = getter(umo)
            allowed = config.get("plugin_set", ["*"])
            disabled = config.get("disabled_plugins", [])
            return all(_enabled_in_window(name, allowed) and name not in disabled
                       for name in (PLUGIN_NAME, source))
        except Exception:
            return False

    def _activity_owner_for_module(self, module):
        if not isinstance(module, str) or not module:
            return None
        owners = []
        for star in self._activity_stars():
            entry = getattr(star, "module_path", None) or ""
            if entry == module:
                return star
            # 有些工具注册的是插件包内的子模块。按完整包段匹配，避免同名前缀误认。
            if entry.endswith(".main") and module.startswith(entry.removesuffix("main")):
                owners.append(star)
        return owners[0] if len(owners) == 1 else None

    def _permitted_activity_star(self, star, sources, allowed):
        if (star is None or not getattr(star, "activated", False)
                or getattr(star, "reserved", False)):
            return None
        name = getattr(star, "name", None)
        if not name or name == PLUGIN_NAME or not _enabled_in_window(name, allowed):
            return None
        if "*" in sources or name in sources:
            return name
        return None

    async def _activity_target(self, event):
        allowed = getattr(event, "plugins_name", None)
        sender = str(event.get_sender_id() or "")
        base, scene = self._event_address(event)
        scope = str(scene)
        umo = str(event.unified_msg_origin or "")
        if (not _enabled_in_window(PLUGIN_NAME, allowed) or not sender
                or sender == str(event.get_self_id()) or not base
                or self._is_binding_command(self._strip_invisible(event.message_str or ""))
                or not umo or scope in ("group:unknown", "group:legacy-unknown")):
            return None
        parts = umo.split(":", 2)
        expected = "FriendMessage" if scope == "private" else "GroupMessage"
        if len(parts) != 3 or not parts[0] or parts[1] != expected or not parts[2]:
            return None
        owner, _ = await self._diary_identity_info(
            umo, base, strict=getattr(self.context, "persona_manager", None) is not None,
        )
        return (owner, scope) if owner else None

    async def _queue_plugin_activity(self, target, source, event_id, summary, *, permitted=None, **details):
        owner, scope = target
        if not isinstance(summary, str):
            return None, "invalid_activity"
        if len(summary) > self.EXTERNAL_NOTE_MAX_BYTES:
            return None, "too_large"
        async with self._ext_locks().setdefault(owner, self._new_ext_lock()):
            if self._terminated or not self._is_allowed(owner) or (permitted and not permitted()):
                return None, "denied"
            return self.enqueue_activity_material(
                owner, source, event_id, self._break_separator_lines(summary), scope, **details,
            )

    async def bind_activity_reporter(self, event, *, plugin):
        """在真实用户事件上绑定上报方法，可在该活动结束后调用。没有授权时返回 None。"""
        sources = self._activity_sources()
        if not sources or plugin is None:
            return None
        star = next((s for s in self._activity_stars() if getattr(s, "star_cls", None) is plugin), None)
        allowed = getattr(event, "plugins_name", None)
        source = self._permitted_activity_star(star, sources, allowed)
        if not source:
            return None
        still_authorized = self._binding_guard(event)
        target = await self._activity_target(event)
        if target is None:
            return None
        # 此来源接管本次活动的描述，工具回显和普通回复不再重复进队。
        reporters = event.get_extra(_REPORTERS) or ()
        event.set_extra(_REPORTERS, {*reporters, source})
        umo = str(event.unified_msg_origin)

        def permitted():
            return (still_authorized() and getattr(star, "star_cls", None) is plugin
                    and any(s is star for s in self._activity_stars())
                    and self._permitted_activity_star(star, self._activity_sources(), allowed) == source
                    and self._activity_window_allows(umo, source))

        async def report(event_id, summary, *, participants="unknown", outcome="reported", occurred_at=None):
            item, status = await self._queue_plugin_activity(
                target, source, event_id, summary, permitted=permitted,
                participants=participants, outcome=outcome, occurred_at=occurred_at,
            )
            return self.material_receipt(item, status)

        return report

    async def _observe_activity(self, event, source, text, kind, outcome="reported", tool_name=""):
        if not text or source in (event.get_extra(_REPORTERS) or ()):
            return
        text = text.strip()
        # 超长工具转储/凭证不进日记；主动提交入口可提供带事实边界的短摘要。
        if not text or len(text) > 800 or _SECRET.search(text):
            return
        msg_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        if msg_id in (None, ""):
            return
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        echo = (source, fingerprint)
        echoes = event.get_extra(_TOOL_ECHOES) or set()
        if kind == "reply":
            if echo in echoes or (source == "astrbot_reply" and any(digest == fingerprint for _, digest in echoes)):
                return
        still_authorized = self._binding_guard(event)
        target = await self._activity_target(event)
        if target is None:
            return
        key = json.dumps([event.unified_msg_origin, str(msg_id), tool_name, outcome, text], ensure_ascii=False)
        event_id = hashlib.sha256(key.encode()).hexdigest()
        summary = f"工具 {tool_name} 返回：{text}" if tool_name else text
        item, _ = await self._queue_plugin_activity(
            target, source, event_id, summary, kind=kind, outcome=outcome, permitted=still_authorized
        )
        if tool_name and item is not None:
            event.set_extra(_TOOL_ECHOES, {*echoes, echo})

    async def _handle_plugin_reply(self, event):
        sources = self._activity_sources()
        if not sources:
            return
        result = event.get_result()
        if getattr(getattr(result, "result_content_type", None), "name", None) != "GENERAL_RESULT":
            return
        # AstrBot 提供本轮匹配的 handlers，未必只有一个。不可将多来源回复归给某一个插件。
        modules = set()
        for handler in event.get_extra("activated_handlers") or ():
            module = handler.handler_module_path
            if module == type(self).__module__:
                if handler.handler_name != "on_any_message":
                    return
                continue
            # 内置消息归档与群聊模型触发器不产生普通回复。唤醒检查已剥除前缀，
            # 空唤醒监听器只在没有用户正文时回复。保留其它内置命令作为归属冲突。
            if module == "astrbot.builtin_stars.astrbot.main" and (
                handler.handler_name in {"persist_group_message", "on_message"}
                or (handler.handler_name == "handle_empty_mention" and (event.message_str or "").strip())
            ):
                continue
            modules.add(module)
        if not modules or self._is_op_command(event.message_str or ""):
            return
        allowed = getattr(event, "plugins_name", None)
        candidates = {self._permitted_activity_star(self._activity_owner_for_module(m), sources, allowed)
                      for m in modules}
        if None in candidates:
            return
        if len(candidates) == 1:
            source = candidates.pop()
        elif "*" in sources and not event.get_extra(_REPORTERS):
            source = "astrbot_reply"
        else:
            return
        await self._observe_activity(event, source, result.get_plain_text(), "reply")

    async def _handle_activity_tool_result(self, event, tool, tool_result):
        sources = self._activity_sources()
        name = getattr(tool, "name", "")
        if not sources or not name or tool_result is None:
            return
        module = getattr(tool, "handler_module_path", None)
        if module:
            star = self._activity_owner_for_module(module)
            source = self._permitted_activity_star(star, sources, getattr(event, "plugins_name", None))
        else:
            # 无所属插件的宿主内置工具也没有 module。只接受宿主标明来源的 MCP 工具。
            ref = getattr(tool, "resource_ref", None)
            is_mcp = (getattr(ref, "source", None) == "mcp" if ref is not None
                      else bool(getattr(tool, "mcp_server_name", "")))
            source = f"tool:{name}" if is_mcp and f"tool:{name}" in sources else None
        if not source or name == "memory_diary_search":
            return
        if getattr(tool_result, "isError", False):
            await self._observe_activity(event, source, "执行失败", "tool", "failed", name)
            return
        outcome = "accepted" if getattr(tool, "is_background_task", False) else "reported"
        await self._observe_activity(event, source, _tool_text(tool_result), "tool", outcome, name)
