"""Protocol switch tests with real plugin handlers and isolated diary keys."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.api.provider import ProviderRequest

from annotation_testkit import ann_data, make_annotation, seed_diary
from harness.fakes import FakeLLMResponse, make_event
from harness.world import World, message
from image_testkit import png, replace_zip_entry

QQ = "10001"
OPEN = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
OTHER = "B1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
APP = "10203040"
GROUP = "987654"
MEMBER = "MEMBER_openid_12345678"
CLOUD_GROUP = "GROUP_openid_12345678"
CONFIG = {"diary_op_interval": 0, "use_persona": False, "current_self_enabled": False}


def chat(text, *, user=QQ, adapter=None, instance=None, bot=None, group="", admin=False):
    adapter = adapter or ("aiocqhttp" if user.isdecimal() else "qq_official")
    official = adapter.startswith("qq_official")
    instance = instance or ("云端小助手" if official else "aiocqhttp")
    kind = "GroupMessage" if group else "FriendMessage"
    event = make_event(text, sender_id=user, sender_name="同名用户", group_id=group,
                       umo=f"{instance}:{kind}:{group or user}",
                       self_id=("qq_official" if group else "unknown_selfid") if official else (bot or "99999"))
    event.get_platform_name = lambda: adapter
    event.get_platform_id = lambda: instance
    event.role = "admin" if admin else "member"
    if official:
        event.bot = SimpleNamespace(platform=SimpleNamespace(appid=bot or APP))
    return event


async def cmd(i, text, **kwargs):
    name = {"解绑日记": "diary_unbind", "日记群标识": "diary_group_ref"}.get(
        text.split()[0].lstrip("/"), "diary_bind"
    )
    return "\n".join(await i.run_handler(name, chat(text, **kwargs)))


def extract(text, prefix="/绑定日记 "):
    return re.search(r"(?m)^" + re.escape(prefix) + r"([A-Z2-9-]{14})$", text)[1]


async def pair(i, peer=OPEN, **kwargs):
    token = extract(await cmd(i, "/绑定日记"))
    step = await cmd(i, "/绑定日记 " + token, user=peer, **kwargs)
    receipt = extract(step, "/绑定日记 确认 ")
    assert token not in step
    done = await cmd(i, "/绑定日记 确认 " + receipt)
    assert "已绑定" in done, done
    link = i.plugin._links.links[-1]
    assert link.number in done
    assert link.peer.user == peer and link.primary.user == QQ
    return link


async def inject(i, event):
    req = ProviderRequest(prompt="继续", contexts=[{"role": "user", "content": "上下文"}],
                          system_prompt="SYS")
    await i.plugin.on_llm_request(event, req)
    return req.system_prompt + "".join(getattr(item, "text", "") for item in req.extra_user_content_parts)


async def test_binding_two_private_endpoints_ownership_and_restart():
    for adapter in ("qq_official", "qq_official_webhook"):
        async with World(config=CONFIG) as world:
            i = world.refactor
            p = i.plugin
            seed_diary(p, "原本里只有一丛碧绿薄荷")
            before = i.diary_path(QQ).read_bytes()
            event = chat("你好", user=OPEN, adapter=adapter)
            def peer(text):
                return chat(text, user=OPEN, adapter=adapter)
            i.conversation_manager.set(event.unified_msg_origin, history=[message("user", "你好")])
            assert "碧绿薄荷" not in await inject(i, event)
            first = extract(await cmd(i, "/绑定日记"))
            receipt = extract(await cmd(i, "/绑定日记 " + first, user=OPEN, adapter=adapter),
                              "/绑定日记 确认 ")
            assert p._event_owner(event) == OPEN
            assert not p._links.path.exists()
            assert "无效" in await cmd(i, "/绑定日记 " + first, user=OTHER)
            assert "没有可确认" in await cmd(i, "/绑定日记 确认 " + receipt, user=OTHER)
            assert "没有可确认" in await cmd(i, "/绑定日记 确认 " + receipt, bot="11111")
            assert "已绑定" in await cmd(i, "/绑定日记 确认 " + receipt)
            assert "没有可确认" in await cmd(i, "/绑定日记 确认 " + receipt)
            assert first not in p._links.path.read_text("utf-8")
            assert receipt not in p._links.path.read_text("utf-8")
            assert p._event_owner(event) == QQ
            assert p._event_owner(chat("hi")) == QQ
            assert p._event_owner(chat("hi", bot="11111")) == ""
            assert p._event_owner(chat("hi", user=OPEN, adapter=adapter, bot="202020")) == ""
            assert p._event_owner(chat("hi", user=OPEN, adapter=adapter, instance="另一个入口")) == ""
            assert p._event_owner(chat("hi", user=QQ, adapter="webchat")) == ""
            assert p._event_owner(chat("hi", user=OTHER)) == OTHER
            assert not i.diary_path(OPEN).exists()
            assert i.diary_path(QQ).read_bytes() == before
            p._links = type(p._links)(p.data_dir, p._secret_key)
            assert p._event_owner(event) == QQ
            assert "碧绿薄荷" in await inject(i, event)
            assert "碧绿薄荷" in (await i.run_handler("recall", peer("/回忆 碧绿薄荷")))[0]
            assert "碧绿薄荷" in await p.memory_diary_search(event, "碧绿薄荷")
            await i.run_handler("memo_cmd", peer("/记一下 下周去花市"))
            assert "下周去花市" in (await i.run_handler("memo_view", chat("/查看备忘")))[0]
            assert not p._load_memos(OPEN)
            assert "共 1 天" in (await i.run_handler("diary_status", peer("/日记状态")))[0]
            assert "原入口" in (await i.run_handler("diary_token", peer("/日记凭证 新办 test")))[0]
            assert "原入口" in (await i.run_handler("diary_password", peer("/日记密码 设置 8888")))[0]
            await i.run_handler("diary_scope", peer("/日记范围 全部"))
            assert p._load_pref(QQ) == "all"
            assert i.diary_path(QQ).read_bytes() == before


async def test_binding_rejects_unverified_messages_expiry_replays_and_attempt_limit():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        assert "私聊" in await cmd(i, "/绑定日记", group=GROUP)
        assert "私聊" in await cmd(i, "/解绑日记", group=GROUP)
        assert "OneBot" in await cmd(i, "/绑定日记", adapter="webchat")
        ev = chat("/绑定日记", user=OPEN)
        ev.bot = None
        assert "需要能识别" in (await i.run_handler("diary_bind", ev))[0]
        assert not p._links.pending
        token = extract(await cmd(i, "/绑定日记"))
        assert "无效" in await cmd(i, "/绑定日记 " + QQ, user=OPEN)
        assert "已有" in await cmd(i, "/绑定日记 " + token)
        assert "另一个机器人" in await cmd(i, "/绑定日记 " + token, user="20002")
        p._links.pending[0].expires = 0
        assert "无效" in await cmd(i, "/绑定日记 " + token, user=OPEN)
        token = extract(await cmd(i, "/绑定日记"))
        receipt = extract(await cmd(i, "/绑定日记 " + token, user=OPEN), "/绑定日记 确认 ")
        for _ in range(5):
            rejection = await cmd(i, "/绑定日记 确认 bad")
        assert "作废" in rejection
        assert "没有可确认" in await cmd(i, "/绑定日记 确认 " + receipt)
        for _ in range(11):
            reply = await cmd(i, "/绑定日记 invalid", user=OTHER)
        assert "太频繁" in reply
        assert not p._links.path.exists()


async def test_binding_cancellation_whitelist_both_sides_and_durable_unbind():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "原有记忆")
        seed_diary(p, "另一本的记忆", sender=OPEN)
        saved = [i.diary_path(u).read_bytes() for u in (QQ, OPEN)]
        token = extract(await cmd(i, "/绑定日记"))
        await cmd(i, "/绑定日记 " + token, user=OPEN)
        assert "取消" in await cmd(i, "/绑定日记 取消", user=OPEN)
        assert not p._links.pending
        p.config["allowed_users"] = QQ
        assert not await cmd(i, "/绑定日记", user=OPEN)
        p.config["allowed_users"] = f"{QQ},{OPEN}"
        link = await pair(i)
        ev = chat("继续", user=OPEN)
        guard = p._binding_guard(ev)
        assert guard()
        assert "共用" in await cmd(i, "/绑定日记 状态", user=OPEN)
        assert "共用" in await cmd(i, "/绑定日记", user=OPEN)
        for allowed in (QQ, OPEN):
            p.config["allowed_users"] = allowed
            assert not p._event_owner(ev)
            assert await inject(i, ev) == "SYS"
            assert not guard()
        p.config["allowed_users"] = ""
        p._remember_auto_user(ev)
        assert list(p._auto_users) == [QQ]
        rec = p._auto_users[QQ]
        assert rec["umo"] == ev.unified_msg_origin and p._valid_auto_route(QQ, rec)
        assert not p._valid_auto_route(QQ, {"umo":ev.unified_msg_origin})
        p._pending_inject[ev.unified_msg_origin] = "all"
        assert "没有找到" in await cmd(i, "/解绑日记 确认 " + link.number, user=OTHER)
        p._writing.add(QQ)
        assert "正在写入" in await cmd(i, "/解绑日记 确认 " + link.number)
        p._writing.clear()
        assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number, user=OPEN)
        assert not guard() and not p._valid_auto_route(QQ, rec)
        assert not p._auto_users and not p._pending_inject
        p._links = type(p._links)(p.data_dir, p._secret_key)
        assert p._event_owner(ev) == OPEN
        assert [i.diary_path(u).read_bytes() for u in (QQ, OPEN)] == saved
        assert "另一本的记忆" in await inject(i, ev)
        assert "原有记忆" not in await inject(i, ev)


async def test_binding_tampering_and_failed_save_are_closed():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        code = extract(await cmd(i, "/绑定日记"))
        receipt = extract(await cmd(i, "/绑定日记 " + code, user=OPEN), "/绑定日记 确认 ")
        with patch("os.replace", side_effect=OSError("test storage failure")):
            assert "处理未完成" in await cmd(i, "/绑定日记 确认 " + receipt)
        assert not p._links.path.exists() and not p._links.links
        assert "已绑定" in await cmd(i, "/绑定日记 确认 " + receipt)
        path = p._links.path
        saved = path.read_bytes()
        tampered = json.loads(saved)
        tampered["payload"]["links"][0]["peer"]["user"] = OTHER
        path.write_text(json.dumps(tampered), encoding="utf8")
        assert not p._event_owner(chat("hi", user=OTHER))
        assert not p._event_owner(chat("hi", user=OPEN))
        assert not await i.run_handler("memo_cmd", chat("/记一下 错误记录", user=OPEN))
        assert "无法验证" in await cmd(i, "/绑定日记 状态")
        path.write_bytes(saved)
        assert p._event_owner(chat("hi", user=OPEN)) == QQ


async def test_binding_multi_peer_no_chains_and_persona_separation():
    async with World(config=CONFIG, persona_prompt="默认") as world:
        i = world.refactor
        p = i.plugin
        link = await pair(i)
        second = await pair(i, OTHER, instance="第二个机器人", bot="12121")
        assert len(p._links.links) == 2
        ev = chat("/日记状态", user=OPEN)
        i.conversation_manager.set(ev.unified_msg_origin, persona_id="小甲")
        world.persona_manager.by_id["小甲"] = "甲的人格"
        await i.run_handler("memo_cmd", chat("/记一下 属于小甲", user=OPEN))
        assert not p._load_memos(QQ)
        assert p._load_memos(QQ + "::p::小甲")[0]["text"] == "属于小甲"
        assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number)
        assert p._event_owner(ev) == OPEN
        assert p._event_owner(chat("继续", user=OTHER, instance="第二个机器人", bot="12121")) == QQ
        assert p._links.links == (second,)


async def test_binding_qq_groups_require_admin_verified_exact_route_and_hide_private():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        link = await pair(i)
        seed_diary(p, "私聊密文")
        for group, word in [(GROUP, "原群向日葵"), ("11111", "他群紫罗兰")]:
            p._save_diary(QQ, word, origin="group", scope=f"group:{group}", mode="full")
        ev = chat("继续", user=MEMBER, group=CLOUD_GROUP)
        assert p._event_owner(ev) == MEMBER
        assert not p._event_owner(chat("继续", user=OPEN, group=CLOUD_GROUP))
        assert "原群向日葵" not in await inject(i, ev)
        ref_text = await cmd(i, "/日记群标识", user=MEMBER, group=CLOUD_GROUP)
        assert MEMBER not in ref_text and CLOUD_GROUP not in ref_text
        ref = re.search(r"群查询编号 ([0-9a-f]+)", ref_text)[1]
        assert "仅 AstrBot 管理员" in await cmd(i, "/绑定日记 群参数 " + ref)
        params = await cmd(i, "/绑定日记 群参数 " + ref, admin=True)
        assert CLOUD_GROUP in params and MEMBER in params
        assert "无效" in await cmd(i, "/绑定日记 群参数 " + ref, admin=True)
        p.config["qq_linked_groups"] = f"{link.number}/{CLOUD_GROUP}/{MEMBER}={GROUP}"
        assert p._event_owner(ev) == QQ and str(p._event_scope(ev)) == "group:" + GROUP
        assert p._event_owner(chat("hi", user=MEMBER, group="another-group")) != QQ
        assert p._event_owner(chat("hi", user=MEMBER, group=CLOUD_GROUP, bot="wrong-app")) != QQ
        assert p._event_owner(chat("hi", user=OTHER, group=CLOUD_GROUP)) != QQ
        data = await inject(i, ev)
        assert "原群向日葵" in data and "他群紫罗兰" not in data and "私聊密文" not in data
        await i.run_handler("memo_cmd", chat("/记一下 同群活动", user=MEMBER, group=CLOUD_GROUP))
        assert p._load_memos(QQ, scope="group:" + GROUP)[0]["text"] == "同群活动"
        await cmd(i, "/解绑日记 确认 " + link.number)
        assert p._event_owner(ev) == MEMBER


async def test_binding_merge_keeps_conflicts_images_provenance_and_backup():
    for encrypted in (False, True):
        async with World(config=dict(CONFIG, storage_encryption_enabled=encrypted,
                                     storage_encryption_passphrase="test-only-long-phrase")) as world:
            i = world.refactor
            p = i.plugin
            seed_diary(p, "共享本已有当天", day="20261022")
            seed_diary(p, "新入口只保留在原件", sender=OPEN, day="20261022")
            seed_diary(p, "补入日记的内容", sender=OPEN)
            image = p.save_image(OPEN, png(), "20261023", 1, "花")
            p.save_annotations(OPEN, ann_data([make_annotation(anchor="补入日记")]))
            p.record_explicit_provenance(OPEN, "20261023", ["补入日记"])
            original, separate = [i.diary_path(u).read_bytes() for u in (QQ, OPEN)]
            await pair(i)
            assert "新入口" in await cmd(i, "/绑定日记 合并")
            preview = await cmd(i, "/绑定日记 合并", user=OPEN)
            assert "跳过" in preview, preview
            assert i.diary_path(QQ).read_bytes() == original
            code = extract(preview, "/绑定日记 确认合并 ")
            result = await cmd(i, "/绑定日记 确认合并 " + code, user=OPEN)
            assert "已补入 1 天" in result, result
            assert i.diary_path(OPEN).read_bytes() == separate
            backup, = (p.data_dir / "link_backups").glob("*/*.zip")
            assert backup.read_bytes() == original and backup.name == i.diary_path(QQ).name
            assert p.is_diary_encrypted(i.diary_path(QQ).read_bytes()) == encrypted
            body, bad = p._load_entry(QQ, "diaries/20261022.md")
            assert not bad and "共享本已有当天" in body and "原件" not in body
            body, bad = p._load_entry(QQ, "diaries/20261023.md")
            assert not bad and "补入日记的内容" in body
            with p._diary_zip(i.diary_path(QQ)) as z:
                snapshot = {n: z.read(n) for n in z.namelist()}
            assert p._snapshot_signature_error(QQ, snapshot) == ""
            assert snapshot[p._image_entry(image)] == png()
            assert json.loads(snapshot[p.ANNOTATIONS_ENTRY])["annotations"][0]["anchor"] == "补入日记"
            assert "20261023.md" in json.loads(snapshot[p.PROVENANCE_ENTRY])["entries"]
            assert "没有可补入" in await cmd(i, "/绑定日记 合并", user=OPEN)
            assert "失效" in await cmd(i, "/绑定日记 确认合并 " + code, user=OPEN)


async def test_binding_merge_rejects_tamper_and_changes_after_preview():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "我的原件", sender=OPEN)
        await pair(i)
        preview = await cmd(i, "/绑定日记 合并", user=OPEN)
        receipt = extract(preview, "/绑定日记 确认合并 ")
        seed_diary(p, "另外的一天", day="20261021")
        before = i.diary_path(QQ).read_bytes()
        assert "变化" in await cmd(i, "/绑定日记 确认合并 " + receipt, user=OPEN)
        replace_zip_entry(i.diary_path(OPEN), "diaries/20261023.md", b"modified")
        assert "验签失败" in await cmd(i, "/绑定日记 合并", user=OPEN)
        assert before == i.diary_path(QQ).read_bytes()


async def test_binding_write_view_delete_restore_on_peer_keeps_original_peer_file():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "原先的独立日记", sender=OPEN)
        own = i.diary_path(OPEN).read_bytes()
        await pair(i)
        ev = chat("/写日记", user=OPEN)
        i.conversation_manager.set(ev.unified_msg_origin, history=[
            message("user", "星期五去看窗外的薄荷。"), message("assistant", "我也喜欢。")
        ])
        written = await i.run_handler("write_diary_cmd", ev)
        assert "写好" in written[-1], written
        assert len(i.entries(QQ)) == 1
        assert i.diary_path(OPEN).read_bytes() == own
        for user in (QQ, OPEN):
            i.set_replies([{"text": "最新"}])
            viewed = "\n".join(await i.run_handler("view_diary", chat("/查看日记", user=user)))
            assert "用户画像" in viewed and "独立日记" not in viewed, viewed
        i.set_replies([{"text": "全部"}, {"text": "确认删除"}])
        deleted = await i.run_handler("delete_diary", chat("/删除日记", user=OPEN))
        assert not i.entries(QQ) and "已删除" in deleted[-1]
        assert i.diary_path(OPEN).read_bytes() == own
        i.set_replies([{"text": "1"}])
        restored = await i.run_handler("restore_diary", chat("/恢复日记", user=OPEN))
        assert len(i.entries(QQ)) == 1, restored
        assert i.diary_path(OPEN).read_bytes() == own


async def test_binding_revocation_stops_inflight_export_and_old_delete_prompt():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "测试内容")
        link = await pair(i)
        exporting = chat("/导出日记", user=OPEN)
        exporting.captured_dir = i.captured_dir
        gen = p.export_diary(exporting)
        await anext(gen)
        delete_ev = chat("/删除日记", user=OPEN)
        delete = p.delete_diary(delete_ev)
        await anext(delete)
        assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number)
        i.set_replies([{"text": "全部"}, {"text": "确认删除"}])
        results = [part.text async for part in gen]
        assert not exporting.captured_files and "停止发送" in results[-1]
        async for _ in delete:
            pass
        assert "已变化" in delete_ev.result_texts()[0] and len(i.entries(QQ)) == 1
        assert not list(p.data_dir.glob("memory_diary_export_*.zip"))


async def test_binding_history_boundary_on_both_transitions_and_secret_filter():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        ev = chat("/写日记", user=OPEN)
        origin = ev.unified_msg_origin
        past = [message("user", "之前的私人内容不能放到旧账号"),
                message("assistant", "这段对话仅供新入口。")]
        i.conversation_manager.set(origin, history=past)
        link = await pair(i)
        after = [message("user", "这是切换以后的内容"), message("assistant", "收到")]
        commands = [message("user", "diary_bind ABCD-ABCD-ABCD"),
                    message("assistant", "📖 还差原入口确认\n/绑定日记 确认 KLMN-KLMN-KLMN")]
        i.conversation_manager.set(origin, history=past + commands + after)
        await i.run_handler("write_diary_cmd", ev)
        prompts = str(i.provider.calls)
        assert "切换以后的内容" in prompts
        assert "之前的私人内容" not in prompts and "KLMN" not in prompts and "ABCD" not in prompts
        assert "之前的私人内容" not in p._links.path.read_text("utf-8")
        await cmd(i, "/解绑日记 确认 " + link.number)
        p._links = type(p._links)(p.data_dir, p._secret_key)
        i.conversation_manager.set(origin, history=past + commands + after + [message("user", "已解绑后")])
        assert await p._get_history(origin) == [message("user", "已解绑后")]
        i.conversation_manager.set(origin, history=[])
        assert not await p._get_history(origin)
        i.conversation_manager.set(origin, history=after)
        assert await p._get_history(origin) == after


async def test_binding_activities_and_companion_require_current_origin_and_revocation():
    from test_v0712_activity import SOURCE, PLUGIN, source_star
    from test_v073_companion_bridge import _install_stars, _read_request
    async with World(config={**CONFIG, "plugin_activity_sources": [SOURCE]}, persona_prompt="默认") as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "日落之前的天际线")
        star = source_star()
        _install_stars(i, star)
        i.ctx.get_config = lambda umo: {"plugin_set": [PLUGIN, SOURCE], "disabled_plugins": []}
        link = await pair(i)
        ev = chat("/共读", user=OPEN)
        ev.plugins_name = None
        req = _read_request(OPEN, query="天际线")
        req["context"]["scope"].update(platform=ev.get_platform_id(), account_id=ev.get_self_id())
        req["context"]["user"]["subject_id"] = "qq-official-user:" + OPEN
        assert not (await p._companion_read(req))["items"]
        p._companion_observe_event(ev)
        assert (await p._companion_read(req))["items"]
        report = await p.bind_activity_reporter(ev, plugin=star.star_cls)
        assert (await report("chapter:1", "共读第一章"))["queued"]
        assert len(p.external_material_batch(QQ, "private")) == 1
        assert not p.external_material_batch(OPEN, "private")
        await cmd(i, "/解绑日记 确认 " + link.number)
        assert (await report("chapter:2", "共读第二章"))["status"] == "denied"
        assert not (await p._companion_read(req))["items"]
        assert len(p.external_material_batch(QQ, "private")) == 1


async def test_binding_persona_aware_merge_missing_target_and_separate_legacy_names():
    async with World(config=CONFIG, persona_prompt="默认") as world:
        i = world.refactor
        p = i.plugin
        await pair(i)
        ev = chat("hi", user=OPEN)
        world.persona_manager.by_id.update({"小甲": "甲", "小乙": "乙"})
        i.conversation_manager.set(ev.unified_msg_origin, persona_id="小甲")
        source = await p._diary_identity(ev.unified_msg_origin, OPEN)
        target = await p._diary_identity(ev.unified_msg_origin, QQ)
        seed_diary(p, "小甲旧档案", sender=source)
        seed_diary(p, "默认人格", sender=OPEN)
        step = await cmd(i, "/绑定日记 合并", user=OPEN)
        confirm = "/绑定日记 确认合并 " + extract(step, "/绑定日记 确认合并 ")
        i.conversation_manager.set(ev.unified_msg_origin, persona_id="小乙")
        assert "失效" in await cmd(i, confirm, user=OPEN)
        assert not i.diary_path(target).exists()
        i.conversation_manager.set(ev.unified_msg_origin, persona_id="小甲")
        step = await cmd(i, "/绑定日记 合并", user=OPEN)
        confirm = "/绑定日记 确认合并 " + extract(step, "/绑定日记 确认合并 ")
        assert "已补入" in await cmd(i, confirm, user=OPEN)
        assert "小甲旧档案" in p._load_latest(target)[0] and not i.entries(QQ)
        assert "默认人格" in p._load_latest(OPEN)[0]


async def test_binding_astrbot_430_resolver_keeps_session_persona_out_of_shared_default():
    async with World(config=CONFIG, persona_prompt="原默认人格") as world:
        i = world.refactor
        p = i.plugin
        await pair(i)
        peer = chat("/绑定日记 合并", user=OPEN)
        world.persona_manager.by_id.update({"原默认人格": "默认", "小甲": "会话人格"})

        async def resolve(*, umo, platform_name):
            assert umo == peer.unified_msg_origin
            return "小甲", {"name": "小甲", "prompt": "会话人格"}, False

        async def default(umo=None):
            return {"name": "小甲" if umo else "原默认人格", "prompt": "默认"}

        world.persona_manager.resolve_selected_persona = resolve
        world.persona_manager.get_default_persona_v3 = default
        seed_diary(p, "会话独立日记", sender=OPEN + "::p::小甲")
        ident, label = await p._diary_identity_info(peer.unified_msg_origin, QQ, strict=True)
        assert (ident, label) == (QQ + "::p::小甲", "小甲")
        preview = await cmd(i, "/绑定日记 合并", user=OPEN)
        code = extract(preview, "/绑定日记 确认合并 ")
        result = await cmd(i, "/绑定日记 确认合并 " + code, user=OPEN)
        assert "已补入 1 天" in result and not i.entries(QQ)
        assert "会话独立日记" in p._load_latest(ident)[0]


async def test_binding_auto_diary_registers_latest_direct_message_once_and_honors_whitelist():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        src, dest = chat("你好"), chat("继续", user=OPEN)
        i.set_history([message("user", "在原窗口")])
        await pair(i)
        i.conversation_manager.set(dest.unified_msg_origin, history=[message("user", "切换入口之后")])
        p._remember_auto_user(src)
        p._remember_auto_user(dest)
        await p._seed_auto_users_from_conversations()
        assert list(p._auto_users) == [QQ] and p._auto_users[QQ]["umo"] == dest.unified_msg_origin
        p._auto_users.clear()
        p._load_auto_users()
        p.config["allowed_users"] = QQ
        await p._run_auto_diaries("20261023")
        assert not i.provider.calls
        p.config["allowed_users"] = f"{QQ},{OPEN}"
        await p._run_auto_diaries("20261023")
        assert len(i.entries(QQ)) == 1 and not i.entries(OPEN)
        assert "切换入口之后" in str(i.provider.calls) and "在原窗口" not in str(i.provider.calls)
        await p._run_auto_diaries("20261023")
        assert len(i.provider.calls) == 1


async def test_binding_unavailable_storage_and_expired_receipt_keep_original_files():
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        seed_diary(p, "保留共享本", day="20261022")
        seed_diary(p, "保留独立本", sender=OPEN)
        before = [i.diary_path(user).read_bytes() for user in (QQ, OPEN)]
        token = extract(await cmd(i, "/绑定日记"))
        receipt = extract(await cmd(i, "/绑定日记 " + token, user=OPEN), "/绑定日记 确认 ")
        p._links.pending[0].expires = 0
        assert "已绑定" not in await cmd(i, "/绑定日记 确认 " + receipt)
        assert not p._links.links
        await pair(i)
        preview = await cmd(i, "/绑定日记 合并", user=OPEN)
        code = extract(preview, "/绑定日记 确认合并 ")
        with patch.object(p, "_write_zip_atomic", side_effect=OSError("simulated disk full")):
            reply = await cmd(i, "/绑定日记 确认合并 " + code, user=OPEN)
        assert "已补入" not in reply
        assert [i.diary_path(user).read_bytes() for user in (QQ, OPEN)] == before
        backup, = (p.data_dir / "link_backups").glob("*/*.zip")
        assert backup.read_bytes() == before[0]
        assert "失效" in await cmd(i, "/绑定日记 确认合并 " + code, user=OPEN)


async def test_binding_pending_reload_and_concurrent_confirmation_no_reuse():
    import asyncio
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        first = extract(await cmd(i, "/绑定日记"))
        p._links = type(p._links)(p.data_dir, p._secret_key)
        assert "无效" in await cmd(i, "/绑定日记 " + first, user=OPEN)
        token = extract(await cmd(i, "/绑定日记"))
        claims = await asyncio.gather(*(cmd(i, "/绑定日记 " + token, user=user) for user in (OPEN, OTHER)))
        issued, = [text for text in claims if "\n/绑定日记 确认 " in text]
        assert sum("无效" in text for text in claims) == 1
        receipt = extract(issued, "/绑定日记 确认 ")
        results = await asyncio.gather(*(cmd(i, "/绑定日记 确认 " + receipt) for _ in range(2)))
        assert sum("已绑定" in text for text in results) == 1 and len(p._links.links) == 1
        assert len(json.loads(p._links.path.read_bytes())["payload"]["links"]) == 1


async def test_binding_group_lookup_does_not_require_a_preexisting_group_route():
    # Even identical private/member OpenID strings never imply diary access.
    async with World(config=CONFIG) as world:
        i = world.refactor
        p = i.plugin
        link = await pair(i)
        ev = chat("你好", user=OPEN, group=CLOUD_GROUP)
        assert not p._event_owner(ev)
        ref = await cmd(i, "/日记群标识", user=OPEN, group=CLOUD_GROUP)
        assert "群查询编号" in ref and OPEN not in ref and CLOUD_GROUP not in ref
        assert not p._event_owner(ev)
        p.config["group_require_at"] = True
        assert not await cmd(i, "/日记群标识", user=OPEN, group=CLOUD_GROUP)
        p.config["group_require_at"] = False
        p.config["allowed_users"] = QQ
        assert not await cmd(i, "/日记群标识", user=OPEN, group=CLOUD_GROUP)
        p.config["allowed_users"] = f"{QQ},{OPEN}"
        p.config["qq_linked_groups"] = f"{link.number}/{CLOUD_GROUP}/{OPEN}={GROUP}"
        assert p._event_owner(ev) == QQ and str(p._event_scope(ev)) == "group:" + GROUP


async def test_binding_revocation_during_persona_lookup_discards_pending_work():
    config = dict(CONFIG, context_recall_enabled=True, enable_auto_inject=False,
                  context_token_limit=0)
    async with World(config=config) as world:
        i = world.refactor
        p = i.plugin
        p._save_diary(QQ, "南淮大学 私人资料", origin="private", mode="full")
        link = await pair(i)
        ev = chat("上次我们讨论的南淮大学是什么", user=OPEN)
        assert "私人资料" in await inject(i, ev)
        original = p._diary_identity

        async def switching(*args, **kwargs):
            result = await original(*args, **kwargs)
            if p._links.links:
                assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number)
            return result

        with patch.object(p, "_diary_identity", switching):
            assert "私人资料" not in await inject(i, ev)
            assert not p._links.links
            link = await pair(i)
            await i.run_handler("memo_cmd", chat("/记一下 不应入账", user=OPEN))
            assert not p._links.links
            assert not p._load_memos(QQ) and not p._load_memos(OPEN)


async def test_binding_unlink_during_annotation_does_not_deliver_earlier_recall():
    async with World(config=dict(CONFIG, context_recall_enabled=True)) as world:
        i = world.refactor
        p = i.plugin
        link = await pair(i)
        p._save_diary(QQ, "南淮大学 私人资料", origin="private", mode="full")

        async def revoke(*args, **kwargs):
            assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number)
            return ""

        with patch.object(p, "_annotation_block_for_inject", revoke):
            req = await inject(i, chat("上次我们讨论的南淮大学是什么", user=OPEN))
        assert not p._links.links and "私人资料" not in req


async def test_binding_reconnect_does_not_resume_mood_or_sentinel_from_old_link():
    async with World(config=dict(CONFIG, chat_mood={"enabled": True})) as world:
        i = world.refactor
        p = i.plugin
        link = await pair(i)
        ev = chat("今天终于到了", user=OPEN)
        await inject(i, ev)
        assert ev.get_extra("memory_diary.chat_mood.turn")
        assert "已解绑" in await cmd(i, "/解绑日记 确认 " + link.number)
        new_link = await pair(i)
        assert new_link.number != link.number
        with patch.object(p, "_schedule_mood_turn") as observe:
            await p.on_llm_response(ev, FakeLLMResponse("这条回复属于上一次绑定。"))
            observe.assert_not_called()

        original = p._diary_identity

        async def revoke(*args, **kwargs):
            result = await original(*args, **kwargs)
            assert "已解绑" in await cmd(i, "/解绑日记 确认 " + new_link.number)
            return result

        with patch.object(p, "_watch_ratios", return_value=(0.1, 0.2)), \
                patch.object(p, "_context_limit", return_value=1), \
                patch.object(p, "_diary_identity", revoke):
            await p._watch_context(ev, ProviderRequest(prompt="这次请求不再允许后台写日记"))
        assert not p._links.links and not p._diary_tasks and not p._writing
