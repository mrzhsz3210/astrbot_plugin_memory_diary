"""备忘在本篇提交后按编号消费，覆盖写作等待和旧数据升级。"""

from harness.world import World


SENDER = "10001"


async def test_memo_write_batch_keeps_identical_memo_added_during_generation():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        old = {
            "time": plugin._now().strftime("%Y-%m-%d %H:%M"),
            "text": "周三交稿",
            "scene": "private",
        }
        assert plugin._save_memos_list(SENDER, [old.copy(), old.copy()])
        scripted_chat = inst.provider.text_chat
        inst.provider.replies[:] = ["她说周三交稿，我记下了这一天。"]
        new_id = None

        async def add_while_writing(**kwargs):
            nonlocal new_id
            assert "周三交稿" in kwargs["prompt"]
            first, second = plugin._load_memos(SENDER)
            assert first["id"] != second["id"]
            assert plugin._append_memo(SENDER, "周三交稿")[1]
            new_id = plugin._load_memos(SENDER)[-1]["id"]
            return await scripted_chat(**kwargs)

        inst.provider.text_chat = add_while_writing
        content, err = await plugin._write_diary(
            inst.default_umo(), SENDER, "小橙", requested_mode="brief"
        )
        assert content and not err, err
        remaining = plugin._load_memos(SENDER)
        assert len(remaining) == 1 and remaining[0]["text"] == old["text"]
        assert remaining[0]["time"] == old["time"]
        assert plugin._load_memos(SENDER, for_write=True)[0]["id"] == new_id


async def test_memo_write_batch_group_consumes_only_submitted_records():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        assert plugin._append_memo(SENDER, "下周一交稿", scope="group:A")[1]
        assert plugin._append_memo(SENDER, "周四订票", scope="group:B")[1]
        scripted_chat = inst.provider.text_chat

        async def add_while_writing(**kwargs):
            assert "下周一交稿" in kwargs["prompt"] and "周四订票" not in kwargs["prompt"]
            assert plugin._append_memo(SENDER, "交稿前核对页码", scope="group:A")[1]
            return await scripted_chat(**kwargs)

        inst.provider.text_chat = add_while_writing
        content, err = await plugin._write_diary(
            inst.default_umo(), SENDER, "小橙", is_group=True, scope="group:A", requested_mode="brief"
        )
        assert content and not err, err
        assert [m["text"] for m in plugin._load_memos(SENDER, scope="group:A")] == ["交稿前核对页码"]
        assert [m["text"] for m in plugin._load_memos(SENDER, scope="group:B")] == ["周四订票"]


async def test_memo_write_batch_keeps_records_after_failed_save():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        assert plugin._append_memo(SENDER, "周末去听戏")[1]
        before = plugin._load_memos(SENDER)

        def failed_save(*args, **kwargs):
            raise OSError("存储空间不足")

        plugin._save_diary = failed_save
        content, err = await plugin._write_diary(
            inst.default_umo(), SENDER, "小橙", requested_mode="brief"
        )
        assert not content and err
        assert plugin._load_memos(SENDER) == before


async def test_memo_write_batch_requires_persisted_legacy_ids():
    async with World(config={"use_persona": False}) as world:
        inst = world.refactor
        plugin = inst.plugin
        legacy = {"text": "周末去听戏", "time": "2026-09-01 20:00", "scene": "private"}
        assert plugin._save_memos_list(SENDER, [legacy])
        plugin._save_pref_data = lambda sender_id, data: False

        content, err = await plugin._write_diary(
            inst.default_umo(), SENDER, "小橙", requested_mode="brief"
        )
        assert not content and "备忘编号保存失败" in err
        assert plugin._load_memos(SENDER) == [legacy]
        assert not inst.provider.calls
