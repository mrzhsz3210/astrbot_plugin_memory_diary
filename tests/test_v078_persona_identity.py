"""人格分本升级和陪伴插件的私聊会话归属。"""
from harness.fakes import FakeWebRequest, make_event
from harness.world import World
from test_v073_companion_bridge import SENDER, UMO, _read_request
from test_web import _call

DAY = "20261023"


def save_book(plugin, diary_id, text, day=DAY):
    plugin._save_diary(diary_id, text, sender_name="测试", entry_name_hint=day,
                       origin="private", scope="private", mode="full")


async def test_persona_colliding_names_keep_ambiguous_legacy_book_separate():
    async with World(persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        legacy = f"{SENDER}::p::AB"
        save_book(plugin, legacy, "归属未知的旧记录")
        original = plugin._diary_path(legacy).read_bytes()
        world.persona_manager.by_id.update({"AB": "短名称", "A B": "空格"})
        keys = []
        for pid in ("AB", "A B"):
            inst.set_history([], persona_id=pid)
            key = await plugin._diary_identity(UMO, SENDER)
            assert not plugin._list_entries(key)
            save_book(plugin, key, pid)
            keys.append(key)
        assert len(set([legacy, *keys])) == 3
        del world.persona_manager.by_id["A B"]
        inst.set_history([], persona_id="AB")
        assert await plugin._diary_identity(UMO, SENDER) == keys[0]
        assert plugin._diary_path(legacy).read_bytes() == original
        text, tampered = plugin._load_entry(legacy, f"diaries/{DAY}.md")
        assert "归属未知" in text and not tampered


async def test_persona_unique_legacy_and_long_ids_survive_switch():
    async with World(persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        legacy = f"{SENDER}::p::原姓名"
        save_book(plugin, legacy, "旧版已签名正文")
        original = plugin._diary_path(legacy).read_bytes()
        world.persona_manager.by_id["原姓 名"] = "历史人格"
        inst.set_history([], persona_id="原姓 名")
        assert await plugin._diary_identity(UMO, SENDER) == legacy
        assert plugin._diary_path(legacy).read_bytes() == original
        # 后来新增同名别体，已确认过的旧签名域仍然属于原主人。
        world.persona_manager.by_id["原姓名"] = "新建"
        inst.set_history([], persona_id="原姓名")
        newcomer = await plugin._diary_identity(UMO, SENDER)
        assert newcomer != legacy and plugin._list_entries(newcomer) == []
        prefix = "长" * 64
        names = [prefix + "甲", prefix + "乙", "__default__", " \n"]
        world.persona_manager.by_id.update(dict.fromkeys(names, "人格"))
        keys = set()
        for pid in names:
            inst.set_history([], persona_id=pid)
            ident = await plugin._diary_identity(UMO, SENDER)
            assert ident != SENDER and not any(c.isspace() for c in ident)
            keys.add(ident)
        assert len(keys) == len(names)


async def test_companion_persona_read_and_summary_follow_observed_private_session():
    async with World(persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        world.persona_manager.by_id["深夜人设"] = "深夜人设"
        inst.set_history([], persona_id="深夜人设")
        selected = await plugin._diary_identity(UMO, SENDER)
        save_book(plugin, SENDER, "默认日记薄荷")
        save_book(plugin, selected, "人格日记薄荷")
        save_book(plugin, selected, "人格第二天", "20261024")
        request = _read_request(query="薄荷")
        plugin._companion_observe_event(make_event("群聊", group_id="12345"))
        assert await plugin._companion_read(request) == {"items": []}
        plugin._companion_observe_event(make_event("私聊"))
        recalled = await plugin._companion_read(request)
        assert "人格日记薄荷" in recalled["items"][0]["content"]
        assert (await plugin._companion_summary(request))["counts"]["total"] == 2
        inst.set_history([], persona_id="")
        assert "默认日记薄荷" in (await plugin._companion_read(request))["items"][0]["content"]
        assert (await plugin._companion_summary(request))["counts"]["total"] == 1

        world.persona_manager.get_default_persona_v3 = lambda umo: None
        assert await plugin._companion_read(request) == {"items": []}
        try:
            await plugin._companion_summary(request)
        except ValueError:
            pass
        else:
            raise AssertionError("人格未知时不得展示默认本的统计")
        # 同一实例/账号学到同一主体的两个不同私聊 UMO，请求里没有可靠区分信息。
        plugin._companion_observe_event(make_event("另一会话", umo="aiocqhttp:FriendMessage:other-session"))
        plugin.config["persona_isolation"] = False
        assert await plugin._companion_read(request) == {"items": []}


async def test_companion_persona_private_platform_instance_must_match_observed_origin():
    async with World(persona_prompt="默认") as world:
        plugin = world.refactor.plugin
        save_book(plugin, SENDER, "按平台实例召回薄荷")
        request = _read_request(query="薄荷")
        event = make_event("私聊", umo=f"我的 QQ:FriendMessage:{SENDER}")
        event.get_platform_name = lambda: "aiocqhttp"
        plugin._companion_observe_event(event)
        assert await plugin._companion_read(request) == {"items": []}
        request["context"]["scope"]["platform"] = "我的 QQ"
        items = (await plugin._companion_read(request))["items"]
        assert "按平台实例召回薄荷" in items[0]["content"]


async def test_persona_book_list_and_export_distinguish_original_names():
    async with World(persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        names = ["AB", "A B", "长" * 64 + "甲", "长" * 64 + "乙", "换\n行", "~" + "a" * 64]
        world.persona_manager.by_id.update(dict.fromkeys(names, "人格设定"))
        ids = {}
        for name in names:
            inst.set_history([], persona_id=name)
            diary_id = await plugin._diary_identity(UMO, SENDER)
            ids[diary_id] = name.replace("\n", r"\u000a")
            save_book(plugin, diary_id, "个人内容")
            path = plugin._diary_path(diary_id)
            with plugin._diary_zip(path) as book:
                readme = book.read(plugin.README_ZIP_ENTRY).decode()
            assert f"用户ID：{diary_id}\n" in readme
            assert f"所属人格：{ids[diary_id]}\n" in readme
        listed = await _call(plugin.web_list_users, FakeWebRequest())
        rows = listed["body"]["users"]
        assert len(rows) == len(names)
        assert {row["owner"]: row["persona"] for row in rows} == ids
        assert all(row["account"] == SENDER for row in rows)
        prefs = plugin._load_pref_data(SENDER)
        for diary_id in prefs["persona_display_names"]:
            prefs["persona_display_names"][diary_id] = 7
        assert plugin._save_pref_data(SENDER, prefs)
        recovered = (await _call(plugin.web_list_users, FakeWebRequest()))["body"]["users"]
        assert {row["owner"]: row["persona"] for row in recovered} == ids

        # 独立复制日记包、尚未有本机偏好时，网页仍能读出包内显示名。
        plugin._pref_path(SENDER).unlink()
        copied = (await _call(plugin.web_list_users, FakeWebRequest()))["body"]["users"]
        assert {row["owner"]: row["persona"] for row in copied} == ids
