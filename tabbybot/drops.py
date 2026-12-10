"""Persistent drop log (~/.tabbybot/drops.jsonl). Read-only: only records what the server tells us."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_PATH = Path.home() / ".tabbybot" / "drops.jsonl"
RAW_PATH = Path.home() / ".tabbybot" / "drops_raw.log"
log = logging.getLogger(__name__)

_lock = threading.Lock()
_raw_counts: dict[str, int] = {}
_SKIP_TYPES = {"snapshot", "hit", "pong", "attack_ready", "chat", "scoped_chat", "chat_ack", "welcome", "login_queue"}


def now_taipei() -> str:
    return datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def raw_note(tag: str, obj: Any, limit: int = 4) -> None:
    """Keep the first few raw samples per tag so the real packet shape can be inspected later."""
    n = _raw_counts.get(tag, 0)
    if n >= limit:
        return
    _raw_counts[tag] = n + 1
    try:
        text = json.dumps(obj, ensure_ascii=False, default=str)[:3000]
        with _lock, RAW_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{now_taipei()} [{tag}] {text}\n")
    except Exception:
        pass


def observe_packet(packet: dict[str, Any]) -> None:
    kind = str(packet.get("type"))
    if kind == "economy":
        for key in ("staminaPotions", "treasureStones", "atonementStones", "bossTickets", "townStones"):
            if key in packet:
                ECONOMY[key] = packet[key]
    if kind not in _SKIP_TYPES and kind != "economy":
        raw_note("packet:" + kind, packet, 6)
    elif kind == "economy":
        raw_note("economy", {k: v for k, v in packet.items() if k != "systemExperience"}, 3)
    rewards = packet.get("rewards")
    if isinstance(rewards, list) and rewards:
        raw_note("rewards", rewards, 12)


# ---- storage ------------------------------------------------------------------
def load_entries(path: Path | None = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else DEFAULT_PATH
    rows: list[dict[str, Any]] = []
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def append_drop(entry: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_PATH
    row = dict(entry)
    row.setdefault("time", now_taipei())
    target.parent.mkdir(parents=True, exist_ok=True)
    with _lock, target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


# Session-wide counters pushed by the server ("economy" packets), kept for count-diff drops.
ECONOMY: dict[str, Any] = {}
COUNTER_LABELS = {
    "staminaPotions": "體力藥水",
    "treasureStones": "寶藏石",
    "atonementStones": "贖罪石",
    "bossTickets": "遺跡入場券",
    "townStones": "回城石",
    "healthPotions": "生命藥水",
    "gold": "金幣",
}


def _economy_counters(self_state: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for key in ("staminaPotions", "treasureStones", "atonementStones", "bossTickets", "townStones"):
        val = ECONOMY.get(key)
        if isinstance(val, list):
            val = len(val)
        if isinstance(val, (int, float)):
            out[key] = int(val)
    for key in ("healthPotions", "gold"):
        val = (self_state or {}).get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = int(val)
    return out


def _equipment_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        if isinstance(payload.get("equipment"), dict):
            payload = payload["equipment"]
        items = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(items, list):
            return [i for i in items if isinstance(i, dict)]
    return []


def _pct(text: Any) -> float | None:
    try:
        return float(str(text).rstrip("%"))
    except (TypeError, ValueError):
        return None


class DropTracker:
    """Detects drops by diffing the bag (GET /equipment, same read the character panel already does)
    and the economy counters between refreshes, then attributes them to the kills in that window."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_PATH
        self._known_ids: set[str] | None = None
        self._counters: dict[str, int] | None = None
        self._last_t0 = 0.0
        self._last_kill_total = 0
        self._ctl_id: int | None = None
        self.session_kills = 0
        self.session_kills_zero = 0
        self._lock = threading.Lock()

    def observe(self, equipment: Any, stats: list[dict[str, Any]] | None, controller: Any, t0: float) -> list[dict[str, Any]]:
        items = _equipment_items(equipment)
        if not items and self._known_ids is None:
            return []
        stat_map = {r.get("key"): r.get("value") for r in (stats or []) if isinstance(r, dict)}
        fatigue_text = stat_map.get("stamina")
        fatigue = _pct(fatigue_text)
        level = None
        try:
            level = int(float(str(stat_map.get("level"))))
        except (TypeError, ValueError):
            pass
        self_state = getattr(controller, "self_state", None) or {} if controller is not None else {}
        counters = _economy_counters(self_state)
        ids = {str(i.get("playerItemId", i.get("itemId", i.get("id")))) for i in items}
        recorded: list[dict[str, Any]] = []
        with self._lock:
            ctl = id(controller) if controller is not None else None
            kills = list(getattr(controller, "recent_kills", []) or []) if controller is not None else []
            kill_total = int(getattr(controller, "kill_serial", 0) or 0) if controller is not None else 0
            if self._ctl_id != ctl:  # new controller (restart/relogin): re-baseline the kill counter
                self._ctl_id = ctl
                self._last_kill_total = kill_total
            new_kills = max(0, kill_total - self._last_kill_total)
            self._last_kill_total = kill_total
            self.session_kills += new_kills
            if fatigue is not None and fatigue <= 0.0:
                self.session_kills_zero += new_kills
            first = self._known_ids is None
            if first:
                self._known_ids = set(ids)
                self._counters = dict(counters)
                self._last_t0 = t0
                return []
            window = [k for k in kills if k.get("t", 0) >= self._last_t0 - 3.0]
            self._last_t0 = t0
            where = {}
            if controller is not None:
                pos = getattr(controller, "position", None)
                if pos is not None:
                    where = {"map_id": getattr(pos, "map_id", None), "x": int(round(getattr(pos, "x", 0))), "y": int(round(getattr(pos, "y", 0)))}
            killer = window[-1] if window else None
            base = {
                "map": (killer or {}).get("map") or _map_name(where.get("map_id")),
                "x": (killer or {}).get("x", where.get("x")),
                "y": (killer or {}).get("y", where.get("y")),
                "monster_name": (killer or {}).get("name"),
                "monster_level": (killer or {}).get("level"),
                "monster_id": (killer or {}).get("id"),
                "kills_in_window": len(window),
                "attribution": "none" if not window else ("single" if len(window) == 1 else "ambiguous"),
                "fatigue": fatigue_text,
                "fatigue_zero": bool(fatigue is not None and fatigue <= 0.0),
                "level": level,
            }
            for item in items:
                pid = str(item.get("playerItemId", item.get("itemId", item.get("id"))))
                if pid in self._known_ids:
                    continue
                self._known_ids.add(pid)
                row = dict(base)
                row.update({
                    "time": now_taipei(),
                    "source": "bag",
                    "item_id": pid,
                    "item_code": item.get("itemCode"),
                    "item_name": _zh_name(item),
                    "item_name_en": item.get("itemName"),
                    "item_type": item.get("slotType"),
                    "rarity": item.get("rarity") or item.get("qualityCode"),
                    "item_level": item.get("equipmentLevel"),
                    "score_percent": item.get("scorePercent"),
                    "drop_source": item.get("dropSource"),
                    "quantity": item.get("quantity", 1),
                })
                recorded.append(append_drop(row, self.path))
            for key, now_val in counters.items():
                before = (self._counters or {}).get(key)
                if before is not None and now_val > before:
                    row = dict(base)
                    row.update({
                        "time": now_taipei(),
                        "source": "counter",
                        "item_id": None,
                        "item_code": key,
                        "item_name": COUNTER_LABELS.get(key, key),
                        "item_type": "COUNTER",
                        "rarity": None,
                        "quantity": now_val - before,
                    })
                    recorded.append(append_drop(row, self.path))
            self._counters = dict(counters)
        for row in recorded:
            log.info("掉落：%s ×%s（%s，疲勞剩餘 %s，來自 %s）", row.get("item_name"), row.get("quantity"),
                     row.get("item_type"), row.get("fatigue"), row.get("monster_name") or "不明")
        return recorded

    def state_payload(self) -> dict[str, Any]:
        rows = load_entries(self.path)
        zero = [r for r in rows if r.get("fatigue_zero")]
        return {
            "count": len(rows),
            "count_at_zero_fatigue": len(zero),
            "equipment_count": sum(1 for r in rows if r.get("source") == "bag"),
            "equipment_at_zero_fatigue": sum(1 for r in zero if r.get("source") == "bag"),
            "session_kills": self.session_kills,
            "session_kills_at_zero_fatigue": self.session_kills_zero,
            "recent": list(reversed(rows[-20:])),
        }


def _map_name(map_id: Any) -> str | None:
    try:
        from tabbybot.constants import MAP_NAMES
        return MAP_NAMES.get(int(map_id)) if map_id is not None else None
    except Exception:
        return None


def _zh_name(item: dict[str, Any]) -> str:
    try:
        from tabbybot.character import bag_item
        name = bag_item(item).get("name")
        if name:
            return str(name)
    except Exception:
        pass
    return str(item.get("itemName") or item.get("itemCode") or "?")
