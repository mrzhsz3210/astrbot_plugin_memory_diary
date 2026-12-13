"""Offline OneBot and official QQ adapter smoke test for AstrBot 4.29.3 / 4.30.3."""
import asyncio
import re
from types import SimpleNamespace

from harness import env, loader

env.isolate_astrbot_root()
env.ensure_astrbot_importable()

from aiocqhttp import Event
from botpy.message import C2CMessage, GroupMessage

from astrbot.api.platform import PlatformMetadata, MessageType
from astrbot.core import astrbot_config
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import QQOfficialPlatformAdapter
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import QQOfficialMessageEvent
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_event import QQOfficialWebhookMessageEvent
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.star.filter.command import CommandFilter
from harness.world import World

QQ = "10001"
OPEN = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"


async def napcat(text):
    event = Event(post_type="message", self_id=99999, user_id=int(QQ), time=0, message_type="private",
                  sub_type="friend", sender={"user_id": int(QQ), "nickname": "甲"}, message_id=101,
                  message=[{"type": "text", "data": {"text": text}}])
    msg = await AiocqhttpAdapter._convert_handle_message_event(SimpleNamespace(), event)
    return AiocqhttpMessageEvent(msg.message_str, msg, PlatformMetadata("aiocqhttp", "", "实例一"),
                                 msg.session_id, None)


async def official(text, websocket, group=False):
    attrs = {"id": "msg", "content": text, "author": {"user_openid": OPEN}}
    if group:
        attrs.update(group_openid="test_group", author={"member_openid": "test_member"})
    raw = (GroupMessage if group else C2CMessage)(None, "id", attrs)
    kind = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
    msg = await QQOfficialPlatformAdapter._parse_from_qqofficial(raw, kind)
    if group:
        msg.group_id = raw.group_openid
    msg.session_id = msg.group_id if group else msg.sender.user_id
    event_type = QQOfficialMessageEvent if websocket else QQOfficialWebhookMessageEvent
    platform = PlatformMetadata("qq_official" if websocket else "qq_official_webhook", "", "实例二")
    bot = SimpleNamespace(platform=SimpleNamespace(appid="102030"))
    return event_type(msg.message_str, msg, platform, msg.session_id, bot)


async def call(plugin, event):
    # WakingStage strips the slash before applying a plugin's CommandFilter.
    event.is_at_or_wake_command = True
    event.message_str = event.message_str.lstrip("/")
    for md in star_handlers_registry:
        if md.handler_module_path != type(plugin).__module__:
            continue
        for filt in md.event_filters:
            if isinstance(filt, CommandFilter) and filt.filter(event, astrbot_config):
                handler = getattr(plugin, md.handler_name)
                return "\n".join([part.text async for result in handler(
                    event, **event.get_extra("parsed_params")
                ) for part in result.chain])
    raise AssertionError("Command not registered")


async def check_upgrade(plugin, originals, reload_plugin):
    """Check two previously signed books with the freshly installed plugin."""
    assert [plugin._diary_path(user).read_bytes() for user in (QQ, OPEN)] == originals
    start = await call(plugin, await napcat("/绑定日记"))
    claim = re.search(r"(?m)^/绑定日记 [A-Z2-9-]+$", start)[0]
    check = await call(plugin, await official(claim, True))
    confirm = re.search(r"(?m)^/绑定日记 确认 [A-Z2-9-]+$", check)[0]
    assert "已绑定" in await call(plugin, await napcat(confirm))
    assert "桃花" in await call(plugin, await official("/回忆 桃花", True))
    preview = await call(plugin, await official("/绑定日记 合并", True))
    assert "确认合并" in preview, preview
    commit = re.search(r"(?m)^/绑定日记 确认合并 [A-Z2-9-]+$", preview)[0]
    assert "已补入 1 天" in await call(plugin, await official(commit, True))
    assert "木棉花" in await call(plugin, await napcat("/回忆 木棉花"))
    plugin = await reload_plugin()
    assert "桃花" in await call(plugin, await official("/回忆 桃花", True))
    number = plugin._links.links[0].number
    assert "已解绑" in await call(plugin, await official(f"/解绑日记 确认 {number}", True))
    assert "桃花" not in await call(plugin, await official("/回忆 桃花", True))
    assert plugin._diary_path(OPEN).read_bytes() == originals[1]
    print("PASS: upgrade, signed diary preservation, binding, merge, hot reload and unlink")


async def main():
    for websocket in (True, False):
        async with World(config={"use_persona": False, "diary_op_interval": 0}) as world:
            p = world.refactor.plugin
            p._save_diary(QQ, "星期六去看杏花", sender_name="甲", origin="private", mode="full")
            start = await call(p, await napcat("/绑定日记"))
            submit = re.search(r"(?m)^/绑定日记 [A-Z2-9-]+$", start)[0]
            challenge = await call(p, await official(submit, websocket))
            accept = re.search(r"(?m)^/绑定日记 确认 [A-Z2-9-]+$", challenge)[0]
            assert "已绑定" in await call(p, await napcat(accept))
            assert "杏花" in await call(p, await official("/回忆 杏花", websocket))
            assert "杏花" not in await call(p, await official("/回忆 杏花", websocket, True))
            await call(p, await official("/记一下 把书还给小林", websocket))
            assert "还给小林" in await call(p, await napcat("/查看备忘"))
            number = p._links.links[0].number
            p.config["qq_linked_groups"] = f"{number}/test_group/test_member=12345"
            group = await official("/记一下 群里的活动", websocket, True)
            assert str(p._event_scope(group)) == "group:12345"
            await call(p, group)
            assert p._load_memos(QQ, scope="group:12345")[0]["text"] == "群里的活动"
            assert "已解绑" in await call(p, await official(f"/解绑日记 确认 {number}", websocket))
            assert "杏花" not in await call(p, await official("/回忆 杏花", websocket))
            assert "杏花" in await call(p, await napcat("/回忆 杏花"))
            print("PASS: OneBot ->", "QQ WebSocket" if websocket else "QQ Webhook",
                  "private link, recall, memo, group isolation, unlink")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        loader.cleanup()
