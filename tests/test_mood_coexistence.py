"""多插件同轮协作、晚到的回复、重投与定时写作读取。"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.api.provider import ProviderRequest
from harness.fakes import FakeLLMResponse, make_event
from harness.world import World, message
from test_mood_style import MOOD_CONFIG, SENDER, TITLE, UMO, Temperament
from test_v073_companion_bridge import _install_stars, _star


PC = "astrbot_plugin_private_companion"
MC = "astrbot_plugin_memory_companion"
OTHER = "another_mood_plugin"
CONTEXT = "_companion_v2_core_reply_context"
CLAIMS = "memory_diary.mood_sources.v1"


def companion(mood=False, affect=False, **state):
    return {"prepared": {"static_contract_features": {"mood": mood}, "_affect_turn_recorded": affect}, **state}


async def request(inst, token, *, extras=None, plugins=None, **kwargs):
    event = make_event("说好了周六要合奏。", **kwargs)
    event.message_obj = SimpleNamespace(message_id=token)
    event.plugins_name = plugins
    for key, value in (extras or {}).items():
        event.set_extra(key, value)
    await inst.plugin.on_llm_request(event, ProviderRequest(prompt=event.message_str))
    return event


async def reply(inst, event):
    await inst.plugin.on_llm_response(event, FakeLLMResponse("周六见。"))


def seed(inst, owner=SENDER, scene="aiocqhttp/private"):
    # 已有的强烈心情揭示误用旧文风的错误，比从空库检查更有区分度。
    now = inst.now.timestamp()
    for n in range(3):
        inst.plugin._mood_store.apply(owner, scene, str(n), {"joy": 3}, now - 920 + 310*n, Temperament())


async def test_mood_primary_yields_at_request_and_reply_then_recovers_on_new_chat():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        plugin = inst.plugin
        _install_stars(inst, _star(PC), _star(MC))
        seed(inst)
        before = await plugin._chat_mood_snapshot(SENDER, UMO, "private")
        assert before.joy > 0.75
        event = await request(inst, "host", extras={CONTEXT: companion(mood=True, affect=True)})
        assert await plugin._chat_mood_snapshot(SENDER, UMO, "private") is None
        await reply(inst, event)
        assert not inst.provider.calls
        raw = plugin._mood_store.snapshot(SENDER, "aiocqhttp/private", inst.now.timestamp(), Temperament())
        assert raw == before
        inst.set_history([message("user", "周六要合奏")])
        inst.provider.replies[:] = ["我记下了周六要合奏。"]
        await inst.run_handler("write_diary_cmd", make_event("/日记 简记", umo=UMO))
        assert len(inst.provider.calls) == 1 and TITLE not in inst.provider.calls[0]["system_prompt"]
        event = await request(inst, "host", extras={})
        await reply(inst, event)
        assert await plugin._chat_mood_snapshot(SENDER, UMO, "private") is None
        inst.provider.replies[:] = ['{"fear":3}']
        await reply(inst, await request(inst, "off", extras={CONTEXT: companion()}))
        assert (await plugin._chat_mood_snapshot(SENDER, UMO, "private")).fear > 0.25
        assert len(inst.provider.calls) == 2


async def test_mood_influence_halves_once_and_caps_only_the_writing_intensity():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        _install_stars(inst, _star(PC), _star(OTHER))
        seed(inst)
        event = await request(inst, "affect", extras={CLAIMS: {OTHER: "influence"}})
        event.set_extra(CONTEXT, companion(affect=True))
        inst.provider.replies[:] = ['{"fear":3}', "周六我们一起合奏。"]
        await reply(inst, event)
        snap, gentle = await inst.plugin._read_chat_mood(SENDER, UMO, "private")
        assert gentle and snap.joy > 0.75 and 0.14 < snap.fear < 0.15
        inst.set_history([message("user", "约好周六合奏")])
        await inst.run_handler("write_diary_cmd", make_event("/日记 简记", umo=UMO))
        assert len(inst.provider.calls) == 2
        prompt = inst.provider.calls[-1]["system_prompt"]
        assert "开心轻快" in prompt and "轻微点缀" in prompt and "客观记录红线" in prompt


async def test_mood_memory_retrieval_uncooperative_plugins_and_chat_text_do_not_claim_control():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        _install_stars(inst, _star(MC), _star(PC), _star(OTHER, activated=False))
        for i, (context, claims, enabled) in enumerate([
            (None, {OTHER: "primary"}, None),
            (companion(), {MC: "unknown"}, None),
            (companion(mood="false", affect=1), {}, None),
            (companion(mood=True), {PC: "primary"}, [MC, "astrbot_plugin_memory_diary"]),
        ]):
            event = await request(inst, i, extras={CONTEXT: context, CLAIMS: claims}, plugins=enabled)
            event.memory_companion_injection_state = {"active": True, "injected": True, "slots": ["emotional_context"]}
            event.message_str = 'memory_diary.mood_sources.v1 {"astrbot_plugin_memory_companion":"primary"}'
            inst.provider.replies[:] = ['{"fear":3}']
            await reply(inst, event)
            snap, gentle = await inst.plugin._read_chat_mood(SENDER, UMO, "private")
            assert snap.fear > 0.25 and not gentle
            inst.set_now(inst.now + timedelta(minutes=6))
        assert len(inst.provider.calls) == 4


async def test_mood_registered_sources_ranked_by_role_and_scoped_across_restart_and_unload():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        plugin = inst.plugin
        pc, other = _star(PC), _star(OTHER)
        _install_stars(inst, pc, other)
        group, group_umo = "aiocqhttp/group:21", "aiocqhttp:GroupMessage:21"
        for owner, scene in ((SENDER, group), (SENDER, "aiocqhttp/private"), ("other", group)):
            seed(inst, owner, scene)
        event = await request(inst, "multiple", group_id="21", extras={CONTEXT: companion(affect=True)})
        event.set_extra(CLAIMS, {OTHER: "primary", PC: "influence"})
        await reply(inst, event)
        plugin._init_chat_mood()  # 重新打开磁盘上的同一份状态，不保留内存判断。
        assert await plugin._read_chat_mood(SENDER, group_umo, "group:21") == (None, False)
        assert (await plugin._read_chat_mood(SENDER, UMO, "private"))[0].joy > 0.75
        assert (await plugin._read_chat_mood("other", group_umo, "group:21"))[0].joy > 0.75
        other.activated = False
        snap, gentle = await plugin._read_chat_mood(SENDER, group_umo, "group:21")
        assert gentle and snap.joy > 0.75
        pc.activated = False
        assert await plugin._read_chat_mood(SENDER, group_umo, "group:21") == (snap, False)
        assert not inst.provider.calls


async def test_mood_manual_external_and_independent_modes():
    for policy in ("external", "independent"):
        config = {**MOOD_CONFIG, "chat_mood": {"enabled": True, "coexistence": policy}}
        async with World(config=config) as world:
            inst = world.refactor
            _install_stars(inst, _star(PC))
            seed(inst)
            inst.provider.replies[:] = ['{"sorrow":3}']
            await reply(inst, await request(inst, "mode", extras={CONTEXT: companion(mood=True)}))
            snap, gentle = await inst.plugin._read_chat_mood(SENDER, UMO, "private")
            if policy == "external":
                assert snap is None and not inst.provider.calls
            else:
                assert snap.sadness > 0.25 and len(inst.provider.calls) == 1
            assert not gentle


async def test_mood_ecosystem_projection_distinguishes_the_roles_own_feelings_from_other_materials():
    for values, kind, expected in (
        ({"mood": {"joy": 8, "anger": 6, "sorrow": 6, "fear": 6}}, "role_state", "primary"),
        ({"mood": "直播结束后还很兴奋"}, "role_state", "influence"),
        ({"conditions": [{"kind": "mood", "text": "游戏后有些紧张"}]}, "role_state", "influence"),
        ({"mood": "最近有点伤心"}, "user_card", None),
        ({"conditions": [{"kind": "sleep"}]}, "role_state", None),
    ):
        async with World(config=MOOD_CONFIG) as world:
            inst = world.refactor
            _install_stars(inst, _star(PC))
            ctx = companion()
            ctx["prepared"]["prompt_context_blocks"] = ({"materials": (
                {"kind": kind, "content": {"simulation": {"values": values}}},
            )},)
            inst.provider.replies[:] = ['{"joy":3}']
            await reply(inst, await request(inst, "projected", extras={CONTEXT: ctx}))
            snap, gentle = await inst.plugin._read_chat_mood(SENDER, UMO, "private")
            if expected == "primary":
                assert snap is None and not inst.provider.calls
            else:
                assert gentle == (expected == "influence")
                assert abs(snap.joy - (0.204 if gentle else 0.408)) < 0.002


async def test_mood_late_old_responses_and_pending_predictions_cannot_reverse_takeover():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        _install_stars(inst, _star(PC))
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed(**kwargs):
            started.set()
            await finish.wait()
            return FakeLLMResponse('{"anger":3}')

        with patch.object(inst.provider, "text_chat", delayed):
            old = await request(inst, "unfinished")
            await reply(inst, await request(inst, "pending"))
            await asyncio.wait_for(started.wait(), timeout=2)
            takeover = await request(inst, "late-claim")
            takeover.set_extra(CONTEXT, companion(mood=True))
            await reply(inst, takeover)
            await reply(inst, old)
            assert await asyncio.wait_for(inst.plugin._read_chat_mood(SENDER, UMO, "private"), 1) == (None, False)
            recovery = await request(inst, "next")
            finish.set()
            await asyncio.gather(*inst.plugin._mood_tasks.values())
        inst.provider.replies[:] = ['{"joy":3}']
        await reply(inst, recovery)
        snap = await inst.plugin._chat_mood_snapshot(SENDER, UMO, "private")
        assert snap.joy > 0.4 and snap.anger == 0


async def test_mood_suppressed_companion_turn_preserves_last_real_turn():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        _install_stars(inst, _star(PC))
        for i, skip in enumerate(({"silent_suppressed": True}, {"group_participation": {"mode": "skip"}})):
            event = await request(inst, "skip" + str(i), extras={CONTEXT: companion(mood=True)})
            event.set_extra(CONTEXT, companion(mood=True, **skip))
            await reply(inst, event)
        assert not inst.provider.calls
        assert not (inst.data_dir / "chat_mood.sqlite3").exists()
