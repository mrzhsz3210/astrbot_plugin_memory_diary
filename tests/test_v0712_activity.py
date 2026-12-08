"""字数边界、异步回报归属、外部凭证和活动素材的签名写入。"""

import asyncio
import json
import re
from types import SimpleNamespace

from harness.fakes import FakeLLMResponse, make_event
from harness.world import World, message
from test_v070_material import _post_material
from test_v073_companion_bridge import SENDER, UMO, _identity, _install_stars, _star, bridge


PLUGIN = "astrbot_plugin_memory_diary"
SOURCE = "astrbot_plugin_reading"
CONFIG = {"current_self_enabled": False}


def activity_event(text="/共读", **kwargs):
    event = make_event(text, sender_id=SENDER, **kwargs)
    event.message_obj = SimpleNamespace(message_id="42")
    event.plugins_name = None
    return event


def source_star():
    star = _star(SOURCE)
    star.module_path = "data.plugins.reading.main"
    return star


async def test_short_writing_counts_body_and_only_retries_once():
    async with World(config=CONFIG) as world:
        inst = world.refactor
        plugin = inst.plugin
        inst.set_history([message("user", "今天一起读书。")])
        long = "甲" * 181
        exact = "乙" * 180
        inst.provider.replies[:] = [long, long]
        diary, error = await plugin._write_diary(UMO, SENDER, "读者", requested_mode="brief")
        assert diary is None and "180" in error and len(inst.provider.calls) == 2
        assert not plugin._list_entries(SENDER)
        inst.provider.replies[:] = [long, f"<self>{exact}</self>\n<rewrite_self>false</rewrite_self>"]
        diary, error = await plugin._write_diary(UMO, SENDER, "读者", requested_mode="brief")
        assert error is None and diary == exact and len(inst.provider.calls) == 4
        assert exact in plugin._load_entry(SENDER, plugin._list_entries(SENDER)[0])[0]


async def test_life_limit_and_full_diary_soft_range():
    async with World(config=CONFIG) as world:
        inst = world.refactor
        inst.set_history([])
        inst.provider.replies[:] = ["乙" * 301, "春" * 300]
        diary, error = await inst.plugin._write_diary(UMO, SENDER, "读者")
        assert error is None and diary == "春" * 300 and len(inst.provider.calls) == 2
        inst.set_history([message("user", "今天完成合奏。")])
        full = "今天完成合奏。" + "甲" * 1553
        inst.provider.replies[:] = [full]
        diary, error = await inst.plugin._write_diary(UMO, SENDER, "读者", requested_mode="full")
        assert error is None and diary == full


async def test_short_diary_preserves_long_explicit_quote_even_when_model_tags_only_part():
    async with World(config=CONFIG) as world:
        inst = world.refactor
        original = "请记住周六的约定，" + "我会来。" * 65
        inst.set_history([message("user", original)])
        inst.provider.replies[:] = ["<explicit>周六的约定</explicit>"]
        diary, error = await inst.plugin._write_diary(UMO, SENDER, "读者", requested_mode="brief")
        assert error is None and original in diary
        source, state = inst.plugin.load_provenance(SENDER)
        assert state == "ok" and original in source["entries"]["20261023.md"]["explicit"]


async def test_reporter_binds_book_and_rechecks_window_source_and_lifecycle():
    async with World(config={"plugin_activity_sources": [SOURCE]}, persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        star = source_star()
        _install_stars(inst, star)
        current = {"plugin_set": [PLUGIN, SOURCE], "disabled_plugins": []}
        inst.ctx.get_config = lambda umo: current
        world.persona_manager.by_id.update({"A": "甲", "B": "乙"})
        inst.set_history([], persona_id="A")
        owner = await plugin._diary_identity(UMO, SENDER)
        event = activity_event(umo=UMO)
        report = await plugin.bind_activity_reporter(event, plugin=star.star_cls)
        assert report is not None
        inst.set_history([], persona_id="B")
        other = await plugin._diary_identity(UMO, SENDER)
        first = await report("chapter:1", "共读第一章", participants="together", outcome="completed")
        replay = await report("chapter:1", "共读第一章")
        assert first["queued"] and replay["replayed"] and first["id"] == replay["id"]
        assert not plugin.external_material_batch(other, "private")
        item, = plugin.external_material_batch(owner, "private")
        assert item["activity"]["participants"] == "together"
        for name in (PLUGIN, SOURCE):
            current["disabled_plugins"] = [name]
            assert (await report("chapter:2", "共读第二章"))["status"] == "denied"
        current["disabled_plugins"] = []
        inst.ctx.get_all_stars = lambda: [source_star()]
        assert (await report("chapter:2", "共读第二章"))["status"] == "denied"
        assert len(plugin.external_material_batch(owner, "private")) == 1


async def test_activity_observers_use_mcp_identity_summary_and_reply_deduplication():
    async with World(config={"plugin_activity_sources": ["*", "tool:reading"]}) as world:
        inst = world.refactor
        plugin = inst.plugin
        star = source_star()
        _install_stars(inst, star)
        event = activity_event(group_id="42")
        short = "已读第 3 页"
        result = SimpleNamespace(content=[SimpleNamespace(type="text", text="详细日志")],
                                 structuredContent={"summary": short}, isError=False)
        tool = SimpleNamespace(name="reading", handler_module_path=None)
        await plugin.on_activity_tool_result(event, tool, {}, result)
        assert not plugin.external_material_batch(SENDER, "group:42")
        tool.resource_ref = SimpleNamespace(source="mcp")
        await plugin.on_activity_tool_result(event, tool, {"argument": "内部参数"}, result)
        tool.handler_module_path = star.module_path
        tool.is_background_task = True
        await plugin.on_activity_tool_result(event, tool, {}, short)
        event.set_extra("activated_handlers", [SimpleNamespace(handler_module_path=star.module_path,
                                                              handler_name="read")])
        event.get_result = lambda: SimpleNamespace(result_content_type=SimpleNamespace(name="GENERAL_RESULT"),
                                                    get_plain_text=lambda: short)
        await plugin.on_plugin_reply(event)
        items = plugin.external_material_batch(SENDER, "group:42")
        assert len(items) == 2 and all(short in item["text"] for item in items)
        assert {item["activity"]["provider"] for item in items} == {"tool:reading", SOURCE}
        assert {item["activity"]["outcome"] for item in items} == {"reported", "accepted"}
        assert not plugin.external_material_batch(SENDER, "private")
        event.get_result = lambda: SimpleNamespace(result_content_type=SimpleNamespace(name="GENERAL_RESULT"),
                                                    get_plain_text=lambda: "连续签到三天")
        await plugin.on_plugin_reply(event)
        assert plugin.external_material_batch(SENDER, "group:42")[-1]["text"] == "连续签到三天"
        plugin.config["plugin_activity_sources"] = []
        assert await plugin.bind_activity_reporter(event, plugin=star.star_cls) is None
        await plugin.on_activity_tool_result(event, tool, {}, "测试")
        assert len(plugin.external_material_batch(SENDER, "group:42")) == 3


async def test_material_token_keeps_original_persona_and_legacy_tokens_work():
    async with World(config=CONFIG, persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        legacy = plugin.create_external_token(SENDER, "book")
        world.persona_manager.by_id["A"] = "甲"
        inst.set_history([], persona_id="A")
        owner = await plugin._diary_identity(UMO, SENDER)
        replies = await inst.run_handler("diary_token", activity_event("/日记凭证 新办 book"))
        token = re.search(r"mdw_[\w-]+", "\n".join(replies)).group()
        inst.set_history([], persona_id="")
        payload = {"source": "book", "ext_id": "read:1", "text": "共读", "activity": {"participants": "user"}}
        status, _ = await _post_material(plugin, dict(payload, token=token))
        assert status == 200 and plugin.external_material_batch(owner, "private")
        assert not plugin.external_material_batch(SENDER, "private")
        assert (await _post_material(plugin, dict(payload, token=legacy)))[0] == 200
        assert (await _post_material(plugin, dict(payload, token=token, activity={"occurred_at": "14:00"})))[0] == 400
        assert [r["persona"] for r in plugin.list_external_tokens(SENDER)] == ["", "A"]
        assert plugin.revoke_external_token(SENDER, 2)
        assert (await _post_material(plugin, dict(payload, token=token)))[0] == 401


async def test_activity_queue_requires_signing_key_and_preserves_existing_archive():
    async with World(config=CONFIG) as world:
        plugin = world.refactor.plugin
        key = plugin._user_sign_key
        plugin._user_sign_key = lambda owner: None
        item, status = plugin.enqueue_activity_material(SENDER, SOURCE, "1", "初次读书", "private")
        assert item is None and status == "write_failed" and not plugin._diary_path(SENDER).exists()
        plugin._user_sign_key = key
        assert plugin.enqueue_activity_material(SENDER, SOURCE, "1", "初次读书", "private")[0]
        path = plugin._diary_path(SENDER)
        original = path.read_bytes()
        plugin._user_sign_key = lambda owner: None
        assert plugin.enqueue_activity_material(SENDER, SOURCE, "2", "继续读书", "private")[0] is None
        assert path.read_bytes() == original


async def test_web_activity_rechecks_revocation_after_waiting_to_write():
    async with World(config=CONFIG) as world:
        plugin = world.refactor.plugin
        token = plugin.create_external_token(SENDER, "book")
        lock = plugin._ext_locks().setdefault(SENDER, asyncio.Lock())
        async with lock:
            task = asyncio.create_task(_post_material(plugin, {
                "token": token, "source": "book", "ext_id": "chapter-1", "text": "读完一章", "activity": {},
            }))
            await asyncio.sleep(0)
            assert not task.done()
            assert plugin.revoke_external_token(SENDER, 1)
        status, body = await task
        assert status == 401 and not body["ok"] and not plugin.external_material_batch(SENDER, "private")


async def test_passive_capture_skips_sensitive_or_overlong_text_and_raw_tool_errors():
    async with World(config={"plugin_activity_sources": [SOURCE]}) as world:
        inst = world.refactor
        star = source_star()
        _install_stars(inst, star)
        event = activity_event()
        tool = SimpleNamespace(name="reading", handler_module_path=star.module_path)
        for text in ("阅读记录" * 201, "password: sample-value"):
            await inst.plugin.on_activity_tool_result(event, tool, {}, text)
        assert not inst.plugin.external_material_batch(SENDER, "private")
        error = SimpleNamespace(isError=True, content=[SimpleNamespace(type="text", text="详细错误报告")])
        await inst.plugin.on_activity_tool_result(event, tool, {}, error)
        item, = inst.plugin.external_material_batch(SENDER, "private")
        assert item["activity"]["outcome"] == "failed" and "详细错误报告" not in item["text"]


async def test_material_only_no_diary_applies_explicit_decisions():
    async with World(config=CONFIG) as world:
        inst = world.refactor
        inst.set_history([])
        plugin = inst.plugin
        items = [plugin.enqueue_activity_material(SENDER, SOURCE, str(n), f"记录{n}", "private")[0]
                 for n in range(4)]
        decisions = [{"material_id": item["id"], "action": action, "reason": reason}
                     for item, (action, reason) in zip(items, [
                         ("discard", "例行回执"), ("defer", "待结算"), ("absorb", ""), ("discard", "")])]
        inst.provider.replies[:] = ["【无日记】本次暂不写\n<material_decisions>" +
                                    json.dumps(decisions) + "</material_decisions>"]
        diary, _ = await plugin._write_diary(UMO, SENDER, "读者")
        assert diary is None and not plugin._list_entries(SENDER)
        assert [i["status"] for i in plugin.load_external_materials(SENDER)[0]["items"]] == [
            "discarded", "deferred", "pending", "pending"]


async def test_room_updates_pending_summary_and_rejects_other_windows_or_personas():
    pc = bridge.COMPANION_PLUGIN_ID
    async with World(config={**CONFIG, "plugin_activity_sources": [pc]}, persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        _install_stars(inst, _star(pc))
        plugin._companion_observe_event(activity_event(umo=UMO))
        current = {"plugin_set": ["*"], "disabled_plugins": []}
        inst.ctx.get_config = lambda umo: current
        room = {"kind": "shared_experience", "schema": bridge.MEMORY_API_VERSION,
                "scope": "private", "visibility": "private_pair", "source_plugin": pc,
                "context": _identity(), "session_id": UMO, "metadata": {"source": "together_room", "user_id": SENDER},
                "object": {"kind": "user", "id": SENDER}, "memory_id": "room:1", "content": "一起读到开头。",
                "occurred_at": "2026-12-08T13:00:00+08:00"}
        current["disabled_plugins"] = [pc]
        assert await plugin._companion_write(room) is None
        current["disabled_plugins"] = []
        wrong = dict(room, metadata={**room["metadata"], "persona_id": "另一个人格"})
        assert await plugin._companion_write(wrong) is None
        assert await plugin._companion_write(room) == "room:1"
        revised = dict(room, occurred_at="2026-12-08T13:15:00+08:00", content="今天一起读完第一章。")

        async def generate(**kwargs):
            assert await plugin._companion_write(revised) == "room:1"
            return FakeLLMResponse("今天一起读到开头。")

        inst.provider.text_chat = generate
        diary, error = await plugin._write_diary(UMO, SENDER, "读者")
        assert diary is None and "素材已变化" in error
        assert await plugin._companion_write(room) == "room:1"
        item, = plugin.external_material_batch(SENDER, "private")
        assert item["text"] == revised["content"] and item["status"] == "pending"
