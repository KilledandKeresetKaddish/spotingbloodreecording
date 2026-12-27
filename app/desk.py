"""Reminders for 小修桌面: the feed it syncs, the buttons on its popups, and which
reminder a new record settles. Pure functions, no database, no HTTP.

The rules are in SPEC.md, section 「小修桌面」. Words used here:

- A reminder time is an HH:MM on an item: a medication, or the built-in water item.
  It counts from the moment it was added, never for anything before that.
- A slot is one occurrence of it: (item, local date, HH:MM). It is handled once a
  record, or a decision to skip, is tied to it.
- A group is every slot of one class ("med" or "water") at the same date and time.
  One group is one popup, so a popup never has to name a medication.

The server does not know which time zone the user is in. Every call gets it from
the computer that asks, and nothing here keeps it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY = timedelta(days=1)

MAX_TIMES = 6                       # reminder times on one item
HORIZON = 7 * DAY                   # how far ahead the feed goes
KEEP = DAY                          # how long an unhandled slot stays after its time
MAX_REMINDERS = 200                 # the most the desk takes in one feed
NEXT_SYNC = 300                     # seconds
CLAIM_BACK = timedelta(hours=12)    # a record settles a slot up to this long before it
CLAIM_AHEAD = timedelta(hours=6)    # or this long after it (taken early)

# Everything the desk shows on a popup. Its text stays on the computer and can appear
# in front of other people: never a medication's name, amount or unit.
CLASSES = ("med", "water")          # at the same moment, medication first
TITLES = {"med": "该吃药了", "water": "该喝水了"}
LATE = {"med": 240, "water": 90}    # minutes
ACTIONS = {
    "med": [{"id": "taken", "label": "都吃了"}],
    "water": [{"id": "drink", "label": "喝了 +1"}, {"id": "skip", "label": "跳过"}],
}
# Buttons the server takes. "pick" opens the small window, which comes in the next
# step; until then no popup has it, and WINDOWS stays empty.
ACCEPTS = {"med": ("taken", "pick", "ok"), "water": ("drink", "skip", "ok")}
WINDOWS: list[dict] = []

REMINDER_RE = re.compile(r"(med|water)\.([0-9]{4})([0-9]{2})([0-9]{2})\.([0-9]{2})([0-9]{2})")


@dataclass(frozen=True)
class Item:
    """A visible item with reminder times."""
    id: str
    cls: str                        # "med" or "water"
    times: dict[str, datetime]      # HH:MM -> when it was added (UTC)


@dataclass(frozen=True)
class Slot:
    item_id: str
    cls: str
    date: str                       # YYYY-MM-DD, local
    time: str                       # HH:MM, local
    at: datetime                    # the same moment with the caller's time zone


@dataclass(frozen=True)
class Press:
    """What a pressed button comes to: the answer, and the slots it settles."""
    result: str                     # "ok", "stale" or "refused"
    slots: tuple[Slot, ...] = ()
    status: str | None = None       # "taken" (write a record for each slot) or "skipped"
    at: datetime | None = None      # when it was pressed, in the caller's time zone


Handled = set[tuple[str, str, str]]  # (item id, date, HH:MM)


def item_class(kind: str, role: str | None) -> str | None:
    """Which class of reminder an item can have, or None."""
    if kind == "medication":
        return "med"
    return "water" if role == "water" else None


def load_zone(name: str | None) -> ZoneInfo | None:
    """An IANA time zone, or None when the name is missing or unknown."""
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: "America" is a folder
        return None


def slot_moment(day: date, hhmm: str, tz: ZoneInfo) -> datetime:
    """Wall-clock time to a moment. Times that a DST change skips or repeats use fold=0."""
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=tz)


def open_slots(items: Iterable[Item], handled: Handled, tz: ZoneInfo, days: Iterable[date]) -> list[Slot]:
    """The slots on these local days that still wait: not handled, and not from before
    their time was added."""
    days = list(days)
    out = []
    for item in items:
        for hhmm, since in item.times.items():
            for day in days:
                at = slot_moment(day, hhmm, tz)
                if at >= since and (item.id, day.isoformat(), hhmm) not in handled:
                    out.append(Slot(item.id, item.cls, day.isoformat(), hhmm, at))
    return out


# ---------------------------------------------------------------- the feed

def reminder(group: list[Slot]) -> dict:
    s = group[0]
    return {
        "id": f"{s.cls}.{s.date.replace('-', '')}.{s.time.replace(':', '')}",
        "at": s.at.isoformat(),
        "title": TITLES[s.cls],
        "body": f"{s.time} · {len(group)} 样" if s.cls == "med" else s.time,
        "actions": ACTIONS[s.cls],
        "late": LATE[s.cls],
    }


def badge(waiting: int, cups: int) -> dict | None:
    """The line on the desk's home page. A count above 0 lights its dot."""
    if waiting:
        return {"count": waiting, "text": f"{waiting} 样还没记"}
    if cups:
        return {"count": 0, "text": f"今天 {cups} 杯水"}
    return None


def feed(items: Iterable[Item], handled: Handled, cups: int, now: datetime, tz: ZoneInfo) -> dict:
    """Everything the desk syncs. ``now`` is UTC; ``cups`` is today's water records."""
    now = now.replace(microsecond=0)
    through = now + HORIZON
    first = now.astimezone(tz).date() - DAY
    last = through.astimezone(tz).date()
    days = [first + k * DAY for k in range((last - first).days + 1)]
    slots = [s for s in open_slots(items, handled, tz, days) if now - KEEP <= s.at <= through]

    groups: dict[tuple, list[Slot]] = {}
    for s in slots:
        # timestamp(): two datetimes that share a time zone compare by wall clock, not by moment
        groups.setdefault((s.at.timestamp(), CLASSES.index(s.cls), s.date, s.time), []).append(s)
    ordered = [groups[key] for key in sorted(groups)]
    if len(ordered) > MAX_REMINDERS:
        # the desk treats a missing reminder before "through" as cancelled, so stop where the list stops
        through = ordered[MAX_REMINDERS][0].at.astimezone(timezone.utc)
        ordered = ordered[:MAX_REMINDERS]

    return {
        "spec": 1,
        "name": "healthy",
        "through": through.isoformat(),
        "reminders": [reminder(g) for g in ordered],
        "badge": badge(sum(1 for s in slots if s.at <= now), cups),
        "windows": WINDOWS,
        "next": NEXT_SYNC,
    }


# ---------------------------------------------------------------- buttons

def parse_reminder(value: Any) -> tuple[str, date, str] | None:
    """A reminder id back to (class, local date, HH:MM)."""
    m = REMINDER_RE.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        return None
    cls, *numbers = m.groups()
    year, month, day, hour, minute = map(int, numbers)
    try:
        return cls, date(year, month, day), time(hour, minute).isoformat("minutes")
    except ValueError:
        return None


def parse_moment(value: Any, tz: ZoneInfo) -> datetime | None:
    """An ISO time that names its own time zone, moved to the caller's."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
        return at.astimezone(tz) if at is not None and at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def press(act: dict, items: Iterable[Item], handled: Handled, tz: ZoneInfo) -> Press:
    """What one pressed button means. The order of the checks is the spec's table."""
    action = act.get("action")
    if action == "later":  # snoozing is the desk's own business
        return Press("ok")
    target = parse_reminder(act.get("reminder"))
    if target is None:
        return Press("refused")
    cls, day, hhmm = target
    if action not in ACCEPTS[cls]:
        return Press("refused")
    at = parse_moment(act.get("at"), tz)
    if at is None:
        return Press("refused")
    group = [i for i in items if i.cls == cls and hhmm in i.times]
    if not group:  # the time is gone, or everything that had it is hidden
        return Press("stale")
    if action in ("pick", "ok"):  # seen, nothing recorded: the group keeps waiting
        return Press("ok")
    slots = tuple(s for s in open_slots(group, handled, tz, [day]) if s.time == hhmm)
    return Press("ok", slots, "skipped" if action == "skip" else "taken", at)


# ---------------------------------------------------------------- records

def around(day: date) -> Iterator[date]:
    for k in (-1, 0, 1):
        try:
            yield day + k * DAY
        except OverflowError:  # the first or last day a date can hold
            pass


def claim(times: Iterable[str], handled: set[tuple[str, str]], day: date,
          hhmm: str | None) -> tuple[str, str] | None:
    """Which slot (date, HH:MM) of its item a new record settles, or None.

    With a time: the nearest slot from 12 hours before it to 6 hours after it, the
    earlier one on a tie. A dose taken after midnight still belongs to last night.
    Without a time: the earliest one left that day.
    Slots from before a time was added can be claimed too, so that a late dose does
    not use up the next one.
    """
    free = [(d, t) for d in around(day) for t in times if (d.isoformat(), t) not in handled]
    if hhmm is None:
        best = min(((d, t) for d, t in free if d == day), default=None)
    else:
        taken = datetime.combine(day, time.fromisoformat(hhmm))
        near = []
        for d, t in free:
            gap = datetime.combine(d, time.fromisoformat(t)) - taken
            if -CLAIM_BACK <= gap <= CLAIM_AHEAD:
                near.append((abs(gap), d, t))
        best = min(near)[1:] if near else None
    return (best[0].isoformat(), best[1]) if best else None
