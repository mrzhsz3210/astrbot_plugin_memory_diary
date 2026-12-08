# -*- coding: utf-8 -*-
"""待吸收外部素材：签名队列、保留期与严格处理决定。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import zipfile
from datetime import datetime, timedelta

from .errors import DiaryTamperedError
from .log import logger
from .scope import parse_scope
from .token_estimator import estimate_text


class ExternalMaterialMixin:
    MATERIALS_ENTRY = "external_materials.json"
    MATERIALS_SIG_ENTRY = "sigs/external_materials.json.sig"
    MATERIAL_PENDING_MAX = 100
    MATERIAL_BATCH_MAX = 8
    MATERIAL_BATCH_TOKENS = 2000
    MATERIAL_SINGLE_MAX_TOKENS = 2600
    MATERIAL_STATUSES = ("pending", "absorbed", "deferred", "discarded", "expired")
    ACTIVITY_EVENT_ID_RE = re.compile(r"[!-~]{1,160}")
    ACTIVITY_PARTICIPANTS = {"user": "用户", "assistant": "角色", "together": "用户与角色共同", "unknown": "未确认"}
    ACTIVITY_OUTCOMES = {"reported": "仅有来源报告", "requested": "已请求", "accepted": "已受理",
                         "completed": "已完成", "failed": "失败", "cancelled": "已取消"}

    @staticmethod
    def material_receipt(item, status):
        if item is None:
            return {"ok": False, "status": status}
        return {
            "ok": True, "queued": item["status"] in ("pending", "deferred"),
            "status": item["status"], "id": item["id"],
            "replayed": status in ("replayed", "tombstone"),
        }

    @staticmethod
    def _materials_empty() -> dict:
        return {"version": 1, "items": []}

    @classmethod
    def _normalize_materials(cls, data) -> dict:
        out = cls._materials_empty()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return out
        seen = set()
        for rec in data["items"]:
            if not isinstance(rec, dict):
                continue
            source = str(rec.get("source") or "")[:32]
            ext_id = str(rec.get("ext_id") or "")[:64]
            material_id = str(rec.get("id") or "") or hashlib.sha256(
                (source + "\0" + ext_id).encode("utf-8")
            ).hexdigest()
            if not source or not ext_id or material_id in seen:
                continue
            status = str(rec.get("status") or "pending")
            if status not in cls.MATERIAL_STATUSES:
                status = "pending"
            item = {
                "id": material_id,
                "source": source,
                "ext_id": ext_id,
                "scope": parse_scope(rec.get("scope") or "private").value,
                "text": str(rec.get("text") or "") if status != "expired" else "",
                "submitted_at": str(rec.get("submitted_at") or "")[:30],
                "status": status,
                "status_at": str(rec.get("status_at") or "")[:30],
                "reason": str(rec.get("reason") or "")[:200],
                "absorbed_entry": str(rec.get("absorbed_entry") or "")[:40] or None,
            }
            activity = rec.get("activity")
            fields = ("provider", "event_id", "kind", "participants", "outcome", "occurred_at")
            if (isinstance(activity, dict) and all(isinstance(activity.get(f), str) for f in fields)
                    and activity["participants"] in cls.ACTIVITY_PARTICIPANTS
                    and activity["outcome"] in cls.ACTIVITY_OUTCOMES):
                item["activity"] = {field: activity[field] for field in fields}
            out["items"].append(item)
            seen.add(material_id)
        return out

    def _materials_sig(self, sender_id: str, raw: bytes) -> str:
        key = self._user_sign_key(sender_id)
        if not self._is_allowed(sender_id) or key is None:
            return ""
        return hmac.new(
            key,
            sender_id.encode() + b"\n" + self.MATERIALS_ENTRY.encode() + b"\n" + raw,
            hashlib.sha256,
        ).hexdigest()

    def load_external_materials(self, sender_id: str):
        empty = self._materials_empty()
        if not self._is_allowed(sender_id):
            return empty, "denied"
        path = self._diary_path(sender_id)
        if not path.exists():
            return empty, "missing"
        try:
            with self._diary_zip(path) as z:
                names = set(z.namelist())
                if self.MATERIALS_ENTRY not in names:
                    return empty, "missing"
                raw = z.read(self.MATERIALS_ENTRY)
                actual = z.read(self.MATERIALS_SIG_ENTRY).decode().strip() if self.MATERIALS_SIG_ENTRY in names else ""
        except Exception as exc:
            logger.warning(f"[memory_diary] 读取外部素材队列失败: {exc}")
            return empty, "tampered"
        expected = self._materials_sig(sender_id, raw)
        if not expected or not hmac.compare_digest(expected, actual):
            return empty, "tampered"
        try:
            return self._normalize_materials(json.loads(raw.decode("utf-8"))), "ok"
        except Exception:
            return empty, "tampered"

    def _write_external_materials(self, sender_id: str, data: dict) -> bool:
        if not self._is_allowed(sender_id):
            return False
        path = self._diary_path(sender_id)
        try:
            entries = {}
            if path.exists():
                with self._diary_zip(path) as z:
                    entries = {name: z.read(name) for name in z.namelist()}
                raw = entries.get(self.MATERIALS_ENTRY)
                if raw is not None:
                    actual = entries.get(self.MATERIALS_SIG_ENTRY, b"").decode("utf-8", "ignore").strip()
                    expected = self._materials_sig(sender_id, raw)
                    if not expected or not hmac.compare_digest(expected, actual):
                        raise DiaryTamperedError("外部素材队列")
            normalized = self._normalize_materials(data)
            raw = json.dumps(normalized, ensure_ascii=False, indent=2).encode("utf-8")
            signature = self._materials_sig(sender_id, raw)
            if not signature:
                return False
            entries[self.MATERIALS_ENTRY] = raw
            entries[self.MATERIALS_SIG_ENTRY] = signature.encode()
            if self.README_ZIP_ENTRY not in entries:
                entries[self.README_ZIP_ENTRY] = self._readme_text(sender_id, "").encode("utf-8")
            self._write_zip_atomic(path, entries)
            return True
        except Exception as exc:
            logger.warning(f"[memory_diary] 外部素材队列写入失败，保留上一版本: {exc}")
            return False

    def enqueue_external_material(
        self, sender_id: str, source: str, ext_id: str, text: str, scope: str = "private",
        *, activity: dict | None = None,
    ):
        data, status = self.load_external_materials(sender_id)
        if status not in ("ok", "missing"):
            return None, status
        material_id = hashlib.sha256((source + "\0" + ext_id).encode()).hexdigest()
        for item in data["items"]:
            if item["id"] == material_id:
                previous = item.get("activity") or {}
                if (not activity or activity["kind"] != "room_summary"
                        or previous.get("kind") != "room_summary" or item["text"] == text
                        or item["status"] not in ("pending", "deferred")):
                    return dict(item), "replayed"
                # 陪伴宿主在一个房间轮次内复用 memory_id，定期补充同一则摘要。
                if datetime.fromisoformat(activity["occurred_at"]) < datetime.fromisoformat(previous["occurred_at"]):
                    return dict(item), "replayed"
                if self._material_cost(text, activity) > self.MATERIAL_SINGLE_MAX_TOKENS:
                    return None, "too_large"
                now = self._now().strftime("%Y-%m-%dT%H:%M:%S")
                item.update(text=text, activity=activity, status="pending", reason="",
                            submitted_at=now, status_at=now)
                if not self._write_external_materials(sender_id, data):
                    return None, "write_failed"
                return dict(item), "updated"
        tombstone, tomb_status = self.has_tombstone(sender_id, source, ext_id)
        if tomb_status == "tampered":
            return None, "tampered"
        if tombstone is not None:
            return {
                "id": material_id,
                "status": "discarded",
                "reason": "所属日记已删除",
                "absorbed_entry": None,
            }, "tombstone"
        if self._material_cost(text, activity) > self.MATERIAL_SINGLE_MAX_TOKENS:
            return None, "too_large"
        active = [item for item in data["items"] if item["status"] in ("pending", "deferred")]
        if len(active) >= self.MATERIAL_PENDING_MAX:
            return None, "full"
        now = self._now().strftime("%Y-%m-%dT%H:%M:%S")
        item = {
            "id": material_id,
            "source": source,
            "ext_id": ext_id,
            "scope": parse_scope(scope).value,
            "text": text,
            "submitted_at": now,
            "status": "pending",
            "status_at": now,
            "reason": "",
            "absorbed_entry": None,
        }
        if activity is not None:
            item["activity"] = activity
        data["items"].append(item)
        return (dict(item), "queued") if self._write_external_materials(sender_id, data) else (None, "write_failed")

    def enqueue_activity_material(
        self, owner, provider, event_id, summary, scope, *, kind="activity",
        participants="unknown", outcome="reported", occurred_at=None,
    ):
        """将有归属的活动交给既有签名队列。重投沿用原记录及删除墓碑。"""
        if (not isinstance(provider, str) or not 1 <= len(provider) <= 128
                or not isinstance(event_id, str) or not self.ACTIVITY_EVENT_ID_RE.fullmatch(event_id)
                or not isinstance(summary, str) or not summary.strip()
                or not isinstance(participants, str) or participants not in self.ACTIVITY_PARTICIPANTS
                or not isinstance(outcome, str) or outcome not in self.ACTIVITY_OUTCOMES):
            return None, "invalid_activity"
        if len(summary.encode("utf-8")) > self.EXTERNAL_NOTE_MAX_BYTES:
            return None, "too_large"
        if occurred_at is None:
            when = self._now()
            if when.tzinfo is None:
                when = when.astimezone()
        else:
            try:
                if not isinstance(occurred_at, str) or len(occurred_at) > 40:
                    return None, "invalid_activity"
                when = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    return None, "invalid_activity"
            except ValueError:
                return None, "invalid_activity"
        activity = {"provider": provider, "event_id": event_id, "kind": kind,
                    "participants": participants, "outcome": outcome,
                    "occurred_at": when.isoformat()}
        # 旧版的来源和幂等键有固定长度，保留完整显示名和原始事件编号供回源。
        source = provider if re.fullmatch(r"[a-z0-9_-]{1,32}", provider) else (
            "plugin-" + hashlib.sha256(provider.encode()).hexdigest()[:24]
        )
        key = hashlib.sha256(json.dumps([provider, scope, event_id]).encode()).hexdigest()
        return self.enqueue_external_material(owner, source, key, summary.strip(), scope, activity=activity)

    @classmethod
    def format_write_material(cls, item):
        lines = [f"material_id: {item['id']}", f"source: {item['source']}"]
        activity = item.get("activity")
        if activity:
            lines.append(cls._activity_context(activity))
        lines.append("素材原文：\n" + item["text"])
        return "\n".join(lines)

    @classmethod
    def _activity_context(cls, activity):
        return "活动记录：" + json.dumps({
            "来源": activity["provider"], "发生时间": activity["occurred_at"],
            "记录类型": activity["kind"], "参与方": cls.ACTIVITY_PARTICIPANTS[activity["participants"]],
            "结果": cls.ACTIVITY_OUTCOMES[activity["outcome"]],
        }, ensure_ascii=False)

    @classmethod
    def _material_cost(cls, text, activity):
        cost = estimate_text(text) + 30
        return cost + estimate_text(cls._activity_context(activity)) if activity else cost

    def expire_external_materials(self, sender_id: str) -> int:
        try:
            days = int(self.config.get("external_material_retention_days", 30))
        except (TypeError, ValueError):
            days = 30
        if days < 0:
            days = 30
        if days == 0:
            return 0
        data, status = self.load_external_materials(sender_id)
        if status not in ("ok", "missing"):
            return 0
        cutoff = self._now() - timedelta(days=days)
        changed = 0
        now = self._now().strftime("%Y-%m-%dT%H:%M:%S")
        for item in data["items"]:
            if item["status"] not in ("pending", "deferred"):
                continue
            try:
                submitted = datetime.fromisoformat(item["submitted_at"])
                if submitted.tzinfo is not None:
                    submitted = submitted.replace(tzinfo=None)
                now_naive = self._now().replace(tzinfo=None)
                expired = submitted <= now_naive - timedelta(days=days)
            except (TypeError, ValueError):
                expired = False
            if expired:
                item.update(status="expired", status_at=now, reason="超过保留期", text="")
                changed += 1
        if changed and not self._write_external_materials(sender_id, data):
            return 0
        return changed

    def external_material_batch(self, sender_id: str, scope: str) -> list:
        self.expire_external_materials(sender_id)
        data, status = self.load_external_materials(sender_id)
        if status != "ok":
            return []
        wanted = parse_scope(scope).value
        batch = []
        used = 0
        for item in data["items"]:
            if item["scope"] != wanted or item["status"] not in ("pending", "deferred"):
                continue
            cost = self._material_cost(item["text"], item.get("activity"))
            if cost > self.MATERIAL_SINGLE_MAX_TOKENS:
                logger.warning(
                    f"[memory_diary] 外部素材 {item['id']} 单条估算 {cost} token，"
                    f"超过可处理上限 {self.MATERIAL_SINGLE_MAX_TOKENS}，请管理员拆分或明确丢弃"
                )
                continue
            if not batch and cost > self.MATERIAL_BATCH_TOKENS:
                batch.append(item)
                break
            if batch and (
                len(batch) >= self.MATERIAL_BATCH_MAX
                or used + cost > self.MATERIAL_BATCH_TOKENS
            ):
                break
            batch.append(item)
            used += cost
        return batch

    @staticmethod
    def parse_material_decisions(text: str):
        raw = str(text or "")
        match = re.search(r"<material_decisions>\s*(.*?)\s*</material_decisions\s*>", raw, re.I | re.S)
        if not match:
            return raw, {}
        clean = (raw[:match.start()] + raw[match.end():]).strip()
        try:
            payload = json.loads(match.group(1))
            records = payload.get("decisions") if isinstance(payload, dict) else payload
            if not isinstance(records, list):
                return clean, {}
            decisions = {}
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                material_id = str(rec.get("material_id") or "")
                action = str(rec.get("action") or "")
                if material_id and action in ("absorb", "defer", "discard"):
                    reason = str(rec.get("reason") or "").strip()[:200]
                    if action != "discard" or reason:
                        decisions[material_id] = {"action": action, "reason": reason}
            return clean, decisions
        except Exception:
            return clean, {}

    @staticmethod
    def apply_material_decisions(data: dict, batch: list, decisions: dict, entry: str, now: str) -> dict:
        by_id = {item["id"]: item for item in data.get("items", [])}
        for queued in batch:
            decision = decisions.get(queued["id"])
            if decision is None:
                continue
            item = by_id.get(queued["id"])
            if item is None or item["status"] not in ("pending", "deferred"):
                continue
            action = decision["action"]
            item["status"] = {"absorb": "absorbed", "defer": "deferred", "discard": "discarded"}[action]
            item["status_at"] = now
            item["reason"] = decision.get("reason", "")
            item["absorbed_entry"] = entry if action == "absorb" else None
        return data

    def set_external_material_status(self, sender_id: str, material_id: str, action: str) -> bool:
        if action not in ("retry", "discard"):
            return False
        data, status = self.load_external_materials(sender_id)
        if status != "ok":
            return False
        for item in data["items"]:
            if item["id"] == material_id and item["status"] in ("deferred", "pending", "discarded"):
                if action == "retry" and item["status"] == "discarded":
                    return False
                item["status"] = "pending" if action == "retry" else "discarded"
                item["status_at"] = self._now().strftime("%Y-%m-%dT%H:%M:%S")
                item["reason"] = "管理员重试" if action == "retry" else "管理员明确丢弃"
                return self._write_external_materials(sender_id, data)
        return False
