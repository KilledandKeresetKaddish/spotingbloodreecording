"""HTTP API and the web page.

Run with:  uvicorn app.main:create_app --factory
The database path comes from HEALTH_DB (default: data/health.db).
There is no login here on purpose: put the app behind Caddy (basic auth) and
never publish the port directly.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import cycles, desk
from .db import connect, migrate
from .seed import DEFAULT_SETTINGS, seed

APP_VERSION = "0.4.3"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DAY = timedelta(days=1)

SINGLE_KINDS = {"switch", "toggle", "level", "number", "text"}  # at most one entry per day
CUSTOM_KINDS = ("toggle", "level", "count", "number", "result", "medication", "text")
UNHIDEABLE_ROLES = {"period", "flow"}
UNDELETABLE_ROLES = {"period", "flow", "lh"}  # the cycle rules depend on these
MAX_STRIP_ITEMS = 2
MAX_RANGE_DAYS = 400
MAX_FUTURE_DAYS = 800
LEVEL_MAX = 9.9
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$", re.ASCII)
RID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
UNDO_TIME = timedelta(minutes=10)  # how long a deleted entry can be put back
DESK_KEY_DAYS = 30  # how long seen button presses, X-Rid values and replaced reminder settings are remembered
EXPORT_FORMAT = "health-log"
EXPORT_VERSION = 1

# key: (min, max, integer?)
SETTING_RULES: dict[str, tuple[float, float, bool]] = {
    "typical_period_length": (1, 15, True),
    "typical_cycle_length": (15, 90, True),
    "ovulation_offset_days": (7, 20, True),
    "lh_positive_threshold": (0.1, 500, False),
    "cup_ml": (10, 3000, True),
    "new_cycle_gap_days": (1, 30, True),
    "prediction_cycles": (1, 24, True),
    "outlier_cycle_days": (35, 180, True),
    "water_remind": (0, 1, True),
    "water_every": (30, 720, True),    # minutes after the last cup
    "water_from": (0, 1439, True),     # minutes after midnight
    "water_to": (0, 1439, True),
    "water_goal": (0, 99, True),       # cups a day; 0 = no end
    "onboarded": (0, 1, True),
}
WATER_CLOCK = ("water_remind", "water_every", "water_from", "water_to")  # changing one starts the count again


# ---------------------------------------------------------------- helpers

def bad(message: str, status: int = 400):
    raise HTTPException(status_code=status, detail=message)


def parse_date(value: Any, name: str = "date") -> date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        bad(f"{name} 需要 YYYY-MM-DD 格式", 422)
    try:
        return date.fromisoformat(value)
    except ValueError:
        bad(f"{name} 不是有效的日期", 422)


def resolve_today(value: str | None) -> date:
    """The browser sends its own local date, so travel across time zones just works."""
    return parse_date(value, "today") if value else date.today()


def utc_now() -> datetime:
    """The server's clock, for reminders. Tests put a fixed one here."""
    return datetime.now(timezone.utc)


def utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_settings(conn: sqlite3.Connection) -> dict[str, int | float]:
    raw = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
    out: dict[str, int | float] = {}
    for key, (_lo, _hi, is_int) in SETTING_RULES.items():
        try:
            number = float(raw.get(key, DEFAULT_SETTINGS[key]))
        except ValueError:
            number = float(DEFAULT_SETTINGS[key])
        out[key] = int(number) if is_int else number
    return out


def rules_from(settings: dict) -> cycles.Rules:
    return cycles.Rules(
        typical_cycle=settings["typical_cycle_length"],
        typical_period=settings["typical_period_length"],
        ovulation_offset=settings["ovulation_offset_days"],
        gap_days=settings["new_cycle_gap_days"],
        prediction_cycles=settings["prediction_cycles"],
        outlier_cycle=settings["outlier_cycle_days"],
    )


def item_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "category_id": row["category_id"],
        "name": row["name"],
        "kind": row["kind"],
        "role": row["role"],
        "unit": row["unit"],
        "default_value": row["default_value"],
        "options": json.loads(row["options"]) if row["options"] else None,
        "sort": row["sort"],
        "hidden": bool(row["hidden"]),
        "on_strip": bool(row["on_strip"]),
    }


def reminder_times(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """item id -> its daily reminder times, earliest first."""
    out: dict[str, list[str]] = {}
    for r in conn.execute("SELECT item_id, time FROM item_reminders ORDER BY time"):
        out.setdefault(r["item_id"], []).append(r["time"])
    return out


def config_items(conn: sqlite3.Connection, tz: ZoneInfo) -> list[dict]:
    """Every item as /api/config gives it."""
    counts = dict(conn.execute("SELECT item_id, COUNT(*) FROM entries GROUP BY item_id").fetchall())
    times, due, today = reminder_times(conn), due_days(conn, tz), today_in(tz)
    items = []
    for r in conn.execute("SELECT * FROM items ORDER BY sort, rowid"):
        items.append({
            **item_dict(r),
            "entries": counts.get(r["id"], 0),
            "deletable": r["role"] not in UNDELETABLE_ROLES,
            "remindable": r["kind"] == "medication",
            "reminders": times.get(r["id"], []),
            "every": r["remind_every"],
            "next": max(due[r["id"]], today).isoformat() if r["id"] in due else None,
        })
    return items


def category_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "sort": row["sort"],
        "builtin": bool(row["builtin"]),
        "hidden": bool(row["hidden"]),
    }


def entry_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("id", "date", "item_id", "value", "choice", "text", "time", "source", "created_at")}


def entry_now(row: sqlite3.Row) -> dict:
    """For a page: with how often it was changed, which an undo hands back."""
    return {**entry_dict(row), "edits": row["edits"]}


def get_item(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        bad("没有这个项目", 404)
    return row


def get_entry(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        bad("没有这条记录", 404)
    return row


def role_item_id(conn: sqlite3.Connection, role: str) -> str:
    row = conn.execute("SELECT id FROM items WHERE role = ?", (role,)).fetchone()
    if row is None:
        bad(f"缺少内置项目 {role}", 500)
    return row["id"]


def is_lh_positive(value: float | None, choice: str | None, threshold: float) -> bool:
    return choice == "阳性" or (value is not None and value >= threshold)


def period_sources(conn: sqlite3.Connection) -> dict[str, str]:
    """date -> 'manual' | 'auto' for every day with the 月经 switch on."""
    rows = conn.execute(
        "SELECT e.date, e.source FROM entries e JOIN items i ON i.id = e.item_id WHERE i.role = 'period'"
    )
    return {r["date"]: r["source"] for r in rows}


def lh_positive_dates(conn: sqlite3.Connection, threshold: float) -> list[date]:
    rows = conn.execute(
        "SELECT e.date, e.value, e.choice FROM entries e JOIN items i ON i.id = e.item_id WHERE i.role = 'lh'"
    )
    return sorted({date.fromisoformat(r["date"]) for r in rows if is_lh_positive(r["value"], r["choice"], threshold)})


def timeline_for(conn: sqlite3.Connection, settings: dict, today: date, horizon: date) -> cycles.Timeline:
    periods = [date.fromisoformat(d) for d in period_sources(conn)]
    lh = lh_positive_dates(conn, settings["lh_positive_threshold"])
    horizon = min(horizon, today + MAX_FUTURE_DAYS * DAY)
    return cycles.build_timeline(periods, lh, today, rules_from(settings), horizon)


def day_payloads(conn: sqlite3.Connection, settings: dict, start: date, end: date,
                 today: date, timeline: cycles.Timeline) -> list[dict]:
    """What the calendar and the strip need for each day from start to end (inclusive)."""
    rows = conn.execute(
        "SELECT e.date, e.item_id, e.value, e.choice, e.source, i.role, i.category_id"
        " FROM entries e JOIN items i ON i.id = e.item_id WHERE e.date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    pinned = [r["id"] for r in conn.execute(
        "SELECT id FROM items WHERE on_strip = 1 AND hidden = 0 ORDER BY sort, rowid")]
    threshold = settings["lh_positive_threshold"]
    by_date: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)

    out = []
    d = start
    while d <= end:
        ds = d.isoformat()
        rs = by_date.get(ds, [])
        period = next((r for r in rs if r["role"] == "period"), None)
        flows = [r["value"] for r in rs if r["role"] == "flow" and r["value"] is not None]
        other_bleeding = any(r["category_id"] == "bleeding" and r["role"] != "period" for r in rs)
        info = cycles.describe_day(d, timeline.cycles, today)
        out.append({
            "date": ds,
            **info,
            "period": period is not None,
            "period_auto": period is not None and period["source"] == "auto",
            "period_predicted": period is None and info["phase"] == "menstrual" and bool(info["predicted_cycle"]),
            "flow": max(flows) if (flows and period is not None) else None,
            # spotting = bleeding recorded with the 月经 switch off; 0 means "recorded, no amount"
            "spotting": (max(flows) if flows else 0) if (period is None and other_bleeding) else None,
            "lh_positive": any(r["role"] == "lh" and is_lh_positive(r["value"], r["choice"], threshold) for r in rs),
            "has_note": any(r["role"] == "note" for r in rs),
            "records": sum(1 for r in rs if r["role"] != "period"),
            "pins": [p for p in pinned if any(r["item_id"] == p for r in rs)],
        })
        d += DAY
    return out


def usual_amount(item: sqlite3.Row, settings: dict) -> float:
    """What one tap records, for the kinds that have an amount."""
    if item["default_value"] is not None:
        return item["default_value"]
    return settings["cup_ml"] if item["role"] == "water" else 1


def clean_entry(item: sqlite3.Row, settings: dict, value: float | None, choice: str | None,
                text: str | None, time: str | None) -> tuple:
    kind = item["kind"]
    options = json.loads(item["options"]) if item["options"] else None
    text = (text.strip() or None) if isinstance(text, str) else None
    choice = (choice.strip() or None) if isinstance(choice, str) else None
    time = (time.strip() or None) if isinstance(time, str) else None
    if time is not None and not TIME_RE.match(time):
        bad("时间需要 HH:MM 格式", 422)
    if value is not None and not math.isfinite(value):
        bad("数值无效", 422)

    if kind == "switch":
        bad("月经开关请用 PUT /api/days/{date}/period")
    if kind in ("toggle", "text"):
        value, choice = None, None
        if kind == "text" and not text:
            bad("笔记不能是空的", 422)
    elif kind == "level":
        choice = None
        if value is None:
            bad("需要一个数值", 422)
        value = round(value, 1)
        if not 0 < value <= LEVEL_MAX:
            bad(f"数值要在 0.1 到 {LEVEL_MAX} 之间", 422)
    elif kind in ("count", "medication"):
        choice = None
        if value is None:
            value = usual_amount(item, settings)
        if not 0 < value <= 100000:
            bad("数值要大于 0", 422)
    elif kind == "number":
        choice = None
        if value is None:
            bad("需要一个数值", 422)
    elif kind == "result":
        if choice is not None and options and choice not in options:
            bad("结果只能是：" + " / ".join(options), 422)
        if value is not None and value < 0:
            bad("数值不能是负数", 422)
        if value is None and choice is None:
            bad("需要一个读数或结果", 422)
    return value, choice, text, time


def clean_options(kind: str, options: list[str] | None) -> str | None:
    if options is None:
        return None
    if kind not in ("level", "result"):
        bad("只有等级和结果类项目可以设选项", 422)
    names = [o.strip() for o in options if isinstance(o, str) and o.strip()]
    if not 1 <= len(names) <= 10 or len(set(names)) != len(names) or any(len(n) > 20 for n in names):
        bad("选项要 1–10 个、不重复、每个不超过 20 字", 422)
    return json.dumps(names, ensure_ascii=False)


def set_period(conn: sqlite3.Connection, d: date, on: bool, settings: dict, today: date) -> list[str]:
    """Turn the 月经 switch on or off for one day. Returns the dates that changed.

    On: if the day starts a new cycle, the following days are filled in as 'auto'
    up to the predicted period length, stopping at the first day already marked.
    Off: the day is cleared, and so are the 'auto' days right after it.
    """
    rules = rules_from(settings)
    sources = period_sources(conn)
    period_id = role_item_id(conn, "period")
    ds = d.isoformat()
    changed: list[str] = []

    if on:
        if ds in sources:
            if sources[ds] == "auto":  # confirming a filled-in day
                conn.execute("UPDATE entries SET source = 'manual' WHERE item_id = ? AND date = ?", (period_id, ds))
            conn.commit()
            return changed
        conn.execute("INSERT INTO entries (date, item_id, value, source) VALUES (?, ?, 1, 'manual')", (ds, period_id))
        changed.append(ds)
        starts_cycle = not any(
            d - rules.gap_days * DAY <= date.fromisoformat(x) < d for x in sources
        )
        if starts_cycle:
            groups = cycles.group_periods([date.fromisoformat(x) for x in sources], rules.gap_days)
            length = cycles.compute_stats(groups, today, rules).period_length
            for k in range(1, length):
                dk = (d + k * DAY).isoformat()
                if dk in sources:
                    break
                conn.execute("INSERT INTO entries (date, item_id, value, source) VALUES (?, ?, 1, 'auto')",
                             (dk, period_id))
                changed.append(dk)
    else:
        if ds not in sources:
            return changed
        conn.execute("DELETE FROM entries WHERE item_id = ? AND date = ?", (period_id, ds))
        changed.append(ds)
        k = 1
        while sources.get((d + k * DAY).isoformat()) == "auto":
            dk = (d + k * DAY).isoformat()
            conn.execute("DELETE FROM entries WHERE item_id = ? AND date = ?", (period_id, dk))
            changed.append(dk)
            k += 1
    conn.commit()
    return changed


def cycle_summary(c: cycles.Cycle, today: date, outlier: int | None = None) -> dict:
    return {
        "start": c.start.isoformat(),
        "last_day": (c.end - DAY).isoformat(),
        "length": c.length,
        "complete": c.complete,
        "predicted": c.predicted,
        "current": c.start <= today < c.end and not c.predicted,
        "period_days": len(c.menstrual),
        "window_start": c.window_start.isoformat(),
        "ovulation": c.ovulation.isoformat(),
        "measured": c.measured,
        "outlier": bool(outlier) and c.complete and c.length > outlier,
    }


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def clean_name(name: str) -> str:
    name = name.strip()
    if not name:
        bad("名字不能是空的", 422)
    return name


def clean_settings(body: dict[str, Any]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in body.items():
        if key not in SETTING_RULES:
            bad(f"不认识的设置：{key}", 422)
        lo, hi, is_int = SETTING_RULES[key]
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            bad(f"{key} 需要一个数字", 422)
        try:
            number = float(value)
        except ValueError:
            bad(f"{key} 需要一个数字", 422)
        if not math.isfinite(number) or not lo <= number <= hi or (is_int and number != int(number)):
            bad(f"{key} 要在 {lo:g}–{hi:g} 之间" + ("的整数" if is_int else ""), 422)
        clean[key] = str(int(number)) if is_int else f"{number:g}"
    return clean


def save_settings(conn: sqlite3.Connection, clean: dict[str, str]) -> None:
    before = load_settings(conn)
    if any(float(clean.get(key, before[key])) != before[key] for key in WATER_CLOCK):
        clean = {**clean, "water_since": utc_text(utc_now())}
    for key, value in clean.items():
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


# ---------------------------------------------------------------- reminders (小修桌面)

def clean_times(times: list[str]) -> list[str]:
    if any(not TIME_RE.fullmatch(t) for t in times):
        bad("钟点需要 00:00 到 23:59 的 HH:MM 格式", 422)
    if len(set(times)) != len(times):
        bad("钟点有重复", 422)
    if len(times) > desk.MAX_TIMES:
        bad(f"最多 {desk.MAX_TIMES} 个钟点", 422)
    return sorted(times)


def clean_every(every: Any) -> int:
    if isinstance(every, bool) or not isinstance(every, int) or not 1 <= every <= desk.MAX_EVERY:
        bad(f"每几天一次，要填 1 到 {desk.MAX_EVERY} 的整数", 422)
    return every


def save_times(conn: sqlite3.Connection, item_id: str, times: list[str]) -> None:
    """Replace a medication's reminder times. A time that was already there keeps the moment
    it was added; a new one counts from now."""
    marks = ", ".join("?" * len(times))
    conn.execute(f"DELETE FROM item_reminders WHERE item_id = ? AND time NOT IN ({marks})", (item_id, *times))
    since = utc_text(utc_now())
    conn.executemany("INSERT OR IGNORE INTO item_reminders (item_id, time, since) VALUES (?, ?, ?)",
                     [(item_id, t, since) for t in times])


def save_interval(conn: sqlite3.Connection, item_id: str, every: int, start: date, after: int | None = None) -> None:
    """Every how many days a medication is taken, and the next day to ask. Only records with a
    higher id than ``after`` move that day on: by default the ones written from now on."""
    if after is None:
        after = conn.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0]
    conn.execute("UPDATE items SET remind_every = ?, remind_from = ?, remind_after = ? WHERE id = ?",
                 (every, start.isoformat() if every > 1 else None, after, item_id))


def keep_settings(conn: sqlite3.Connection, item_id: str) -> None:
    """Before the reminders of a medication are set anew, for as_set."""
    times = conn.execute("SELECT time, since FROM item_reminders WHERE item_id = ?", (item_id,))
    conn.execute("INSERT INTO replaced_reminders (item_id, times, remind_every, remind_from, remind_after, until)"
                 " SELECT id, ?, remind_every, remind_from, remind_after, ? FROM items WHERE id = ?",
                 (json.dumps({r["time"]: r["since"] for r in times}), utc_text(utc_now()), item_id))


def as_set(conn: sqlite3.Connection, meds: list[desk.Med], moment: datetime) -> list[desk.Med]:
    """These medications with what was set about their reminders at that moment: a press can
    arrive days later, when it is something else. Every change kept what it replaced."""
    was: dict[str, sqlite3.Row] = {}
    for r in conn.execute("SELECT * FROM replaced_reminders WHERE until > ? ORDER BY until, rowid", (utc_text(moment),)):
        was.setdefault(r["item_id"], r)
    return [m if m.id not in was else replace(
        m, times={t: datetime.fromisoformat(since) for t, since in json.loads(was[m.id]["times"]).items()},
        every=was[m.id]["remind_every"], after=was[m.id]["remind_after"],
        start=date.fromisoformat(was[m.id]["remind_from"]) if was[m.id]["remind_from"] else None) for m in meds]


def restore_intervals(conn: sqlite3.Connection, intervals: dict[str, tuple[int, date, float]],
                      ids: dict[str, dict[int, int]], last_dose: dict[str, str]) -> None:
    """The last step of an import, when its entries are in. ``intervals`` has for each medication
    every how many days, the next day, and the file's newest entry when that was set; ``ids``
    turns the ids of its entries in the file into the ones here."""
    for item_id, (every, start, limit) in intervals.items():
        mine = ids.get(item_id, {})
        later = [new for old, new in mine.items() if old > limit]
        save_interval(conn, item_id, every, start, min(later) - 1 if later else max(mine.values(), default=0))
    # doses taken here since the backup was made count as well, although their ids can be older
    for med in medications(conn, ZoneInfo("UTC"), utc_now().date(), hidden=True):
        if med.id in intervals and med.every > 1:
            newer = [desk.dose_day(d, med.times) for d in med.doses
                     if d.id <= med.after and d.day.isoformat() > last_dose.get(med.id, "")]
            if newer:
                save_interval(conn, med.id, med.every, max(med.start, max(newer) + med.every * DAY), med.after)


def same_entries(conn: sqlite3.Connection, incoming: list[tuple]) -> dict[int, int]:
    """Which of the entries here each entry of a file stands for, one for one, by its place in
    ``incoming``. Two cups or two doses can look the same and are still two. So the one that
    is the very same goes first: written at the same moment, with the same id, answering the
    same reminder. What then is left on both sides is paired off as it comes."""
    groups: dict[tuple, list[int]] = {}
    for n, (e, item, *what, _source, _written) in enumerate(incoming):
        if item["kind"] not in SINGLE_KINDS:
            groups.setdefault((item["id"], *what), []).append(n)
    found: dict[int, int] = {}
    for (item_id, d, value, choice, text, time), wanted in groups.items():
        free = conn.execute(
            "SELECT id, created_at, (SELECT date || ' ' || time FROM reminder_done WHERE entry_id = entries.id"
            " ORDER BY date, time LIMIT 1) AS answers FROM entries WHERE date = ? AND item_id = ? AND value IS ?"
            " AND choice IS ? AND text IS ? AND time IS ? ORDER BY id", (d, item_id, value, choice, text, time)).fetchall()
        told = {}  # what the file says of each: its id, when it was written, the reminder it answered
        for n in wanted:
            e, written, slot = incoming[n][0], incoming[n][-1], desk.parse_reminder(incoming[n][0].get("reminder"))
            told[n] = (e.get("id"), written and utc_text(written), f"{slot[1].isoformat()} {slot[2]}" if slot else None)
        for alike in (lambda own, at, answers, r: (own, at, answers) == (r["id"], r["created_at"], r["answers"]),
                      lambda own, at, answers, r: (at, answers) == (r["created_at"], r["answers"]),
                      lambda own, at, answers, r: at == r["created_at"],
                      lambda own, at, answers, r: answers is not None and answers == r["answers"],
                      lambda own, at, answers, r: True):
            for n in wanted:
                row = None if n in found else next((r for r in free if alike(*told[n], r)), None)
                if row is not None:
                    found[n] = row["id"]
                    free.remove(row)
    return found


def today_in(tz: ZoneInfo) -> date:
    return utc_now().astimezone(tz).date()


def desk_range(tz: ZoneInfo, since: date) -> tuple[str, str]:
    """The dates of the records that reminders look at: from ``since`` to tomorrow, because a
    flight west can leave today's dated tomorrow. Later is a slip."""
    return since.isoformat(), (today_in(tz) + DAY).isoformat()


def medications(conn: sqlite3.Connection, tz: ZoneInfo, since: date, hidden: bool = False) -> list[desk.Med]:
    """The medications and what decides their reminders, in the order of the record page.
    ``since`` is the earliest day that will be asked about. Hidden ones only on request."""
    # far enough back to find the last dose of one taken every MAX_EVERY days
    first, last = desk_range(tz, since - (desk.MAX_EVERY + 1) * DAY)
    settings = load_settings(conn)
    times: dict[str, dict[str, datetime]] = {}
    for r in conn.execute("SELECT item_id, time, since FROM item_reminders"):
        times.setdefault(r["item_id"], {})[r["time"]] = datetime.fromisoformat(r["since"])
    # by item and date, which both tables have an index for: this must not grow with the years
    of_a_med = "item_id IN (SELECT id FROM items WHERE kind = 'medication') AND date"
    answered: dict[str, dict[tuple[date, str], int | None]] = {}
    for r in conn.execute(f"SELECT item_id, date, time, entry_id FROM reminder_done WHERE {of_a_med} >= ?", (first,)):
        answered.setdefault(r["item_id"], {})[date.fromisoformat(r["date"]), r["time"]] = r["entry_id"]
    doses: dict[str, list[desk.Dose]] = {}
    for r in conn.execute(f"SELECT * FROM entries WHERE {of_a_med} BETWEEN ? AND ?", (first, last)):
        doses.setdefault(r["item_id"], []).append(
            desk.Dose(r["id"], date.fromisoformat(r["date"]), r["time"], datetime.fromisoformat(r["created_at"])))
    return [
        desk.Med(
            id=i["id"], name=i["name"], times=times.get(i["id"], {}), doses=tuple(doses.get(i["id"], [])),
            answered=answered.get(i["id"], {}), every=i["remind_every"],
            start=date.fromisoformat(i["remind_from"]) if i["remind_from"] else None, after=i["remind_after"],
            amount=usual_amount(i, settings), hidden=bool(i["out_of_sight"]))
        for i in conn.execute("SELECT i.*, i.hidden OR c.hidden AS out_of_sight"
                              " FROM items i JOIN categories c ON c.id = i.category_id"
                              " WHERE i.kind = 'medication' AND (? OR NOT (i.hidden OR c.hidden))"
                              " ORDER BY c.sort, c.rowid, i.sort, i.rowid", (hidden,))
    ]


def due_days(conn: sqlite3.Connection, tz: ZoneInfo) -> dict[str, date]:
    """For each medication taken every few days, the first day to ask again."""
    return {m.id: desk.next_due(m, tz)[1] for m in medications(conn, tz, today_in(tz), hidden=True) if m.every > 1}


def water_state(conn: sqlite3.Connection, tz: ZoneInfo, since: date) -> desk.Water | None:
    """How water reminders are set, and what was drunk from ``since`` or from the last cup on.
    None while the water item is hidden or gone."""
    item = conn.execute("SELECT i.* FROM items i JOIN categories c ON c.id = i.category_id"
                        " WHERE i.role = 'water' AND i.hidden = 0 AND c.hidden = 0").fetchone()
    if item is None:
        return None
    settings = load_settings(conn)
    changed = conn.execute("SELECT value FROM settings WHERE key = 'water_since'").fetchone()
    first, last = desk_range(tz, since)
    cups = conn.execute(
        "SELECT date, time, created_at FROM entries WHERE item_id = :id AND date <= :last"
        " AND date >= MIN(:first, (SELECT MAX(date) FROM entries WHERE item_id = :id AND date <= :last))",
        {"id": item["id"], "first": first, "last": last})
    answered = conn.execute("SELECT date, time FROM reminder_done WHERE item_id = ? AND date >= ?", (item["id"], first))
    # the last 跳过, however long ago: the count can still go from it
    skip = conn.execute("SELECT MAX(at) FROM reminder_done WHERE item_id = ? AND status = 'skipped' AND at <= ?",
                        (item["id"], utc_text(utc_now()))).fetchone()[0]

    def clock(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    return desk.Water(
        id=item["id"],
        on=bool(settings["water_remind"]),
        every=timedelta(minutes=settings["water_every"]),
        start=clock(settings["water_from"]),
        stop=clock(settings["water_to"]),
        goal=settings["water_goal"],
        since=datetime.fromisoformat(changed["value"]) if changed else desk.LONG_AGO,
        cups=tuple(desk.cup(date.fromisoformat(r["date"]), r["time"], datetime.fromisoformat(r["created_at"]), tz)
                   for r in cups),
        skips=(datetime.fromisoformat(skip),) if skip else (),
        answered=frozenset(desk.slot_moment(date.fromisoformat(r["date"]), r["time"], timezone.utc) for r in answered),
        amount=usual_amount(item, settings),
    )


def insert_entry(conn: sqlite3.Connection, d: date, item_id: str, value: float | None, choice: str | None,
                 text: str | None, time: str | None) -> int:
    return conn.execute("INSERT INTO entries (date, item_id, value, choice, text, time, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (d.isoformat(), item_id, value, choice, text, time, utc_text(utc_now()))).lastrowid


def forget_deleted(conn: sqlite3.Connection) -> None:
    """Deleted entries are kept as long as an undo can ask for them, and a little longer."""
    conn.execute("DELETE FROM deleted_entries WHERE at < ?", (utc_text(utc_now() - UNDO_TIME),))


def untouched(entry: sqlite3.Row, seen: int | None) -> None:
    """A page says how often the entry had been changed when it saw it, for a change, a delete
    and an undo alike. Changed since, on another page: that change stays."""
    if seen is not None and entry["edits"] != seen:
        bad("这一条后来改过了，没有动它", 409)


def new_edits() -> int:
    """Where the count of an entry starts that an import puts in. It can get the id back that it
    had here, and whoever still holds a count from before must not be right by chance: far
    above any real count, other every time, and still exact in JavaScript."""
    return 2 ** 40 + secrets.randbits(51)


def interval_of(item: sqlite3.Row) -> list:
    return [item["remind_every"], item["remind_from"], item["remind_after"]]


def forget_old_keys(conn: sqlite3.Connection) -> None:
    for table, column in (("desk_keys", "at"), ("replaced_reminders", "until")):
        conn.execute(f"DELETE FROM {table} WHERE {column} < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
                     (f"-{DESK_KEY_DAYS} days",))


def seen_key(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT result FROM desk_keys WHERE key = ?", (key,)).fetchone()
    return row["result"] if row else None


def read_reminder(value: Any, name: str = "reminder") -> tuple[str, date, str]:
    """A reminder's id as (class, date, HH:MM)."""
    target = desk.parse_reminder(value)
    if target is None:
        bad(f"{name} 不是一次提醒", 422)
    return target[:3]


def waiting_slot(conn: sqlite3.Connection, tz: ZoneInfo, item_id: str, reminder: str) -> desk.Slot | None:
    """The one time of this medication that a reminder's id names. None when it does not wait
    any more: recorded, on a popup or skipped."""
    cls, day, hhmm = read_reminder(reminder)
    med = next((m for m in medications(conn, tz, day, hidden=True) if m.id == item_id), None)
    if cls != "med" or med is None or hhmm not in med.times:
        bad("这种药没有这个钟点", 404)
    return next((s for s in desk.open_slots(med, [day], today_in(tz), tz) if s.time == hhmm), None)


def settle(conn: sqlite3.Connection, item_id: str, day: date, hhmm: str, entry_id: int | None, at: datetime,
           op: str | None = None) -> None:
    """This one time is answered: by a record, or without one by a 跳过 or a 「不吃」."""
    conn.execute("INSERT INTO reminder_done (item_id, date, time, status, entry_id, at, op) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (item_id, day.isoformat(), hhmm, "taken" if entry_id else "skipped", entry_id, utc_text(at), op))


def today_state(conn: sqlite3.Connection, tz: ZoneInfo) -> dict:
    """What the small window shows: every medication and water, today."""
    now, today = utc_now(), today_in(tz)
    sums = {r["item_id"]: r for r in conn.execute(
        "SELECT item_id, COUNT(*) AS count, TOTAL(value) AS total, MAX(time) AS last FROM entries"
        " WHERE date = ? GROUP BY item_id", (today.isoformat(),))}
    nothing = {"count": 0, "total": 0, "last": None}
    water = water_state(conn, tz, today)
    return {
        "date": today.isoformat(),
        "meds": [{
            "id": m.id,
            "name": m.name,
            "count": sums.get(m.id, nothing)["count"],
            "last": sums.get(m.id, nothing)["last"],
            "next": max(desk.next_due(m, tz)[1], today).isoformat() if m.every > 1 else None,
            "pending": [{"id": desk.reminder_id("med", s.day, s.time), "date": s.day.isoformat(), "time": s.time}
                        for s in desk.waiting(m, now, tz)],
        } for m in medications(conn, tz, today - DAY)],
        "water": water and {
            "id": water.id,
            "count": sums.get(water.id, nothing)["count"],
            "total": sums.get(water.id, nothing)["total"],
            "goal": water.goal or None,
        },
    }


def popups_answered(conn: sqlite3.Connection) -> dict[str, int]:
    """For desk.feed: the id of a first popup -> the number of the last one that was answered."""
    return {r["key"].removeprefix("popup:"): int(r["result"])
            for r in conn.execute("SELECT key, result FROM desk_keys WHERE key GLOB 'popup:*'")}


def asked_again(conn: sqlite3.Connection) -> dict[str, datetime]:
    """For desk.feed: the id of a first popup -> when what was left after 「挑着记」 rings."""
    return {r["key"].removeprefix("again:"): datetime.fromisoformat(r["result"])
            for r in conn.execute("SELECT key, result FROM desk_keys WHERE key GLOB 'again:*'")}


def carry_out(conn: sqlite3.Connection, act: dict, tz: ZoneInfo) -> str:
    """Do what a pressed button asks for. Returns ok, stale or refused."""
    # only what the popup was about, and only from around its own day on
    cls, day, hhmm, number = desk.parse_reminder(act.get("reminder")) or (None, None, None, 0)
    meds = medications(conn, tz, day, hidden=True) if cls == "med" else []
    rev = desk.read_rev(act.get("rev"))
    if rev:
        meds = as_set(conn, meds, rev[0])
    press = desk.press(act, meds, water_state(conn, tz, day - DAY) if cls == "water" else None, tz)
    entries: list[int | None] = [None] * len(press.settled)
    if press.status == "taken":
        settings, time = load_settings(conn), press.at.strftime("%H:%M")
        try:  # checked like any other record
            cleaned = [clean_entry(get_item(conn, item_id), settings, amount, None, None, time)
                       for item_id, _, _, amount in press.settled]
        except HTTPException:  # an amount that cannot be recorded; nothing is written yet
            return "refused"
        entries = [insert_entry(conn, press.at.date(), item_id, *c)
                   for (item_id, *_), c in zip(press.settled, cleaned)]
    for (item_id, *slot, _), entry in zip(press.settled, entries):
        settle(conn, item_id, *slot, entry, press.at)
    first = desk.reminder_id(cls, day, hhmm) if cls else None
    picked = press.result == "ok" and cls == "med" and act.get("action") in ("pick", "ok")
    # the same popup picked on a second computer does not put off what the first one put off
    if picked and number > popups_answered(conn).get(first, 0):
        conn.execute("INSERT OR REPLACE INTO desk_keys (key, result) VALUES (?, ?)",
                     (f"again:{first}", utc_text(desk.asked_again(press.at, utc_now()))))
    if press.status or picked:
        conn.execute("INSERT INTO desk_keys (key, result) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET"
                     " result = MAX(CAST(result AS INTEGER), CAST(excluded.result AS INTEGER))",
                     (f"popup:{first}", str(number)))
    return press.result


# ---------------------------------------------------------------- request bodies

class CategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class CategoryPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    hidden: bool | None = None


class OrderIn(BaseModel):
    ids: list[str]


class ItemIn(BaseModel):
    category_id: str
    name: str = Field(min_length=1, max_length=40)
    kind: str
    unit: str | None = Field(default=None, max_length=16)
    default_value: float | None = None
    options: list[str] | None = None


class ItemPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    category_id: str | None = None
    unit: str | None = Field(default=None, max_length=16)
    default_value: float | None = None
    options: list[str] | None = None
    hidden: bool | None = None
    on_strip: bool | None = None


class EntryIn(BaseModel):
    date: str
    item_id: str
    value: float | None = None
    choice: str | None = Field(default=None, max_length=40)
    text: str | None = Field(default=None, max_length=4000)
    time: str | None = Field(default=None, max_length=5)
    reminder: str | None = None  # the one time that this dose answers, by the reminder's id
    empty: bool = False  # the page saw no entry on that day: one that is there now was made on another page


class EntryPatch(BaseModel):
    value: float | None = None
    choice: str | None = Field(default=None, max_length=40)
    text: str | None = Field(default=None, max_length=4000)
    time: str | None = Field(default=None, max_length=5)


class PeriodIn(BaseModel):
    on: bool


class RemindersIn(BaseModel):
    times: list[str]
    every: int | None = None    # days from one dose to the next; left out = as it is
    next: str | None = None     # the next day to ask, for every > 1; left out = worked out here


class SkipIn(BaseModel):
    item_id: str
    reminder: str


async def json_or_none(request: Request) -> Any:
    """The body as JSON, or None when it is not JSON, so the route decides what to answer."""
    try:
        return await request.json()
    except ValueError:
        return None


def caller_zone(x_tz: str | None = Header(default=None)) -> ZoneInfo:
    """The time zone of the computer that asks (X-Tz). Used for this answer, never stored."""
    tz = desk.load_zone(x_tz)
    if tz is None:
        bad("tz")
    return tz


def page_zone(x_tz: str | None = Header(default=None)) -> ZoneInfo:
    """The same for the page's own calls. They work without it too, by UTC."""
    return desk.load_zone(x_tz) or ZoneInfo("UTC")


# ---------------------------------------------------------------- app

class Pages(StaticFiles):
    """The browser asks each time whether a file changed (mostly it did not: 304). Without this
    it may keep an old script for a day, and run it with the new page after an upgrade."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("HEALTH_DB", "data/health.db")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            conn = connect(db_path)
        except (OSError, sqlite3.OperationalError) as exc:
            raise RuntimeError(
                f"打不开数据库 {db_path}: {exc}. 用 Docker 时先在服务器上运行: "
                "mkdir -p data && sudo chown 10001:10001 data"
            ) from exc
        try:
            migrate(conn)
            seed(conn)
        finally:
            conn.close()
        yield

    app = FastAPI(title="健康记录", version=APP_VERSION, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    Conn = Depends(get_conn)

    # -- basics

    @app.get("/api/health")
    def health(conn: sqlite3.Connection = Conn):
        version = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]
        try:  # what the newest code reads and writes is really there
            for column, table in (("remind_from", "replaced_reminders"), ("edits", "entries"),
                                  ("op", "reminder_done"), ("settings", "deleted_entries"), ("id", "origin")):
                conn.execute(f"SELECT {column} FROM {table} LIMIT 0")
        except sqlite3.OperationalError as exc:
            return {"ok": False, "schema": version, "version": APP_VERSION, "detail": str(exc)}
        return {"ok": True, "schema": version, "version": APP_VERSION}

    @app.get("/api/config")
    def config(tz: ZoneInfo = Depends(page_zone), conn: sqlite3.Connection = Conn):
        items = config_items(conn, tz)
        cats = []
        for row in conn.execute("SELECT * FROM categories ORDER BY sort, rowid"):
            c = category_dict(row)
            c["items"] = [i for i in items if i["category_id"] == c["id"]]
            cats.append(c)
        return {"categories": cats, "settings": load_settings(conn),
                "kinds": list(CUSTOM_KINDS), "max_strip_items": MAX_STRIP_ITEMS}

    # -- categories and items. Hiding keeps the records; deleting an item that has
    #    records needs ?with_entries=true and removes them too.

    @app.delete("/api/categories/{cat_id}")
    def delete_category(cat_id: str, conn: sqlite3.Connection = Conn):
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        if row is None:
            bad("没有这个分类", 404)
        if row["builtin"]:
            bad("血量和检测是内置分类，不能删除")
        if conn.execute("SELECT 1 FROM items WHERE category_id = ?", (cat_id,)).fetchone():
            bad("分类里还有项目，先把它们删掉或移到别的分类", 409)
        conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
        conn.commit()
        return category_dict(row)

    @app.delete("/api/items/{item_id}")
    def delete_item(item_id: str, with_entries: bool = False, conn: sqlite3.Connection = Conn):
        item = get_item(conn, item_id)
        if item["role"] in UNDELETABLE_ROLES:
            bad("月经、经量和排卵试纸是算周期用的，不能删除")
        count = conn.execute("SELECT COUNT(*) FROM entries WHERE item_id = ?", (item_id,)).fetchone()[0]
        if count and not with_entries:
            bad(f"这个项目有 {count} 条记录，要连记录一起删", 409)
        for table in ("entries", "item_reminders", "reminder_done", "replaced_reminders", "deleted_entries"):
            conn.execute(f"DELETE FROM {table} WHERE item_id = ?", (item_id,))
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        conn.execute("INSERT OR IGNORE INTO deleted_items (id) VALUES (?)", (item_id,))
        conn.commit()
        return {**item_dict(item), "deleted_entries": count}

    @app.post("/api/categories", status_code=201)
    def add_category(body: CategoryIn, conn: sqlite3.Connection = Conn):
        sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM categories").fetchone()[0]
        cat_id = new_id("c")
        conn.execute("INSERT INTO categories (id, name, sort) VALUES (?, ?, ?)", (cat_id, clean_name(body.name), sort))
        conn.commit()
        return category_dict(conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone())

    @app.patch("/api/categories/{cat_id}")
    def edit_category(cat_id: str, body: CategoryPatch, conn: sqlite3.Connection = Conn):
        row = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        if row is None:
            bad("没有这个分类", 404)
        if body.hidden and row["builtin"]:
            bad("血量和检测是内置分类，不能隐藏")
        if body.name is not None:
            conn.execute("UPDATE categories SET name = ? WHERE id = ?", (clean_name(body.name), cat_id))
        if body.hidden is not None:
            conn.execute("UPDATE categories SET hidden = ? WHERE id = ?", (int(body.hidden), cat_id))
        conn.commit()
        return category_dict(conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone())

    @app.put("/api/categories/order")
    def order_categories(body: OrderIn, conn: sqlite3.Connection = Conn):
        known = {r["id"] for r in conn.execute("SELECT id FROM categories")}
        if set(body.ids) != known or len(body.ids) != len(known):
            bad("排序要包含全部分类，各一次", 422)
        for sort, cat_id in enumerate(body.ids):
            conn.execute("UPDATE categories SET sort = ? WHERE id = ?", (sort, cat_id))
        conn.commit()
        return {"ok": True}

    @app.put("/api/categories/{cat_id}/order")
    def order_items(cat_id: str, body: OrderIn, conn: sqlite3.Connection = Conn):
        known = {r["id"] for r in conn.execute("SELECT id FROM items WHERE category_id = ?", (cat_id,))}
        if not known or set(body.ids) != known or len(body.ids) != len(known):
            bad("排序要包含这个分类的全部项目，各一次", 422)
        for sort, item_id in enumerate(body.ids):
            conn.execute("UPDATE items SET sort = ? WHERE id = ?", (sort, item_id))
        conn.commit()
        return {"ok": True}

    @app.post("/api/items", status_code=201)
    def add_item(body: ItemIn, conn: sqlite3.Connection = Conn):
        if conn.execute("SELECT 1 FROM categories WHERE id = ?", (body.category_id,)).fetchone() is None:
            bad("没有这个分类", 404)
        if body.kind not in CUSTOM_KINDS:
            bad("类型只能是：" + ", ".join(CUSTOM_KINDS), 422)
        if body.default_value is not None and (not math.isfinite(body.default_value) or body.default_value <= 0):
            bad("默认量要大于 0", 422)
        if body.kind == "result" and not body.options:
            bad("结果类项目至少要一个选项，比如：阴性, 阳性", 422)
        options = clean_options(body.kind, body.options)
        sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM items WHERE category_id = ?",
                            (body.category_id,)).fetchone()[0]
        item_id = new_id("i")
        conn.execute(
            "INSERT INTO items (id, category_id, name, kind, unit, default_value, options, sort)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (item_id, body.category_id, clean_name(body.name), body.kind,
             (body.unit or "").strip() or None, body.default_value, options, sort),
        )
        conn.commit()
        return item_dict(get_item(conn, item_id))

    @app.patch("/api/items/{item_id}")
    def edit_item(item_id: str, body: ItemPatch, conn: sqlite3.Connection = Conn):
        item = get_item(conn, item_id)
        fields = body.model_fields_set
        updates: dict[str, Any] = {}
        if body.name is not None:
            updates["name"] = clean_name(body.name)
        if "category_id" in fields and body.category_id is not None and body.category_id != item["category_id"]:
            if item["role"]:
                bad("内置项目不能换分类")
            if conn.execute("SELECT 1 FROM categories WHERE id = ?", (body.category_id,)).fetchone() is None:
                bad("没有这个分类", 404)
            updates["category_id"] = body.category_id
            updates["sort"] = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM items WHERE category_id = ?",
                                           (body.category_id,)).fetchone()[0]
        if "unit" in fields:
            updates["unit"] = (body.unit or "").strip() or None
        if "default_value" in fields:
            if body.default_value is not None and (not math.isfinite(body.default_value) or body.default_value <= 0):
                bad("默认量要大于 0", 422)
            updates["default_value"] = body.default_value
        if "options" in fields:
            if item["role"]:
                bad("内置项目的选项不能改")
            if item["kind"] == "result" and not body.options:
                bad("结果类项目至少要一个选项", 422)
            updates["options"] = clean_options(item["kind"], body.options)
        if body.hidden is not None:
            if body.hidden and item["role"] in UNHIDEABLE_ROLES:
                bad("月经和经量不能隐藏")
            updates["hidden"] = int(body.hidden)
            if body.hidden:
                updates["on_strip"] = 0
        if body.on_strip is not None:
            if body.on_strip and not item["on_strip"]:
                pinned = conn.execute("SELECT COUNT(*) FROM items WHERE on_strip = 1 AND id != ?",
                                      (item_id,)).fetchone()[0]
                if pinned >= MAX_STRIP_ITEMS:
                    bad(f"最多显示 {MAX_STRIP_ITEMS} 个记号")
                if (body.hidden if body.hidden is not None else item["hidden"]):
                    bad("隐藏的项目不能显示在周期条上")
            updates["on_strip"] = int(body.on_strip)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE items SET {sets} WHERE id = ?", (*updates.values(), item_id))
            conn.commit()
        return item_dict(get_item(conn, item_id))

    @app.put("/api/items/{item_id}/reminders")
    def put_reminders(item_id: str, body: RemindersIn, tz: ZoneInfo = Depends(page_zone),
                      conn: sqlite3.Connection = Conn):
        item = get_item(conn, item_id)
        if item["kind"] != "medication":
            bad("这个项目不能设提醒")
        times = clean_times(body.times)
        every = item["remind_every"] if body.every is None else clean_every(body.every)
        today = today_in(tz)
        start = parse_date(body.next, "next") if body.next is not None and every > 1 else None
        if start and not today <= start <= today + 366 * DAY:
            bad("「下次」要在今天到一年以内", 422)
        keep_settings(conn, item_id)
        save_times(conn, item_id, times)
        if start or every != item["remind_every"]:
            if start:  # this day it is, also when it was a 「不吃」 before
                conn.execute("DELETE FROM reminder_done WHERE item_id = ? AND status = 'skipped' AND date >= ?",
                             (item_id, start.isoformat()))
            else:  # counted from the last dose there is, but not in the past
                med = next(m for m in medications(conn, tz, today, hidden=True) if m.id == item_id)
                _, start = desk.next_due(replace(med, every=every, start=today, after=0), tz)
            save_interval(conn, item_id, every, start)
        conn.commit()
        return next(i for i in config_items(conn, tz) if i["id"] == item_id)

    # -- entries

    @app.post("/api/entries")
    def add_entry(body: EntryIn, x_rid: str | None = Header(default=None), tz: ZoneInfo = Depends(page_zone),
                  conn: sqlite3.Connection = Conn):
        """X-Rid is optional: a value the caller makes up per record. Sending the same one
        again (the answer got lost) returns that record instead of adding another.
        With a reminder it is like that popup's button: the dose answers that time and no
        other, and nothing is recorded when something else already did.
        With ``empty`` an item with one entry a day must not have one yet. Without it, that
        one is written over."""
        if x_rid is not None and not RID_RE.fullmatch(x_rid):
            bad("X-Rid 需要 8 到 64 个字母、数字、_ 或 -", 422)
        conn.execute("BEGIN IMMEDIATE")  # the same X-Rid twice at once must not add two records
        forget_deleted(conn)
        if x_rid is not None:
            forget_old_keys(conn)
            seen = seen_key(conn, f"rid:{x_rid}")
            if seen is not None:
                entry = conn.execute("SELECT * FROM entries WHERE id = ?", (int(seen),)).fetchone()
                conn.commit()
                if entry is None:
                    bad("这条记录已经删掉了", 410)
                return entry_now(entry)
        d = parse_date(body.date)
        item = get_item(conn, body.item_id)
        value, choice, text, time = clean_entry(item, load_settings(conn), body.value, body.choice,
                                                body.text, body.time)
        slot = None
        if body.reminder is not None:
            slot = waiting_slot(conn, tz, item["id"], body.reminder)
            if slot is None:
                bad("这一次已经记过了", 409)
        existing = None
        if item["kind"] in SINGLE_KINDS:
            existing = conn.execute("SELECT id FROM entries WHERE date = ? AND item_id = ? ORDER BY id LIMIT 1",
                                    (d.isoformat(), item["id"])).fetchone()
        if existing and body.empty:
            bad("这一天已经在别处记过了，没有动它", 409)
        if existing:
            entry_id = existing["id"]
            conn.execute("UPDATE entries SET value = ?, choice = ?, text = ?, time = ?, source = 'manual',"
                         " edits = edits + 1 WHERE id = ?", (value, choice, text, time, entry_id))
        else:
            entry_id = insert_entry(conn, d, item["id"], value, choice, text, time)
        if slot:
            settle(conn, item["id"], slot.day, slot.time, entry_id, utc_now())
        if x_rid is not None:
            conn.execute("INSERT INTO desk_keys (key, result) VALUES (?, ?)", (f"rid:{x_rid}", str(entry_id)))
        made = entry_now(get_entry(conn, entry_id))  # before the commit: after it, it can be the next writer's
        conn.commit()
        return made

    @app.patch("/api/entries/{entry_id}")
    def edit_entry(entry_id: int, body: EntryPatch, seen: int | None = None, conn: sqlite3.Connection = Conn):
        """seen: see DELETE."""
        conn.execute("BEGIN IMMEDIATE")
        entry = get_entry(conn, entry_id)
        untouched(entry, seen)
        item = get_item(conn, entry["item_id"])
        merged = {k: entry[k] for k in ("value", "choice", "text", "time")}
        merged.update({k: getattr(body, k) for k in body.model_fields_set})
        value, choice, text, time = clean_entry(item, load_settings(conn), merged["value"], merged["choice"],
                                                merged["text"], merged["time"])
        conn.execute("UPDATE entries SET value = ?, choice = ?, text = ?, time = ?, source = 'manual',"
                     " edits = edits + 1 WHERE id = ?", (value, choice, text, time, entry_id))
        made = entry_now(get_entry(conn, entry_id))  # before the commit: after it, it can be the next writer's
        conn.commit()
        return made

    @app.delete("/api/entries/{entry_id}")
    def delete_entry(entry_id: int, seen: int | None = None, conn: sqlite3.Connection = Conn):
        """seen: the ``edits`` that the caller got with the entry. The page sends it with every
        change, delete and undo, so that none of them hits what somebody made of it since.
        The entry can be put back for a while, see restore."""
        conn.execute("BEGIN IMMEDIATE")
        entry = get_entry(conn, entry_id)
        item = get_item(conn, entry["item_id"])
        if item["kind"] == "switch":
            bad("月经开关请用 PUT /api/days/{date}/period")
        untouched(entry, seen)
        done = [dict(r) for r in conn.execute("SELECT * FROM reminder_done WHERE entry_id = ?", (entry_id,))]
        forget_deleted(conn)
        conn.execute("INSERT OR REPLACE INTO deleted_entries (id, item_id, entry, done, settings, at)"
                     " VALUES (?, ?, ?, ?, ?, ?)",
                     (entry_id, item["id"], json.dumps(dict(entry)), json.dumps(done),
                      json.dumps(interval_of(item)), utc_text(utc_now())))
        conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        conn.execute("DELETE FROM reminder_done WHERE entry_id = ?", (entry_id,))  # its popup is unanswered again
        conn.commit()
        return entry_now(entry)

    @app.post("/api/entries/{entry_id}/restore")
    def restore_entry(entry_id: int, conn: sqlite3.Connection = Conn):
        """The undo of a DELETE: the same entry again, with its id, the moment it was written
        and the reminders it answered, so that everything worked out from those is as before.
        Not when something took its place meanwhile: that stays, and the caller is told."""
        conn.execute("BEGIN IMMEDIATE")
        forget_deleted(conn)
        back = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if back is not None:  # the answer to the first try got lost
            conn.commit()
            return entry_now(back)
        kept = conn.execute("SELECT * FROM deleted_entries WHERE id = ?", (entry_id,)).fetchone()
        if kept is None:
            bad("这一条撤销不了了，请重新记", 410)
        entry, item = json.loads(kept["entry"]), get_item(conn, kept["item_id"])
        if item["kind"] in SINGLE_KINDS and conn.execute(
                "SELECT 1 FROM entries WHERE date = ? AND item_id = ?", (entry["date"], item["id"])).fetchone():
            bad("这一天后来又记了新的，没有恢复", 409)
        if interval_of(item) != json.loads(kept["settings"]):
            bad("提醒的设置后来改过，没有恢复，请重新记", 409)
        done = json.loads(kept["done"])
        for d in done:
            if conn.execute("SELECT 1 FROM reminder_done WHERE item_id = ? AND date = ? AND time = ?",
                            (d["item_id"], d["date"], d["time"])).fetchone():
                bad("这一次后来又处理过了，没有恢复", 409)
        for table, rows in (("entries", [entry]), ("reminder_done", done)):
            for row in rows:
                conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                             list(row.values()))
        conn.execute("DELETE FROM deleted_entries WHERE id = ?", (entry_id,))
        made = entry_now(get_entry(conn, entry_id))  # before the commit: after it, it can be the next writer's
        conn.commit()
        return made

    # -- 小修桌面: what web/desk/sync.js asks for, and web/desk/today.js after it

    @app.get("/api/desk")
    def desk_feed(tz: ZoneInfo = Depends(caller_zone), conn: sqlite3.Connection = Conn):
        """Read-only: the desk asks every few minutes, all day."""
        yesterday = today_in(tz) - DAY
        data = desk.feed(medications(conn, tz, yesterday), water_state(conn, tz, yesterday), utc_now(), tz,
                         popups_answered(conn), asked_again(conn))
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/act")
    def desk_act(tz: ZoneInfo = Depends(caller_zone), act: Any = Depends(json_or_none),
                 conn: sqlite3.Connection = Conn):
        """One pressed button. The same key can arrive again: same answer, nothing done twice."""
        key = act.get("key") if isinstance(act, dict) else None
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            bad("按键的格式不对")
        conn.execute("BEGIN IMMEDIATE")
        forget_old_keys(conn)
        result = seen_key(conn, f"act:{key}")
        if result is None:
            result = carry_out(conn, act, tz)
            conn.execute("INSERT INTO desk_keys (key, result) VALUES (?, ?)", (f"act:{key}", result))
        conn.commit()
        return {"result": result}

    @app.get("/api/desk/today")
    def desk_today(tz: ZoneInfo = Depends(caller_zone), conn: sqlite3.Connection = Conn):
        """Read-only, like the feed."""
        return JSONResponse(today_state(conn, tz), headers={"Cache-Control": "no-store"})

    @app.post("/api/desk/skip")
    def skip_dose(body: SkipIn, tz: ZoneInfo = Depends(caller_zone), conn: sqlite3.Connection = Conn):
        """「不吃」: this one time is not asked for again, and nothing is recorded. ``op`` says
        which 「不吃」 it is, for taking back this one and no other."""
        conn.execute("BEGIN IMMEDIATE")
        slot, at, op = waiting_slot(conn, tz, body.item_id, body.reminder), utc_now(), secrets.token_hex(8)
        if slot is None:
            bad("这一次已经处理过了", 409)
        settle(conn, body.item_id, slot.day, slot.time, None, at, op)
        conn.commit()
        return {"ok": True, "at": utc_text(at), "op": op}

    @app.delete("/api/desk/skip")
    def take_back_skip(item_id: str, reminder: str, op: str, conn: sqlite3.Connection = Conn):
        _, day, hhmm = read_reminder(reminder)
        slot = (item_id, day.isoformat(), hhmm)
        conn.execute("DELETE FROM reminder_done WHERE item_id = ? AND date = ? AND time = ? AND status = 'skipped'"
                     " AND op = ?", (*slot, op))
        conn.commit()
        if conn.execute("SELECT 1 FROM reminder_done WHERE item_id = ? AND date = ? AND time = ?", slot).fetchone():
            bad("这一次在别处又处理过了", 409)
        return {"ok": True}

    # -- days, calendar, cycles

    @app.get("/api/days/{day}")
    def get_day(day: str, today: str | None = None, conn: sqlite3.Connection = Conn):
        d = parse_date(day)
        t = resolve_today(today)
        settings = load_settings(conn)
        timeline = timeline_for(conn, settings, t, max(d, t))
        entries = [entry_now(r) for r in conn.execute(
            "SELECT * FROM entries WHERE date = ? ORDER BY COALESCE(time, '99:99'), id", (d.isoformat(),))]
        summary = day_payloads(conn, settings, d, d, t, timeline)[0]
        return {"date": d.isoformat(), "entries": entries, "summary": summary}

    @app.put("/api/days/{day}/period")
    def put_period(day: str, body: PeriodIn, today: str | None = None, conn: sqlite3.Connection = Conn):
        d = parse_date(day)
        changed = set_period(conn, d, body.on, load_settings(conn), resolve_today(today))
        return {"date": d.isoformat(), "on": body.on, "changed": changed}

    @app.get("/api/calendar")
    def calendar(
        start: str = Query(alias="from"),
        end: str = Query(alias="to"),
        today: str | None = None,
        conn: sqlite3.Connection = Conn,
    ):
        a, b, t = parse_date(start, "from"), parse_date(end, "to"), resolve_today(today)
        if b < a or (b - a).days > MAX_RANGE_DAYS:
            bad(f"日期范围要在 {MAX_RANGE_DAYS} 天以内", 422)
        settings = load_settings(conn)
        timeline = timeline_for(conn, settings, t, max(b, t))
        return {
            "from": a.isoformat(), "to": b.isoformat(), "today": t.isoformat(),
            "days": day_payloads(conn, settings, a, b, t, timeline),
        }

    @app.get("/api/strip")
    def strip(day: str = Query(alias="date"), today: str | None = None, conn: sqlite3.Connection = Conn):
        """The cycle that contains a date, day by day: the strip above the calendar."""
        d, t = parse_date(day), resolve_today(today)
        settings = load_settings(conn)
        timeline = timeline_for(conn, settings, t, max(d, t) + 120 * DAY)
        c = cycles.find_cycle(timeline.cycles, d)
        if c is None:
            return {"cycle": None, "days": []}
        summary = cycle_summary(c, t, settings["outlier_cycle_days"])
        if summary["current"] and timeline.next_start:
            summary["next_start"] = timeline.next_start.isoformat()
            summary["next_range"] = [x.isoformat() for x in timeline.next_range] if timeline.next_range else None
        return {"cycle": summary, "days": day_payloads(conn, settings, c.start, c.end - DAY, t, timeline)}

    @app.get("/api/cycles")
    def cycle_list(today: str | None = None, limit: int = Query(default=12, ge=1, le=60),
                   conn: sqlite3.Connection = Conn):
        t = resolve_today(today)
        settings = load_settings(conn)
        timeline = timeline_for(conn, settings, t, t)
        recorded = [c for c in timeline.cycles if not c.predicted][-limit:]
        rows = []
        if recorded:
            days = day_payloads(conn, settings, recorded[0].start, recorded[-1].end - DAY, t, timeline)
            by_date = {x["date"]: x for x in days}
            for c in reversed(recorded):
                row = cycle_summary(c, t, settings["outlier_cycle_days"])
                row["days"] = [by_date[(c.start + k * DAY).isoformat()] for k in range(c.length)]
                rows.append(row)
        return {
            "today": t.isoformat(),
            "stats": asdict(timeline.stats) if timeline.stats else None,
            "next_start": timeline.next_start.isoformat() if timeline.next_start else None,
            "next_range": [x.isoformat() for x in timeline.next_range] if timeline.next_range else None,
            "cycles": rows,
        }

    # -- settings

    @app.get("/api/settings")
    def get_settings(conn: sqlite3.Connection = Conn):
        return load_settings(conn)

    @app.put("/api/settings")
    def put_settings(body: dict[str, Any], conn: sqlite3.Connection = Conn):
        save_settings(conn, clean_settings(body))
        conn.commit()
        return load_settings(conn)

    # -- export / import (our own format; other apps get converted into it)

    @app.get("/api/export.json")
    def export_json(conn: sqlite3.Connection = Conn):
        times, due = reminder_times(conn), due_days(conn, ZoneInfo("UTC"))
        popups: dict[int, str] = {}         # entry id -> the reminder it answered
        skipped: dict[str, list[str]] = {}  # medication -> the ones that got a 「不吃」
        for r in conn.execute("SELECT d.*, i.role FROM reminder_done d JOIN items i ON i.id = d.item_id"
                              " ORDER BY d.date, d.time"):
            cls = "water" if r["role"] == "water" else "med"
            reminder = desk.reminder_id(cls, date.fromisoformat(r["date"]), r["time"])
            if r["entry_id"]:
                popups[r["entry_id"]] = reminder
            elif cls == "med":
                skipped.setdefault(r["item_id"], []).append(reminder)
        data = {
            "format": EXPORT_FORMAT,
            "version": EXPORT_VERSION,
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "database": conn.execute("SELECT id FROM origin").fetchone()["id"],  # the ids below are this one's
            "settings": load_settings(conn),
            "categories": [category_dict(r) for r in conn.execute("SELECT * FROM categories ORDER BY sort, rowid")],
            # "next" is worked out, for people and for 0.3.0; the two after it are what it came from
            "items": [{**item_dict(r), "reminders": times.get(r["id"], []), "every": r["remind_every"],
                       "next": due[r["id"]].isoformat() if r["id"] in due else None,
                       "next_set": r["remind_from"], "next_set_after": r["remind_after"],
                       "skipped": skipped.get(r["id"], [])}
                      for r in conn.execute("SELECT * FROM items ORDER BY category_id, sort, rowid")],
            # "reminder": the one time a dose or a cup answers, when a popup or the small window said so
            "entries": [{**entry_dict(r), **({"reminder": popups[r["id"]]} if r["id"] in popups else {})}
                        for r in conn.execute("SELECT * FROM entries ORDER BY date, id")],
        }
        stamp = date.today().strftime("%Y%m%d")
        return Response(
            json.dumps(data, ensure_ascii=False, indent=1),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="health-{stamp}.json"'},
        )

    @app.get("/api/export.csv")
    def export_csv(conn: sqlite3.Connection = Conn):
        buf = io.StringIO()
        buf.write("﻿")  # BOM so spreadsheet apps read the Chinese text as UTF-8
        writer = csv.writer(buf)
        writer.writerow(["date", "time", "category", "item", "kind", "value", "unit", "choice", "text", "source"])
        for r in conn.execute(
            "SELECT e.*, i.name AS item_name, i.kind, i.unit, c.name AS category_name"
            " FROM entries e JOIN items i ON i.id = e.item_id JOIN categories c ON c.id = i.category_id"
            " ORDER BY e.date, COALESCE(e.time, '99:99'), e.id"
        ):
            writer.writerow([r["date"], r["time"] or "", r["category_name"], r["item_name"], r["kind"],
                             "" if r["value"] is None else f"{r['value']:g}", r["unit"] or "",
                             r["choice"] or "", r["text"] or "", r["source"]])
        stamp = date.today().strftime("%Y%m%d")
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="health-{stamp}.csv"'})

    @app.post("/api/import")
    def import_json(body: dict[str, Any], restore: bool = False, conn: sqlite3.Connection = Conn):
        """Merge an export file: new categories and items are added, entries that are already here
        skipped (one for one), strip markers kept while there is room. restore=true (bringing a backup back) also
        applies the file's settings, names, order, hidden flags and reminders to what already
        exists."""
        if body.get("format") != EXPORT_FORMAT or body.get("version") != EXPORT_VERSION:
            bad(f"需要 {EXPORT_FORMAT} v{EXPORT_VERSION} 格式的文件", 422)
        added = {"categories": 0, "items": 0, "entries": 0, "skipped": 0, "missing_item": 0, "unlinked": 0}
        # entries of items deleted here (or missing from the file) are skipped and counted as missing_item;
        # unlinked: entries that the file has answering a reminder which something else answers here
        pins: list[str] = []  # items marked on the strip in the file, in file order
        ids: dict[str, dict[int, int]] = {}  # per item: the file's entry ids, and the ones they have here
        entry_id = 0
        # An id says which entry it is only in the database that gave it out. Files from before
        # 0.4.1 do not say where they are from: taken for this one's, as 0.4.0 did.
        from_here = body.get("database") in (None, conn.execute("SELECT id FROM origin").fetchone()["id"])
        last_dose: dict[str, str] = {}  # by date, as far as the file goes
        # medications: every how many days, the next day, and the newest entry of the file when that was set
        intervals: dict[str, tuple[int, date, float]] = {}
        try:
            for c in body.get("categories", []):
                cat_id, name = str(c["id"]), clean_name(str(c["name"]))[:40]
                sort, hidden = int(c.get("sort", 0)), bool(c.get("hidden"))
                row = conn.execute("SELECT builtin FROM categories WHERE id = ?", (cat_id,)).fetchone()
                if row is None:
                    conn.execute("INSERT INTO categories (id, name, sort, builtin, hidden) VALUES (?, ?, ?, 0, ?)",
                                 (cat_id, name, sort, int(hidden)))
                    added["categories"] += 1
                elif restore:
                    conn.execute("UPDATE categories SET name = ?, sort = ?, hidden = ? WHERE id = ?",
                                 (name, sort, int(hidden and not row["builtin"]), cat_id))
            deleted = {r["id"] for r in conn.execute("SELECT id FROM deleted_items")}
            for i in body.get("items", []):
                item_id, name = str(i["id"]), clean_name(str(i["name"]))[:40]
                if item_id in deleted:  # deleted here on purpose: an older export must not bring it back
                    continue
                kind, cat_id = i.get("kind"), str(i["category_id"])
                if i.get("on_strip"):
                    pins.append(item_id)
                cat_exists = conn.execute("SELECT 1 FROM categories WHERE id = ?", (cat_id,)).fetchone()
                row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
                if row is None:
                    if kind not in CUSTOM_KINDS:
                        bad(f"项目 {item_id} 的类型不对", 422)
                    if cat_exists is None:
                        bad(f"项目 {item_id} 的分类不存在", 422)
                    conn.execute(
                        "INSERT INTO items (id, category_id, name, kind, unit, default_value, options, sort, hidden)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (item_id, cat_id, name, kind, i.get("unit"), i.get("default_value"),
                         clean_options(kind, i.get("options")), int(i.get("sort", 0)), int(bool(i.get("hidden")))))
                    added["items"] += 1
                elif restore:
                    hidden = bool(i.get("hidden")) and row["role"] not in UNHIDEABLE_ROLES
                    conn.execute("UPDATE items SET name = ?, sort = ?, hidden = ?, unit = ?, default_value = ?"
                                 " WHERE id = ?", (name, int(i.get("sort", 0)), int(hidden), i.get("unit"),
                                                   i.get("default_value"), item_id))
                    if not row["role"] and kind == row["kind"]:
                        if cat_exists:
                            conn.execute("UPDATE items SET category_id = ? WHERE id = ?", (cat_id, item_id))
                        if i.get("options"):
                            conn.execute("UPDATE items SET options = ? WHERE id = ?",
                                         (clean_options(kind, i["options"]), item_id))
                if (row is None or restore) and get_item(conn, item_id)["kind"] == "medication":
                    if row is not None:
                        keep_settings(conn, item_id)
                    if i.get("reminders") is not None:  # exports before 0.2 have none
                        save_times(conn, item_id, clean_times(i["reminders"]))
                    if i.get("every") is not None:  # before 0.3 neither
                        days = [parse_date(i[k], f"items.{k}") for k in ("next_set", "next") if i.get(k)]
                        after = i.get("next_set_after")  # 0.3.0 only had "next", from all the entries in the file
                        intervals[item_id] = (clean_every(i["every"]), days[0] if days else utc_now().date(),
                                              math.inf if after is None else int(after))
                    for reminder in i.get("skipped") or []:
                        _, day, hhmm = read_reminder(reminder, "items.skipped")
                        conn.execute("INSERT OR IGNORE INTO reminder_done (item_id, date, time, status)"
                                     " VALUES (?, ?, ?, 'skipped')", (item_id, day.isoformat(), hhmm))
            if restore:
                conn.execute("UPDATE items SET on_strip = 0")
            pinned = conn.execute("SELECT COUNT(*) FROM items WHERE on_strip = 1").fetchone()[0]
            for item_id in pins:
                if pinned >= MAX_STRIP_ITEMS:
                    break
                cur = conn.execute("UPDATE items SET on_strip = 1 WHERE id = ? AND hidden = 0 AND on_strip = 0",
                                   (item_id,))
                pinned += cur.rowcount
            settings = load_settings(conn)
            if restore and isinstance(body.get("settings"), dict):
                save_settings(conn, clean_settings(
                    {k: v for k, v in body["settings"].items() if k in SETTING_RULES}))
                settings = load_settings(conn)
            # in the order they were written: which came first matters for the next day of a medication
            incoming = []
            for e in sorted(body.get("entries", []), key=lambda e: e.get("id") or 0):
                d = parse_date(e.get("date"), "entries.date").isoformat()
                item = conn.execute("SELECT * FROM items WHERE id = ?", (str(e.get("item_id")),)).fetchone()
                if item is None:  # e.g. an item that was deleted here
                    added["missing_item"] += 1
                    continue
                last_dose[item["id"]] = max(d, last_dose.get(item["id"], ""))
                source = e.get("source") if e.get("source") in ("manual", "auto") else "manual"
                if item["kind"] == "switch":
                    what = (1, None, None, None)
                else:
                    what = clean_entry(item, settings, e.get("value"), e.get("choice"), e.get("text"), e.get("time"))
                written = datetime.fromisoformat(e["created_at"]) if e.get("created_at") else None
                incoming.append((e, item, d, *what, source, written))
            same = same_entries(conn, incoming)
            for n, (e, item, d, value, choice, text, time, source, written) in enumerate(incoming):
                if item["kind"] in SINGLE_KINDS:
                    duplicate = conn.execute("SELECT id FROM entries WHERE date = ? AND item_id = ?",
                                             (d, item["id"])).fetchone()
                    duplicate = duplicate and duplicate["id"]
                else:
                    duplicate = same.get(n)
                if duplicate:
                    entry_id = duplicate
                    added["skipped"] += 1
                else:
                    # one that was deleted here gets its old place back, before those written after it:
                    # an id that this database has given out, that is free, and that keeps the file's order
                    own = int(e.get("id") or 0) if from_here else 0
                    place = conn.execute("SELECT :own WHERE :own > :last AND NOT EXISTS (SELECT 1 FROM entries WHERE id = :own)"
                                         " AND :own <= (SELECT seq FROM sqlite_sequence WHERE name = 'entries')",
                                         {"own": own, "last": entry_id}).fetchone()
                    entry_id = conn.execute(
                        "INSERT INTO entries (id, date, item_id, value, choice, text, time, source, created_at, edits)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (place and own, d, item["id"], value, choice, text, time, source,
                         utc_text(written or utc_now()), new_edits())).lastrowid
                    added["entries"] += 1
                if e.get("id"):
                    ids.setdefault(item["id"], {})[e["id"]] = entry_id
                if e.get("reminder") and (restore or not duplicate):
                    _, day, hhmm = read_reminder(e["reminder"], "entries.reminder")
                    slot = (item["id"], day.isoformat(), hhmm)
                    # one entry answers one reminder, and one reminder has one answer: what is here stays
                    there = conn.execute("SELECT entry_id FROM reminder_done WHERE item_id = ? AND date = ? AND time = ?",
                                         slot).fetchone()
                    if there is None and not conn.execute("SELECT 1 FROM reminder_done WHERE entry_id = ?",
                                                          (entry_id,)).fetchone():
                        conn.execute("INSERT INTO reminder_done (item_id, date, time, status, entry_id, at)"
                                     " VALUES (?, ?, ?, 'taken', ?, ?)", (*slot, entry_id, utc_text(written or utc_now())))
                    elif there is None or there["entry_id"] != entry_id:
                        added["unlinked"] += 1
            restore_intervals(conn, intervals, ids, last_dose)
        except (KeyError, TypeError, ValueError) as exc:
            conn.rollback()
            bad(f"文件内容不完整：{exc}", 422)
        except HTTPException:
            conn.rollback()
            raise
        conn.commit()
        return added

    # -- the page itself (mounted last so /api/* wins)
    app.mount("/", Pages(directory=WEB_DIR, html=True), name="web")
    return app
