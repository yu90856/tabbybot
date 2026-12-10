"""Persistent character death log (~/.tabbybot/deaths.jsonl)."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_PATH = Path.home() / ".tabbybot" / "deaths.jsonl"
LOG_DIR = Path.home() / ".tabbybot"
TABBYGUI_OUT = Path("/tmp/tabbygui.out")

log = logging.getLogger(__name__)

_STATUS_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+\s+"
    r"(?P<map>\S+)\s+\((?P<x>-?[\d.]+),(?P<y>-?[\d.]+)\)\s+"
    r"HP\s+(?P<hp>\d+)/(?P<max_hp>\d+)\b"
    r"(?P<rest>.*)$"
)
_TARGET_RE = re.compile(
    r"(?:可攻擊|攻擊冷卻)\s+(?:無目標|(?:(?P<tid>[0-9a-f]{8})\s+)?(?P<tname>.+?)\s+Lv(?P<tlv>\d+))"
)
_COMBAT_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(?P<ms>\d+)\s+\|\s+"
    r"(?P<target>.+?)\s+\|\s+(?P<action>.+?)\s+\|\s+"
    r"(?P<dmg>\S+)\s+\|\s+(?P<mhp>\S+)\s+\|\s+(?P<mine>.+?)\s*$"
)
_GUI_LINE_RE = re.compile(
    r"^(?:(?P<date>\d{4}-\d{2}-\d{2})\s+)?(?P<hms>\d{2}:\d{2}:\d{2})\s+"
    r"(?P<level>INFO|WARNING|ERROR|DEBUG)\s+(?P<msg>.*)$"
)
_TARGET_NAME_RE = re.compile(r"^(?P<name>.*?)(?:\s+Lv(?P<level>\d+))?$")


def default_path() -> Path:
    return DEFAULT_PATH


def now_taipei() -> str:
    return datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(text: str) -> datetime | None:
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text[:26], fmt).replace(tzinfo=TAIPEI)
        except ValueError:
            continue
    return None


def load_entries(path: Path | None = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else DEFAULT_PATH
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return []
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


def _write_entries(rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_text(payload, encoding="utf-8")


def _time_key(entry: dict[str, Any]) -> str:
    return str(entry.get("time") or "").strip()[:19]


def append_death(entry: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_PATH
    row = dict(entry)
    if not row.get("time"):
        row["time"] = now_taipei()
    rows = load_entries(target)
    key = _time_key(row)
    if key and any(_time_key(existing) == key for existing in rows):
        return row
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def update_by_time(time_text: str, fields: dict[str, Any], path: Path | None = None) -> dict[str, Any] | None:
    target = Path(path) if path is not None else DEFAULT_PATH
    key = str(time_text or "").strip()[:19]
    if not key:
        return None
    rows = load_entries(target)
    updated = None
    for row in rows:
        if _time_key(row) == key:
            row.update(fields)
            if row.get("exp_before") is not None and row.get("exp_after") is not None:
                try:
                    row["exp_lost"] = int(row["exp_before"]) - int(row["exp_after"])
                except (TypeError, ValueError):
                    pass
            updated = row
    if updated is None:
        return None
    _write_entries(rows, target)
    return updated


def state_payload(path: Path | None = None) -> dict[str, Any]:
    rows = load_entries(path)
    recent = list(reversed(rows[-20:]))
    return {"count": len(rows), "recent": recent}


def parse_killer_text(text: str | None) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw or raw in {"—", "-", "無目標"}:
        return None
    elite = "精英" in raw
    match = _TARGET_NAME_RE.match(raw)
    name = (match.group("name") if match else raw).strip()
    level = None
    if match and match.group("level"):
        level = int(match.group("level"))
    return {"kind": "mob", "name": name or raw, "level": level, "elite": elite}


def _player_hp(mine: str) -> tuple[int | None, int | None]:
    if "/" not in (mine or ""):
        return None, None
    left, right = mine.split("/", 1)
    try:
        return int(left), int(right)
    except ValueError:
        return None, None


def _debug_log_paths() -> list[Path]:
    files = [LOG_DIR / "debug.log"]
    files.extend(sorted(LOG_DIR.glob("debug.log.*"), key=lambda p: p.name))
    return [p for p in files if p.is_file()]


def _iter_log_lines(paths: list[Path]) -> list[str]:
    lines: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines.extend(text.splitlines())
    return lines


def _collect_from_debug(lines: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (status/combat context rows, death events)."""
    context: list[dict[str, Any]] = []
    deaths: list[dict[str, Any]] = []
    for line in lines:
        status = _STATUS_RE.match(line)
        if status:
            rest = status.group("rest") or ""
            target = _TARGET_RE.search(rest)
            ts = status.group("ts")
            try:
                hp, max_hp = int(status.group("hp")), int(status.group("max_hp"))
            except ValueError:
                hp = max_hp = None
            item = {
                "time": ts,
                "kind": "status",
                "map": status.group("map"),
                "x": int(round(float(status.group("x")))),
                "y": int(round(float(status.group("y")))),
                "hp": hp,
                "max_hp": max_hp,
                "questish": "任務" in rest,
            }
            if target and target.group("tname"):
                item["target"] = parse_killer_text(f"{target.group('tname')} Lv{target.group('tlv')}")
                if target.group("tid"):
                    item["target"]["id"] = target.group("tid")
            context.append(item)
            continue
        combat = _COMBAT_RE.match(line)
        if not combat:
            continue
        hp, max_hp = _player_hp(combat.group("mine"))
        ts = combat.group("ts")
        action = combat.group("action")
        target = parse_killer_text(combat.group("target"))
        context.append({
            "time": ts,
            "kind": "combat",
            "hp": hp,
            "max_hp": max_hp,
            "target": target,
            "action": action,
        })
        if action == "陣亡（不算擊殺）":
            deaths.append({
                "time": ts,
                "killer": target,
                "target": target,
                "hp": 0,
                "max_hp": max_hp,
            })
    return context, deaths


def _gui_deaths(path: Path, dates: list[str]) -> list[str]:
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    default_date = dates[-1] if dates else datetime.now(TAIPEI).strftime("%Y-%m-%d")
    last_date = default_date
    last_hms = "00:00:00"
    found: list[str] = []
    for line in text.splitlines():
        match = _GUI_LINE_RE.match(line.strip())
        if not match:
            continue
        hms = match.group("hms")
        if match.group("date"):
            last_date = match.group("date")
        elif hms < last_hms:
            # File crossed midnight; advance the date if we can.
            try:
                last_date = (datetime.strptime(last_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            except ValueError:
                pass
        last_hms = hms
        if "角色陣亡" in (match.group("msg") or ""):
            found.append(f"{last_date} {hms}")
    return found


def _enrich(death: dict[str, Any], context: list[dict[str, Any]]) -> dict[str, Any]:
    when = _parse_ts(death["time"])
    if when is None:
        return death
    hp_before = None
    max_hp = death.get("max_hp")
    place = None
    target = death.get("target") or death.get("killer")
    quest_mode = False
    for row in context:
        ts = _parse_ts(row.get("time") or "")
        if ts is None or ts >= when:
            continue
        if (when - ts).total_seconds() > 20:
            continue
        if row.get("kind") == "status" and row.get("map") and row["map"] != "維洛鎮":
            place = row
            if row.get("questish"):
                quest_mode = True
        if row.get("hp") is not None and int(row["hp"]) > 0:
            hp_before = int(row["hp"])
            if row.get("max_hp"):
                max_hp = int(row["max_hp"])
        if row.get("target"):
            target = row["target"]
    entry: dict[str, Any] = {
        "time": death["time"],
        "map": place.get("map") if place else None,
        "x": place.get("x") if place else None,
        "y": place.get("y") if place else None,
        "hp_before": hp_before,
        "max_hp": max_hp,
        "killer": target or death.get("killer"),
        "target": target or death.get("killer"),
        "level": None,
        "quest_mode": quest_mode,
        "exp_before": None,
        "exp_after": None,
        "exp_lost": None,
        "source": "backfill",
    }
    return entry


def backfill_from_logs(path: Path | None = None) -> list[dict[str, Any]]:
    """Add past deaths found in debug.log* and /tmp/tabbygui.out. Idempotent by time."""
    target = Path(path) if path is not None else DEFAULT_PATH
    lines = _iter_log_lines(_debug_log_paths())
    context, deaths = _collect_from_debug(lines)
    dates = sorted({(row.get("time") or "")[:10] for row in context if (row.get("time") or "")[:10]})
    existing = {_time_key(row) for row in load_entries(target)}
    by_time: dict[str, dict[str, Any]] = {}
    for death in deaths:
        by_time[_time_key(death)] = death
    for stamp in _gui_deaths(TABBYGUI_OUT, dates):
        key = stamp[:19]
        by_time.setdefault(key, {"time": key})
    added: list[dict[str, Any]] = []
    for key in sorted(by_time):
        if key in existing:
            continue
        entry = _enrich(by_time[key], context)
        append_death(entry, target)
        added.append(entry)
        existing.add(key)
    if added:
        log.info("從舊紀錄補了 %s 筆死亡", len(added))
    return added
