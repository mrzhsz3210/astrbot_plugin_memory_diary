"""AstrBot 对话自己的四轴状态。沿用 Maid Pet 的量表、性格公式和每轴五分钟限频。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .mood_style import MoodSnapshot


PET_AXES = ("joy", "anger", "sorrow", "fear")
_RATE_LIMIT = 300


@dataclass(frozen=True)
class Temperament:
    neuroticism: int = 2
    extraversion: int = 2
    agreeableness: int = 2

    @classmethod
    def from_settings(cls, settings: dict) -> Temperament:
        def score(key):
            value = settings.get(key, 2)
            return max(1, min(5, value)) if type(value) is int else 2

        return cls(score("neuroticism"), score("extraversion"), score("agreeableness"))

    def baseline(self, axis: str) -> float:
        if axis == "joy":
            return 4 + 0.5 * (self.extraversion - 3) - 0.25 * (self.neuroticism - 3)
        return 1.0

    def half_life(self, axis: str) -> float:
        return 8.0 if axis == "joy" else 6.0 * (1 + 0.25 * (self.neuroticism - 3))

    def amplitude(self, axis: str) -> float:
        if axis == "joy":
            return 1 + 0.15 * (self.extraversion - 3)
        amplitude = 1 + 0.15 * (self.neuroticism - 3)
        if axis == "anger":
            amplitude *= 1 - 0.1 * (self.agreeableness - 3)
        return amplitude

    def current(self, axis: str, value: float, updated_at: float, now: float) -> float:
        baseline = self.baseline(axis)
        hours = max(0.0, now - updated_at) / 3600
        return round(baseline + (value - baseline) * 0.5 ** (hours / self.half_life(axis)), 2)


def pet_levels_to_snapshot(levels: dict[str, float], temperament: Temperament) -> MoodSnapshot:
    """传入已衰减的 1–10 当前值。自身基线为零强度，满分为一，不再附旧时间戳。"""
    intensities = {}
    for axis in PET_AXES:
        baseline = temperament.baseline(axis)
        strength = (levels.get(axis, baseline) - baseline) / (10.0 - baseline)
        intensities["sadness" if axis == "sorrow" else axis] = max(0.0, min(1.0, strength))
    return MoodSnapshot(**intensities)


def parse_mood_proposal(text: str) -> dict[str, int] | None:
    """只接受单个 JSON 对象。兼容桌宠的 sorrow 及文风契约的 sadness 别名。"""
    if not isinstance(text, str):
        return None
    fenced = re.fullmatch(r"`{3}(?:json)?\s*(\{.*\})\s*`{3}", text.strip(), re.DOTALL | re.IGNORECASE)
    try:
        data = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict) or data.keys() - {*PET_AXES, "sadness", "reason"}:
        return None
    if "sadness" in data:
        if "sorrow" in data:
            return None
        data["sorrow"] = data.pop("sadness")
    increments = {axis: data.get(axis, 0) for axis in PET_AXES}
    if any(type(value) is not int or abs(value) > 3 for value in increments.values()):
        return None
    return increments


class MoodStore:
    """每个日记身份和具体场景分别计分。每根轴有自己的计时起点，原文不落库。"""

    def __init__(self, path: Path):
        self.path = path

    def sources(self, owner: str, scope: str) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with closing(sqlite3.connect(self.path, timeout=1.0)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mood_sources'").fetchone():
                return {}
            return dict(db.execute("SELECT plugin, role FROM mood_sources WHERE owner=? AND scope=?", (owner, scope)))

    def replace_sources(self, owner: str, scope: str, sources: dict[str, str]) -> None:
        if self.sources(owner, scope) == sources:
            return
        with closing(sqlite3.connect(self.path, timeout=2.0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS mood_sources (owner TEXT, scope TEXT, plugin TEXT, role TEXT NOT NULL, "
                "PRIMARY KEY(owner, scope, plugin))"
            )
            db.execute("DELETE FROM mood_sources WHERE owner=? AND scope=?", (owner, scope))
            db.executemany("INSERT INTO mood_sources VALUES (?,?,?,?)",
                           [(owner, scope, plugin, role) for plugin, role in sources.items()])

    def has_turn(self, owner: str, scope: str, turn: str) -> bool:
        if not self.path.is_file():
            return False
        with closing(sqlite3.connect(self.path, timeout=1.0)) as db:
            # 首次建库的事务若因进程退出回滚，SQLite 可能留下一份无表的空库。
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mood_turns'").fetchone():
                return False
            return db.execute(
                "SELECT 1 FROM mood_turns WHERE owner=? AND scope=? AND turn=?", (owner, scope, turn),
            ).fetchone() is not None

    def snapshot(self, owner: str, scope: str, now: float, temperament: Temperament) -> MoodSnapshot | None:
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path, timeout=1.0)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mood_axes'").fetchone():
                return None
            rows = db.execute(
                "SELECT axis, level, applied FROM mood_axes WHERE owner=? AND scope=?", (owner, scope)
            ).fetchall()
        if not rows:
            return None
        levels = {axis: temperament.current(axis, level, applied, now) for axis, level, applied in rows}
        return pet_levels_to_snapshot(levels, temperament)

    def apply(self, owner: str, scope: str, turn: str, increments: dict[str, int],
              now: float, temperament: Temperament, *, weight: float = 1.0) -> None:
        with closing(sqlite3.connect(self.path, timeout=2.0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS mood_axes (owner TEXT, scope TEXT, axis TEXT, "
                "level REAL NOT NULL, applied REAL NOT NULL, PRIMARY KEY(owner, scope, axis))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS mood_turns (owner TEXT, scope TEXT, turn TEXT, "
                "PRIMARY KEY(owner, scope, turn))"
            )
            inserted = db.execute("INSERT OR IGNORE INTO mood_turns VALUES (?,?,?)", (owner, scope, turn))
            if not inserted.rowcount:
                return
            db.execute(
                "DELETE FROM mood_turns WHERE rowid IN (SELECT rowid FROM mood_turns WHERE owner=? AND scope=? "
                "ORDER BY rowid DESC LIMIT -1 OFFSET 64)", (owner, scope),
            )
            for axis in PET_AXES:
                increment = increments.get(axis, 0)
                if not increment:
                    continue
                previous = db.execute(
                    "SELECT level, applied FROM mood_axes WHERE owner=? AND scope=? AND axis=?", (owner, scope, axis),
                ).fetchone()
                if previous and now - previous[1] < _RATE_LIMIT:
                    continue
                level = temperament.current(axis, *previous, now) if previous else temperament.baseline(axis)
                change = max(-3.0, min(3.0, increment * temperament.amplitude(axis)))
                level = round(max(1.0, min(10.0, level + change * weight)), 2)
                db.execute("INSERT OR REPLACE INTO mood_axes VALUES (?,?,?,?,?)", (owner, scope, axis, level, now))
