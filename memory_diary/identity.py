"""Keep platform addresses separate from canonical diary owners and group scopes."""
from __future__ import annotations

import re

from .binding import OFFICIAL, Endpoint
from .common import split_diary_identity
from .scope import memory_scope, scope_from_event


class IdentityMixin:
    def _chat_endpoint(self, event):
        """Use transport metadata, never nicknames, text or administrator claims."""
        try:
            origin = str(event.unified_msg_origin).split(":", 2)
            adapter = str(event.get_platform_name())
            instance = str(event.get_platform_id())
            bot = str(event.get_self_id() or "")
            user = str(event.get_sender_id() or "")
            if len(origin) != 3 or origin[0] != instance or not user or user == bot:
                return None
            if event.get_group_id():
                if origin[1] != "GroupMessage":
                    return None
            elif origin[1:] != ["FriendMessage", user]:
                return None
            if adapter in OFFICIAL:
                # In C2C the framework reports unknown_selfid and in groups an @ ID.
                # The QQ app ID is stable across those two message types.
                platform = getattr(getattr(event, "bot", None), "platform", None)
                if not getattr(platform, "appid", None):
                    lookup = getattr(self.context, "get_platform_inst", None)
                    platform = lookup(instance) if callable(lookup) else None
                bot = str(getattr(platform, "appid", "") or "")
                raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
                if raw is not None and getattr(raw, "guild_id", None):
                    return None
            return Endpoint(adapter, instance, bot, user)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return None

    def _group_link(self, endpoint, group):
        """An administrator must verify this particular QQ group AND member."""
        if endpoint.adapter not in OFFICIAL:
            return None
        rules = str(self.config.get("qq_linked_groups", "") or "")
        matches = set()
        for rule in rules.split(";"):
            left, sep, old_group = rule.strip().partition("=")
            fields = left.split("/")
            if (not sep or len(fields) != 3 or fields[1:] != [group, endpoint.user]
                    or not re.fullmatch(r"[0-9]{1,32}", old_group)):
                continue
            for link in self._links.links:
                if (link.number == fields[0] and link.primary.adapter == "aiocqhttp"
                        and link.peer.adapter == endpoint.adapter
                        and link.peer.instance == endpoint.instance
                        and link.peer.bot == endpoint.bot):
                    matches.add((link, old_group))
        if len(matches) != 1:
            return None
        return next(iter(matches))

    def _event_address(self, event):
        """Return (base owner, scope). Empty owner is a hard denial at every entry."""
        scope = scope_from_event(event)
        raw = str(event.get_sender_id() or "")
        if (not raw or "::p::" in raw or (scope.is_group and not event.get_group_id())
                or not self._links.refresh()
                or not self._is_allowed(raw)):
            return "", scope
        if raw not in self._links.by_user and not (
            scope.is_group and self._links.links and self.config.get("qq_linked_groups")
        ):
            return raw, scope
        endpoint = self._chat_endpoint(event)
        if scope.is_group and endpoint and endpoint.adapter in OFFICIAL:
            route = self._group_link(endpoint, scope.group_id)
            if route:
                link, group = route
                if self._is_allowed(link.peer.user) and self._is_allowed(link.primary.user):
                    return link.primary.user, memory_scope("group", group)
                return "", scope
            # A group member ID is not proof of a private OpenID, even if text matches.
            return ("" if raw in self._links.by_user else raw), scope
        if raw not in self._links.by_user:
            return raw, scope
        owner = self._links.owner(endpoint) if endpoint else ""
        return (owner if owner and self._is_allowed(owner) else ""), scope

    def _event_owner(self, event):
        return self._event_address(event)[0]

    def _event_scope(self, event):
        return self._event_address(event)[1]

    def _binding_stamp(self, event):
        """Only the current transport, scope and set of link IDs can resume a turn."""
        raw = str(event.get_sender_id() or "")
        origin = str(event.unified_msg_origin)
        owner, scope = self._event_address(event)
        if not owner or self._terminated:
            return None
        records = tuple(link.number for link in self._links.by_user.get(owner, ()))
        return origin, raw, owner, scope, records

    def _binding_guard(self, event):
        """Capture the authorization before waiting for a reply or an activity."""
        stamp = self._binding_stamp(event)

        def current(reply=None):
            ev = reply if reply is not None else event
            return stamp is not None and self._binding_stamp(ev) == stamp
        return current

    def _binding_busy(self, *users):
        return any(split_diary_identity(owner)[0] in users
                   for owner in (*self._writing, *self._image_task_owners.values()))

    def _forget_link_sessions(self, link):
        """Drop stale one-shot injection, scheduler and interaction state only."""
        users = {link.primary.user, link.peer.user}
        for rule in str(self.config.get("qq_linked_groups", "") or "").split(";"):
            fields = rule.strip().partition("=")[0].split("/")
            if len(fields) == 3 and fields[0] == link.number:
                users.add(fields[2])
        for endpoint in (link.primary, link.peer):
            self._auto_users.pop(endpoint.user, None)
            self._reset_pending.discard(endpoint.origin)
            self._last_context_used.pop(endpoint.origin, None)
            getattr(self, "_companion_sender_scopes", {}).pop(endpoint.user, None)
            getattr(self, "_companion_endpoints", {}).pop((endpoint.user, endpoint.origin), None)
        for state in (self._injected_cid, self._injected_entries, self._pending_inject,
                      self._watch_state, self._inject_confirm):
            for key in tuple(state):
                if key in (link.primary.origin, link.peer.origin) or (
                    ":GroupMessage:" in key and key.rsplit("::", 1)[-1] in users
                ):
                    state.pop(key, None)
        self._save_auto_users()

    def _auto_link_stamp(self, event, owner):
        if owner not in self._links.by_user:
            return {}
        endpoint = self._chat_endpoint(event)
        if endpoint:
            for link in self._links.matching(endpoint):
                if link.primary.user == owner:
                    return {"diary_link": link.number}
        return None

    def _valid_auto_route(self, owner, rec):
        if not self._links.refresh() or not self._is_allowed(owner):
            return False
        routes = self._links.by_user.get(owner, ())
        number = rec.get("diary_link")
        if not number:
            return not routes
        for link in routes:
            if link.number != number or link.primary.user != owner:
                continue
            for endpoint in (link.primary, link.peer):
                if rec.get("umo") != endpoint.origin or not self._is_allowed(endpoint.user):
                    continue
                lookup = getattr(self.context, "get_platform_inst", None)
                if callable(lookup):
                    platform = lookup(endpoint.instance)
                    if not platform or platform.meta().name != endpoint.adapter:
                        return False
                    if endpoint.adapter in OFFICIAL and str(getattr(platform, "appid", "")) != endpoint.bot:
                        return False
                return True
        return False
