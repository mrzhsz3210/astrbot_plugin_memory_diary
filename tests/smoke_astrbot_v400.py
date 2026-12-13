"""在 v4.0.0 宿主上通过当前私聊会话的模型写入并验签读回一篇日记。"""

import asyncio
import os
import tempfile
from pathlib import Path

from harness import env, loader


async def check_private_write():
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Plain
    from astrbot.api.star import Context
    from astrbot.core import astrbot_config, db_helper, sp
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.persona_mgr import PersonaManager
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import LLMResponse, ProviderType
    from astrbot.core.provider.manager import ProviderManager

    observation = "笔记本夹了一张蓝色车票"
    diary_text = f"整理书架时，她发现{observation}。"

    class LocalModel:
        async def text_chat(self, prompt, **kwargs):
            assert observation in prompt, "写作提示中缺少本次私聊的实际历史"
            return LLMResponse(role="assistant", completion_text=diary_text)

    await db_helper.initialize()
    configs = AstrBotConfigManager(astrbot_config, sp)
    personas = PersonaManager(db_helper, configs)
    conversations = ConversationManager(db_helper)
    providers = ProviderManager(configs, db_helper, personas)
    context = Context(
        event_queue=asyncio.Queue(), config=astrbot_config, db=db_helper,
        provider_manager=providers, platform_manager=None, conversation_manager=conversations,
        message_history_manager=None, persona_manager=personas, astrbot_config_mgr=configs,
    )
    sender = "10001"
    command = "/日记 简记"
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "10002"
    message.sender = MessageMember(sender, "测试读者")
    message.message = [Plain(command)]
    event = AstrMessageEvent(command, message, PlatformMetadata("aiocqhttp", "", "ci"), sender)

    # 只给这个会话分配模型；写作时漏传会话标识将无法取到它。
    providers.inst_map["local"] = LocalModel()
    await providers.set_provider("local", ProviderType.CHAT_COMPLETION, event.unified_msg_origin)
    await conversations.new_conversation(
        event.unified_msg_origin, content=[{"role": "user", "content": observation}],
    )

    plugin_type = loader.get_module("refactor").MemoryDiaryPlugin
    config = {"enable_auto_diary": False, "current_self_enabled": False, "use_persona": False}
    plugin = plugin_type(context, config)
    assert plugin.data_dir.resolve().is_relative_to(Path(os.environ["ASTRBOT_ROOT"]))
    try:
        await plugin.initialize()
        replies = [r.get_plain_text() async for r in plugin.write_diary_cmd(event)]
    finally:
        await plugin.terminate()
    assert plugin._diary_path(sender).is_file(), replies

    reopened = plugin_type(context, config)
    try:
        content, tampered, name = reopened._load_latest(sender)
    finally:
        await reopened.terminate()
    assert name and not tampered and diary_text in content, (name, tampered, replies)
    print("AstrBot v4.0.0 私聊会话选模、写日记及重开验签读回通过。")


async def run_isolated():
    from astrbot.core import db_helper

    try:
        await check_private_write()
    finally:
        # Release SQLite handles before Windows removes the temporary directory.
        await db_helper.engine.dispose()


if __name__ == "__main__":
    env.ensure_astrbot_importable()
    with tempfile.TemporaryDirectory(prefix="diary-v400-") as tmp:
        os.environ["ASTRBOT_ROOT"] = tmp
        try:
            asyncio.run(run_isolated())
        finally:
            loader.cleanup()
