"""Private two-way consent for QQ diary access. No account ID is accepted as proof."""
import asyncio
import secrets
import time

from astrbot.api.event import AstrMessageEvent

from ..memory_diary.binding import OFFICIAL, BindingError
from ..memory_diary.binding_merge import merge_linked_book
from ..memory_diary.log import logger
from ..memory_diary.scope import scope_from_event


class BindingCommandsMixin:
    def _private_binding_endpoint(self, event):
        if scope_from_event(event).is_group:
            raise BindingError("绑定和解绑只在私聊办理。请勿把绑定码或回执发到群里。")
        endpoint = self._chat_endpoint(event)
        if not endpoint:
            raise BindingError("请从 NapCat / OneBot 或 QQ 官方机器人单聊办理。需要能识别平台实例和机器人账号。")
        self._links.require_store()
        self._links.prune()
        return endpoint

    def _binding_status(self, endpoint):
        links = self._links.matching(endpoint)
        lines = [f"📖 当前入口 · {endpoint.label}"]
        if not links:
            lines.append("还没有绑定。原入口发 /绑定日记 获取一次性码。")
        for link in links:
            if endpoint == link.primary:
                lines.append(f"原入口 → {link.peer.label}　编号 {link.number}")
            else:
                lines.append(f"正在共用 {link.primary.label} 的日记　编号 {link.number}")
                lines.append("想补入此入口以前写过的日记，先发 /绑定日记 合并 预览。")
            lines.append(f"停止共享可发 /解绑日记 确认 {link.number}")
        req = self._links.request(endpoint)
        if req:
            if req.peer is None:
                lines.append("等待新入口使用绑定码。")
            elif req.primary == endpoint:
                lines.append(f"等待确认 {req.peer.label}。只使用自己在新入口收到的回执。")
            else:
                lines.append("等待原入口确认。请将回执指令发回原私聊。")
            lines.append("发 /绑定日记 取消 可撤回本次申请。")
        return "\n".join(lines)

    async def _binding_notice(self, endpoint, message):
        # No secret or content in proactive notices. Both endpoints can check status
        # independently if QQ forbids proactive delivery.
        try:
            from astrbot.api.event import MessageChain
            await asyncio.wait_for(
                self.context.send_message(endpoint.origin, MessageChain().message(message)), 4
            )
        except Exception:
            logger.debug("[memory_diary] 未投递绑定通知，仍可在私聊查询状态")

    async def _binding_reply(self, event, endpoint, args):
        store = self._links
        if args == ["状态"]:
            if store.matching(endpoint) and not self._event_owner(event):
                return ("📖 原入口不在当前白名单内，共享已暂停。请管理员核对两端的白名单。\n"
                        + self._binding_status(endpoint))
            return self._binding_status(endpoint)
        if args == ["取消"]:
            store.cancel(endpoint)
            return "📖 待确认的申请和合并预览已取消，现有绑定不变。"
        if len(args) == 2 and args[0] == "群参数":
            if not self._is_admin_event(event):
                raise BindingError("仅 AstrBot 管理员可私聊核对群参数。")
            result = store.group_lookups.pop(args[1], None)
            if not result:
                raise BindingError("群查询编号无效或已过期。")
            _, member, group = result
            return (f"📖 QQ 官方实例 {member.instance}，AppID {member.bot}\n"
                    f"核对同一位成员、同一个群和私聊绑定编号后，在「QQ 群绑定」填写\n"
                    f"绑定编号/{group}/{member.user}=原群号\n请勿公开这些信息。")
        if not self._event_owner(event):
            raise BindingError("身份不匹配或原账号不在白名单，已拒绝操作。")
        if not args:
            code = store.issue(endpoint)
            return (f"📖 这是原入口 · {endpoint.label}\n"
                    "请在同一个 AstrBot 的新机器人私聊里发送\n"
                    f"/绑定日记 {code}\n"
                    "10 分钟内有效，只用一次。再把新入口给你的回执发回这里。\n"
                    "确认后，两个入口按人格共用日记和备忘，都能读写、删除、导出。"
                    "新入口原来的日记单独保留。请勿把码或回执转给别人。")
        if len(args) == 2 and args[0] == "确认":
            req = store.request(endpoint)
            boundary = None
            if req and req.primary == endpoint and req.peer:
                boundary = store.boundary(*await self._raw_conversation(req.peer.origin))
                store.require_store()
                store.prune()
                if self._terminated or store.request(endpoint) is not req:
                    raise BindingError("绑定申请已过期或取消，请重新申请。")
            link = store.confirm(endpoint, args[1], self._is_allowed, self._binding_busy, boundary)
            self._forget_link_sessions(link)
            await self._binding_notice(link.peer, "📖 日记已绑定。发 /绑定日记 状态 查看，或发 /绑定日记 合并 预览旧本。")
            return (f"📖 已绑定 {link.peer.label}，编号 {link.number}。两边使用相同人格即可共用日记。"
                    "新入口原来的日记仍在，需合并请在新入口发送 /绑定日记 合并。"
                    "发 /解绑日记 可停止共享。")
        if args == ["合并"] or (len(args) == 2 and args[0] == "确认合并"):
            matches = store.matching(endpoint)
            if not matches or matches[0].peer != endpoint:
                raise BindingError("请从绑定后的新入口私聊发起合并。")
            link = matches[0]
            # Resolve the persona once. The same persona can have different legacy
            # vs hashed keys in the original and destination books.
            strict = getattr(self.context, "persona_manager", None) is not None
            source, persona = await self._diary_identity_info(
                event.unified_msg_origin, endpoint.user, strict=strict, return_persona_id=True
            )
            if not source or self._terminated or self._event_owner(event) != link.primary.user or (
                store.matching(endpoint) != [link]
            ):
                raise BindingError("无法确认当前人格或绑定已变化，未合并。")
            target = (self._persona_storage_identity(link.primary.user, persona)
                      if persona else link.primary.user)
            return merge_linked_book(self, link, source, target, args[1] if len(args) == 2 else None)
        if len(args) == 1:
            primary, receipt = store.claim(endpoint, args[0], self._is_allowed)
            await self._binding_notice(primary, f"📖 {endpoint.label} 正在申请共用你的日记。"
                                       "只确认自己在新入口收到的回执。非本人操作请发 /绑定日记 取消。")
            return (f"📖 还差原入口确认 · {primary.label}\n"
                    "请回到原私聊发送下面整行指令，勿发给别人\n"
                    f"/绑定日记 确认 {receipt}\n"
                    "有效期从首次申请起共 10 分钟。确认后按人格共用日记和备忘，"
                    "两边均可读写、删除、导出。此入口旧本保留，原入口不会自动看到它。"
                    "绑定后可发 /绑定日记 合并 预览补入日期。")
        raise BindingError("发 /绑定日记 获取一次性码，或发 /绑定日记 状态 查看进度。")

    async def _handle_diary_bind(self, event: AstrMessageEvent, action: str = ""):
        if self._terminated or not self._is_allowed(event.get_sender_id()):
            return
        try:
            endpoint = self._private_binding_endpoint(event)
            text = await self._binding_reply(event, endpoint, self._command_arg(event).split())
        except BindingError as exc:
            text = f"📖 {exc}"
        except Exception as exc:
            logger.error(f"[memory_diary] 日记绑定处理异常（{type(exc).__name__}）")
            text = "📖 处理未完成。请先发 /绑定日记 状态 核对，再请管理员检查日记、密钥和存储权限。"
        yield event.plain_result(text)

    async def _handle_diary_unbind(self, event: AstrMessageEvent, action: str = ""):
        if self._terminated or not self._is_allowed(event.get_sender_id()):
            return
        try:
            endpoint = self._private_binding_endpoint(event)
            args = self._command_arg(event).split()
            if len(args) == 2 and args[0] == "确认":
                old = next((item for item in self._links.matching(endpoint) if item.number == args[1]), None)
                if not old:
                    raise BindingError("没有找到属于当前入口的绑定编号，请发 /绑定日记 状态。")
                try:
                    boundary = self._links.boundary(*await self._raw_conversation(old.peer.origin))
                except Exception:
                    # An unavailable conversation service must never prevent revocation.
                    boundary = {"blocked": True}
                self._links.require_store()
                if self._terminated:
                    return
                link = self._links.disconnect(endpoint, args[1], self._binding_busy, boundary)
                self._forget_link_sessions(link)
                other = link.peer if endpoint == link.primary else link.primary
                await self._binding_notice(other, "📖 这项日记绑定已解除。请用 /绑定日记 状态 核对。")
                text = ("📖 已解绑。共享期间的内容留在原入口，新入口恢复自己原来的日记。"
                        "已有聊天历史和导出副本不会清除，建议在两边用 /reset 开新对话。")
            else:
                text = (self._binding_status(endpoint) +
                        "\n解绑后新入口恢复独立旧本。共享期间的内容和补入的日期留在原入口，"
                        "已发出的内容不会撤回。请核对编号后再确认。")
        except BindingError as exc:
            text = f"📖 {exc}"
        except Exception as exc:
            logger.error(f"[memory_diary] 解绑处理异常（{type(exc).__name__}）")
            text = "📖 请先发 /绑定日记 状态 核对结果，再请管理员检查存储权限。"
        yield event.plain_result(text)

    async def _handle_diary_group_ref(self, event: AstrMessageEvent):
        # The lookup is used to establish a group route. An identical C2C and
        # member ID deliberately has no diary owner until that route is approved.
        if (self._terminated or not self._is_allowed(event.get_sender_id())
                or not self._links.refresh() or not self._addressed_to_me(event)):
            return
        scope = scope_from_event(event)
        endpoint = self._chat_endpoint(event)
        if (not endpoint or endpoint.adapter not in OFFICIAL or not scope.is_group
                or scope.group_id in {"unknown", "legacy-unknown"}):
            yield event.plain_result("📖 仅在 QQ 官方机器人所在的群里查询群标识。")
            return
        self._links.prune()
        refs = self._links.group_lookups
        if len(refs) >= 512:
            yield event.plain_result("📖 查询较多，请稍后再试。")
            return
        ref = secrets.token_hex(6)
        refs[ref] = time.monotonic() + 600, endpoint, scope.group_id
        yield event.plain_result(
            f"📖 群查询编号 {ref}，10 分钟内有效。请管理员私聊机器人发送\n"
            f"/绑定日记 群参数 {ref}\n此编号只能核对群参数，不能授权访问日记。"
        )
