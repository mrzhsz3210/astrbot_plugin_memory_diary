"""Verified connections between existing diary owners and their chat endpoints.

The original sender remains the signing and storage identity. No user-supplied
account names, migration keys or bot credentials can create a connection.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .log import logger

OFFICIAL = frozenset({"qq_official", "qq_official_webhook"})
QQ_ADAPTERS = OFFICIAL | {"aiocqhttp"}
_CODE_CHARS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_LIFETIME = 600
_MAX_PENDING = 512


class BindingError(ValueError):
    """A fixed, user-facing error. Never include submitted text or credentials."""


@dataclass(frozen=True)
class Endpoint:
    adapter: str
    instance: str
    bot: str
    user: str

    def __post_init__(self):
        if (self.adapter not in QQ_ADAPTERS
                or not all(isinstance(v, str) and 0 < len(v) <= 192
                           and v == v.strip() and ":" not in v and v.isprintable()
                           for v in (self.instance, self.bot, self.user))
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.user)
                or (self.adapter == "aiocqhttp" and not self.user.isdecimal())
                or self.bot.lower() in {"unknown_selfid", "qq_official", "unknown", "none", "0"}):
            raise BindingError("无法核实当前平台、机器人和用户身份。")

    @property
    def origin(self):
        return f"{self.instance}:FriendMessage:{self.user}"

    @property
    def label(self):
        platform = "OneBot" if self.adapter == "aiocqhttp" else "QQ 官方"
        return f"{platform}（{self.instance}，用户尾号 …{self.user[-4:]}）"


@dataclass(frozen=True)
class Link:
    number: str
    primary: Endpoint
    peer: Endpoint


@dataclass
class Request:
    primary: Endpoint
    digest: bytes
    expires: float
    peer: Endpoint | None = None
    failures: int = 0


def _digest(code):
    return hashlib.sha256(code.replace("-", "").upper().encode("utf-8")).digest()


def _code():
    return "-".join("".join(secrets.choice(_CODE_CHARS) for _ in range(4)) for _ in range(3))


def _canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class DiaryLinks:
    """One AstrBot instance owns the store. Changes are synchronous, without awaits."""

    def __init__(self, data_dir, key):
        self.path = Path(data_dir) / "diary_links.json"
        self.key = key
        self.links: tuple[Link, ...] = ()
        self.by_user: dict[str, list[Link]] = {}
        self.boundaries = {}
        self.broken = False
        self._stamp = None
        self.pending: list[Request] = []
        self.attempts = {}
        self.previews = {}
        self.group_lookups = {}

    def _tag(self, payload):
        key = self.key()
        if not key:
            raise BindingError("本机签名密钥不可用，已停止绑定操作。")
        return hmac.new(key, b"diary-links-v1\0" + _canonical(payload), hashlib.sha256).hexdigest()

    @staticmethod
    def _index(links):
        index = {}
        numbers = set()
        for link in links:
            a, b = link.primary, link.peer
            if (not re.fullmatch(r"[a-f0-9]{12}", link.number) or link.number in numbers
                    or a.user == b.user or b.user in index
                    or (a.user in index and index[a.user][0].primary != a)):
                raise BindingError("绑定记录冲突，已停止更改。")
            numbers.add(link.number)
            index.setdefault(a.user, []).append(link)
            index[b.user] = [link]
        return index

    def _stat(self):
        stat = self.path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino

    def refresh(self):
        try:
            try:
                stamp = self._stat()
            except FileNotFoundError:
                if self._stamp is None and not self.broken:
                    return True
                raise
            if self._stamp == stamp and not self.broken:
                return True
            document = json.loads(self.path.read_bytes())
            payload = document["payload"]
            if (payload["version"] != 1 or not isinstance(payload["links"], list)
                    or not (self.path.parent / ".diary_key").is_file()
                    or not hmac.compare_digest(document["hmac"], self._tag(payload))):
                raise ValueError
            links = tuple(Link(r["number"], Endpoint(**r["primary"]), Endpoint(**r["peer"]))
                          for r in payload["links"])
            boundaries = payload.get("boundaries", {})
            if not isinstance(boundaries, dict):
                raise ValueError
            self.by_user = self._index(links)
            self.boundaries = boundaries
            self.links, self._stamp, self.broken = links, stamp, False
            self.pending.clear()
            self.previews.clear()
            return True
        except Exception:
            if not self.broken:
                logger.error("[memory_diary] 日记绑定表读取或验签失败，暂停聊天访问，请核对 diary_links.json 和原密钥")
            self.broken = True
            return False

    def _commit(self, links, boundaries):
        index = self._index(links)
        payload = {"version": 1, "links": [asdict(link) for link in links], "boundaries": boundaries}
        data = _canonical({"payload": payload, "hmac": self._tag(payload)})
        with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, prefix=".links-",
                                         delete=False) as temp:
            path = Path(temp.name)
            try:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            except BaseException:
                temp.close()
                path.unlink(missing_ok=True)
                raise
        try:
            if path.read_bytes() != data:
                raise OSError("binding verification failed")
            if (self._stat() if self.path.exists() else None) != self._stamp:
                raise BindingError("绑定表已变化，请重新发起申请。")
            os.replace(path, self.path)
            self.links, self.by_user = tuple(links), index
            self.boundaries = boundaries
            self._stamp = self._stat()
        finally:
            path.unlink(missing_ok=True)

    def matching(self, endpoint):
        return [link for link in self.by_user.get(endpoint.user, ())
                if endpoint in (link.primary, link.peer)]

    @staticmethod
    def _hash(value):
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    def boundary(self, cid, history):
        if not history:
            return None
        return {"cid": self._hash(cid), "count": len(history), "last": self._tag(["last", history[-1]])}

    def has_boundary(self, origin):
        return self._hash(origin) in self.boundaries

    def _with_boundary(self, origin, boundary):
        updated = self.boundaries.copy()
        key = self._hash(origin)
        if boundary is None:
            updated.pop(key, None)
        else:
            updated[key] = boundary
        return updated

    def visible_history(self, origin, cid, history):
        """Never feed a peer's existing conversation into the other diary at a switch."""
        if not self.refresh():
            return []
        mark = self.boundaries.get(self._hash(origin))
        if not mark:
            return history
        if not history:
            self._commit(self.links, self._with_boundary(origin, None))
            return []
        if mark.get("blocked"):
            return []
        if mark["cid"] != self._hash(cid):
            return history
        # AstrBot may have trimmed the beginning. When an edit removed the
        # boundary too, wait for a clear or new chat instead of sharing old data.
        for i in range(min(len(history), mark["count"]) - 1, -1, -1):
            if hmac.compare_digest(self._tag(["last", history[i]]), mark["last"]):
                return history[i + 1:]
        return []

    def owner(self, endpoint):
        if endpoint.user not in self.by_user:
            return endpoint.user
        matches = self.matching(endpoint)
        return matches[0].primary.user if matches else ""

    def require_store(self):
        if not self.refresh():
            raise BindingError("绑定记录暂时无法验证，请管理员核对原密钥和绑定表。")

    def prune(self):
        now = time.monotonic()
        self.pending[:] = [r for r in self.pending if r.expires > now]
        for records in (self.attempts, self.previews, self.group_lookups):
            for k in [k for k, row in records.items() if row[0] <= now]:
                del records[k]

    def _rate(self, endpoint):
        now = time.monotonic()
        until, count = self.attempts.get(endpoint, (now + 60, 0))
        if count >= 10 or (endpoint not in self.attempts and len(self.attempts) >= _MAX_PENDING * 4):
            raise BindingError("操作太频繁，请一分钟后再试。")
        self.attempts[endpoint] = until, count + 1

    def request(self, endpoint):
        return next((r for r in self.pending if endpoint in (r.primary, r.peer)), None)

    def cancel(self, endpoint):
        self.previews.pop(endpoint, None)
        self.pending[:] = [r for r in self.pending if endpoint not in (r.primary, r.peer)]

    def issue(self, primary):
        self._rate(primary)
        if self.owner(primary) != primary.user:
            raise BindingError("当前入口已共用另一本日记，请从原入口发起绑定。")
        if self.request(primary):
            raise BindingError("已有待处理申请。发 /绑定日记 状态 查看，或发 /绑定日记 取消 后重办。")
        if len(self.pending) >= _MAX_PENDING:
            raise BindingError("待处理申请较多，请稍后再试。")
        code = _code()
        self.pending.append(Request(primary, _digest(code), time.monotonic() + _LIFETIME))
        return code

    def claim(self, peer, code, allowed):
        self._rate(peer)
        if peer.user in self.by_user or self.request(peer):
            raise BindingError("当前入口已有绑定或申请，请先查看 /绑定日记 状态。")
        digest = _digest(code)
        req = next((r for r in self.pending if r.peer is None
                    and hmac.compare_digest(r.digest, digest)), None)
        if req is None or not allowed(req.primary.user):
            raise BindingError("绑定码无效、已使用或已过期，请从原入口重新申请。")
        if req.primary.user == peer.user or req.primary.instance == peer.instance:
            raise BindingError("请在另一个机器人入口使用绑定码，不能在同一入口换号。")
        receipt = _code()
        req.peer, req.digest = peer, _digest(receipt)
        return req.primary, receipt

    def confirm(self, primary, receipt, allowed, busy, boundary):
        self._rate(primary)
        req = self.request(primary)
        if not req or req.primary != primary or req.peer is None:
            raise BindingError("没有可确认的申请，请回到发起绑定的原私聊。")
        if not hmac.compare_digest(req.digest, _digest(receipt)):
            req.failures += 1
            if req.failures >= 5:
                self.cancel(primary)
                raise BindingError("回执多次不匹配，申请已作废。")
            raise BindingError("回执不匹配，未绑定。请核对新入口收到的确认指令。")
        peer = req.peer
        if (self.owner(primary) != primary.user or peer.user in self.by_user
                or not allowed(primary.user) or not allowed(peer.user)):
            self.cancel(primary)
            raise BindingError("身份、绑定或白名单已变动，申请已取消。")
        if busy(primary.user, peer.user):
            raise BindingError("日记正在写入，请稍后再确认。")
        link = Link(secrets.token_hex(6), primary, peer)
        self._commit((*self.links, link), self._with_boundary(peer.origin, boundary))
        self.cancel(primary)
        self.cancel(peer)
        return link

    def disconnect(self, endpoint, number, busy, boundary):
        link = next((item for item in self.matching(endpoint) if item.number == number), None)
        if not link:
            raise BindingError("没有找到属于当前入口的绑定编号，请发 /绑定日记 状态。")
        if busy(link.primary.user, link.peer.user):
            raise BindingError("日记正在写入，请稍后再解绑。")
        self._commit(tuple(item for item in self.links if item != link),
                     self._with_boundary(link.peer.origin, boundary))
        self.cancel(link.primary)
        self.cancel(link.peer)
        return link
