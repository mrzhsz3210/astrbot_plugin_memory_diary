"""从聊天与存储入口验证旧加密备份、整本快照及冲突恢复。"""

from unittest.mock import patch

from harness.world import World
from test_image_storage import png
from test_v077_persona_trash import DAY, SENDER, YESTERDAY, _seed_two_days, private_event


def _save_self(plugin, text):
    assert plugin.save_current_self(SENDER, {"current": {"revision": 1, "text": text}})


def _entries(plugin):
    with plugin._diary_zip(plugin._diary_path(SENDER)) as archive:
        return {item: archive.read(item) for item in archive.namelist()}


async def test_recovery_existing_encrypted_backup_from_chat():
    config = {"use_persona": False, "diary_op_interval": 0,
              "storage_encryption_enabled": True, "storage_encryption_passphrase": "fixture-passphrase"}
    async with World(config=config) as world:
        inst = world.refactor
        plugin = inst.plugin
        plugin._save_diary(SENDER, "旧日记", entry_name_hint=DAY)
        assert plugin.save_image(SENDER, png(1), DAY, 1, "旧图")
        live = plugin._diary_path(SENDER)
        expected = _entries(plugin)
        # v0.7.7 滚动备份原样保存原本密文，备份名多出时间戳。
        backup = plugin._backup_dir() / f"{live.stem}_20261023_120000.zip"
        backup.parent.mkdir(exist_ok=True)
        backup.write_bytes(live.read_bytes())
        expected_ciphertext = live.read_bytes()
        damaged = expected_ciphertext[:-1] + bytes([expected_ciphertext[-1] ^ 1])
        live.write_bytes(damaged)
        inst.set_replies([{"text": "B1"}])
        output = "\n".join(await inst.run_handler("restore_diary", private_event("/恢复日记")))
        assert "1 天：2026-10-23" in output and "已从自动备份恢复" in output
        assert _entries(plugin) == expected and plugin.is_diary_encrypted(live.read_bytes())
        assert any(p.read_bytes() == damaged for p in live.parent.glob("*.corrupt-*.zip"))


async def test_recovery_all_days_snapshot_preserves_every_entry():
    async with World(config={"use_persona": False}) as world:
        plugin = world.refactor.plugin
        _seed_two_days(plugin)
        _save_self(plugin, "写给下一次的我")
        plugin.enqueue_external_material(SENDER, "bridge", "one", "待吸收")
        assert plugin.save_image(SENDER, png(2), DAY, 1, "示例")
        expected = _entries(plugin)
        assert plugin._delete_entries(SENDER, plugin._list_entries(SENDER)) == 2
        item, = plugin.list_trash(SENDER)
        assert plugin.restore_trash(SENDER, item["id"]) == ([YESTERDAY, DAY], [], "")
        assert _entries(plugin) == expected


async def test_recovery_unreadable_snapshot_preserves_live_file():
    async with World(config={"use_persona": False}) as world:
        plugin = world.refactor.plugin
        _seed_two_days(plugin)
        live = plugin._diary_path(SENDER)
        before = live.read_bytes()
        with patch.object(plugin, "_read_trash_item", return_value=(None, None)):
            assert not plugin._delete_diary(SENDER)
        assert live.read_bytes() == before and not plugin.list_trash(SENDER)
        live.write_bytes(b"damaged ZIP")
        assert not plugin._delete_diary(SENDER)
        assert live.read_bytes() == b"damaged ZIP"


async def test_recovery_whole_merges_new_materials_and_preserves_new_diary():
    async with World(config={"use_persona": False}) as world:
        plugin = world.refactor.plugin
        _seed_two_days(plugin)
        _save_self(plugin, "旧信")
        plugin.enqueue_external_material(SENDER, "bridge", "old", "旧素材")
        assert plugin.save_image(SENDER, png(1), DAY, 1, "旧图")
        assert plugin._delete_diary(SENDER)
        plugin._save_diary(SENDER, "同日新日记", entry_name_hint=DAY)
        _save_self(plugin, "新信")
        plugin.enqueue_external_material(SENDER, "bridge", "new", "新素材")
        item, = plugin.list_trash(SENDER)
        assert plugin.restore_trash(SENDER, item["id"]) == ([YESTERDAY], [DAY], "")
        assert plugin.load_current_self(SENDER)[0]["current"]["text"] == "新信"
        assert {m["ext_id"] for m in plugin.load_external_materials(SENDER)[0]["items"]} == {"new", "old"}
        assert "同日新日记" in plugin._load_entry(SENDER, plugin._md_entry(DAY))[0]
        assert not any(name.startswith("images/") for name in _entries(plugin))
        assert plugin.list_trash(SENDER)[0]["id"] == item["id"]


async def test_recovery_changed_live_book_cancels_stale_backup_choice():
    async with World(config={"use_persona": False}) as world:
        plugin = world.refactor.plugin
        _seed_two_days(plugin)
        backup, = plugin.list_diary_backups(SENDER)
        live = plugin._diary_path(SENDER)
        live.unlink()
        plugin._save_diary(SENDER, "等待确认时新写的日记", entry_name_hint=DAY)
        expected = live.read_bytes()
        days, error = plugin.restore_diary_backup(SENDER, backup["name"])
        assert not days and error
        assert live.read_bytes() == expected


async def test_recovery_wrong_passphrase_retains_encrypted_original():
    config = {"storage_encryption_enabled": True, "storage_encryption_passphrase": "fixture-passphrase"}
    async with World(config=config) as world:
        plugin = world.refactor.plugin
        _seed_two_days(plugin)
        live = plugin._diary_path(SENDER)
        expected = live.read_bytes()
        plugin.config["storage_encryption_passphrase"] = "different-passphrase"
        backup, = plugin.list_diary_backups(SENDER)
        assert backup["unreadable"]
        days, error = plugin.restore_diary_backup(SENDER, backup["name"])
        assert not days and error and not plugin._delete_diary(SENDER)
        assert live.read_bytes() == expected
