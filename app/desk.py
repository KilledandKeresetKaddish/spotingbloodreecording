"""Reminders for 小修桌面: the feed it syncs, and what a pressed popup button means.
Pure functions, no database, no HTTP.

The rules are in SPEC.md, section 「小修桌面」. Words used here:

- A reminder time is an HH:MM on a medication. It counts from the moment it was added,
  never for anything before that.
- A slot is one occurrence of it: (medication, local date, HH:MM). Whether a slot still
  waits is worked out from the records each time. Only a pressed popup button is
  remembered, because it answers exactly the slot on the popup.
- A group is every slot at the same date and time. One group is one popup.
- A ring is one water reminder: so many hours after the last cup, inside a daily window.

The server does not know which time zone the user is in. Every call gets it from
the computer that asks, and nothing here keeps it.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from itertools import combinations
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY = timedelta(days=1)

MAX_TIMES = 6                       # reminder times on one medication
MAX_EVERY = 99                      # days from one dose to the next
NIGHT_ENDS = "05:00"                # before this, a dose or a reminder time can belong to the night before
HORIZON = 7 * DAY                   # how far ahead the feed goes
WATER_HORIZON = DAY                 # water changes with every cup, so less is enough
KEEP = DAY                          # how long an unhandled slot stays after its time
MAX_REMINDERS = 200                 # the most the desk takes in one feed
MAX_BODY = 120                      # characters the desk shows under a popup's title
NEXT_SYNC = 300                     # seconds

MED_LATE = 240                      # minutes a popup may come late, after the computer was off
MED_ACTIONS = [{"id": "taken", "label": "都吃了"}]
WATER_ACTIONS = [{"id": "drink", "label": "喝了 +1"}, {"id": "skip", "label": "跳过"}]
# Buttons the server takes. "pick" opens the small window, which comes in the next
# step; until then no popup has it, and WINDOWS stays empty.
ACCEPTS = {"med": ("taken", "pick", "ok"), "water": ("drink", "skip", "ok")}
WINDOWS: list[dict] = []

REMINDER_RE = re.compile(r"(med|water)\.(20[0-9]{2})([0-9]{2})([0-9]{2})\.([0-9]{2})([0-9]{2})")


# ---------------------------------------------------------------- time

def load_zone(name: str | None) -> ZoneInfo | None:
    """An IANA time zone, or None when the name is missing or unknown."""
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: "America" is a folder
        return None


def wall(day: date, hhmm: str) -> datetime:
    """A date and a time on the clock, without a time zone."""
    return datetime.combine(day, time.fromisoformat(hhmm))


def slot_moment(day: date, hhmm: str, tz: tzinfo) -> datetime:
    """Wall-clock time to a moment. Times that a DST change skips or repeats use fold=0."""
    return wall(day, hhmm).replace(tzinfo=tz)


# ---------------------------------------------------------------- medication

@dataclass(frozen=True)
class Dose:
    """One record of a medication."""
    id: int
    day: date
    time: str | None

    @property
    def at(self) -> datetime:       # on the clock; without a time, the start of its day
        return wall(self.day, self.time or "00:00")


@dataclass(frozen=True)
class Med:
    id: str
    name: str
    times: dict[str, datetime]      # HH:MM -> when it was added (UTC)
    doses: tuple[Dose, ...] = ()
    # slots answered on a popup, and the record that wrote (None: skipped)
    answered: dict[tuple[date, str], int | None] = field(default_factory=dict)
    every: int = 1                  # days from one dose to the next
    # only for every > 1: the first day to ask, as it was set, and the newest record
    # there was then. Only later records move the day on.
    start: date | None = None
    after: int = 0

    @property
    def counted(self) -> list[Dose]:
        """The records that decide which slots still wait.

        A popup's button answers its own slot. For a daily medication its record then does
        nothing else: pressed the next morning, it must not use up that day's reminder too.
        Taken every few days, what counts is the day it was really taken.
        """
        if self.every > 1:
            return [d for d in self.doses if d.id > self.after]
        pressed = set(self.answered.values())
        return [d for d in self.doses if d.id not in pressed]


@dataclass(frozen=True)
class Slot:
    med: Med
    day: date                       # local
    time: str                       # HH:MM, local
    at: datetime                    # the same moment with the caller's time zone
    again: bool = False             # every > 1: it was due before and is asked again


def dose_day(dose: Dose, times: Iterable[str]) -> date:
    """The day a dose counts for: its own date, whatever the hour, except across a night.
    Taken after midnight it can still be last night's, and a reminder time in the small hours
    can be taken the evening before. Then the nearest time decides, the earlier on a tie."""
    if dose.time is None:
        return dose.day
    near = [(abs(wall(dose.day, t) - dose.at), dose.day) for t in times]
    near += [(abs(wall(dose.day - DAY, t) - dose.at), dose.day - DAY) for t in times if dose.time < NIGHT_ENDS]
    near += [(abs(wall(dose.day + DAY, t) - dose.at), dose.day + DAY) for t in times if t < NIGHT_ENDS]
    return min(near)[1] if near else dose.day


def still_open(times: list[str], day: date, doses: list[Dose]) -> list[str]:
    """The times of one day that its records leave open: each record settles one.

    Records and times are matched in order, in the way that they differ the least. Hours too
    early count double: late doses are more common than early ones, and one reminder too many
    is better than one too few. A record without a time settles the earliest one left.
    """
    taken = sorted(d.at for d in doses if d.time)

    def apart(chosen: tuple[str, ...]) -> float:
        late = [(at - wall(day, t)).total_seconds() for t, at in zip(chosen, taken)]
        return sum(x if x >= 0 else -2 * x for x in late)

    settled = min(combinations(times, min(len(taken), len(times))), key=apart)
    return [t for t in times if t not in settled][len(doses) - len(taken):]


def next_due(med: Med, tz: ZoneInfo, until: datetime = datetime.max) -> tuple[date | None, date]:
    """For a medication taken every few days: the last day it was taken, and the first day to
    ask again. Records after ``until``, a time on the clock, are left out."""
    last = max((dose_day(d, med.times) for d in med.counted if d.at <= until), default=None)
    due = max(med.start, last + med.every * DAY) if last else med.start
    # a time added after it had passed does not ring that day: start on a day that rings
    rings_from = []
    for hhmm, since in med.times.items():
        day = since.astimezone(tz).date()
        rings_from.append(day if slot_moment(day, hhmm, tz) >= since else day + DAY)
    return last, max(due, min(rings_from, default=due))


def open_slots(med: Med, days: Iterable[date], today: date, tz: ZoneInfo,
               until: datetime = datetime.max) -> list[Slot]:
    """The slots of one medication on these local days that still wait.

    Each record settles one time of the day it counts for, however early it is. After a dose,
    whatever was still open before it no longer waits; doses after ``until``, a time on the
    clock, do not do that.
    """
    counts_for = {d.id: dose_day(d, med.times) for d in med.counted}
    tied = {entry: day for (day, _), entry in med.answered.items()}
    # a record that a popup wrote on its own day has settled that popup and nothing else
    loose = [d for d in med.counted if tied.get(d.id) != counts_for[d.id]]
    latest = max((d.at for d in loose if d.at <= until), default=datetime.min)
    last = due = None
    if med.every > 1:
        last, due = next_due(med, tz, until)

    out = []
    for day in days:
        if due and day != last and not due <= day <= today:  # asked every day until it is taken
            ahead = (day - max(due, today)).days
            if ahead < 0 or ahead % med.every:
                continue
        times = sorted(t for t in med.times if (day, t) not in med.answered)
        for hhmm in still_open(times, day, [d for d in loose if counts_for[d.id] == day]):
            at = slot_moment(day, hhmm, tz)
            if at >= med.times[hhmm] and wall(day, hhmm) >= latest:
                out.append(Slot(med, day, hhmm, at, again=bool(due) and due < day <= today))
    return out


# ---------------------------------------------------------------- water

@dataclass(frozen=True)
class Cup:
    day: date
    at: datetime | None             # when it was drunk (UTC), if that is known


def cup(day: date, hhmm: str | None, written: datetime, tz: ZoneInfo) -> Cup:
    """A water record. One tap writes no time, so then it is the moment it was written down,
    if that was on the day it is for."""
    if hhmm:
        return Cup(day, slot_moment(day, hhmm, tz).astimezone(timezone.utc))
    return Cup(day, written if written.astimezone(tz).date() == day else None)


@dataclass(frozen=True)
class Water:
    """How water reminders are set, and what was drunk lately."""
    id: str                         # of the item
    on: bool
    every: timedelta                # after the last cup
    start: str                      # HH:MM: the window opens
    stop: str                       # and closes; at or before start = after midnight
    goal: int                       # cups a day; 0 = no end
    since: datetime                 # when any of the above was last changed (not the goal)
    cups: tuple[Cup, ...] = ()
    skips: tuple[datetime, ...] = ()                # when 跳过 was pressed
    answered: frozenset[datetime] = frozenset()     # rings a button was pressed for


@dataclass(frozen=True)
class Ring:
    at: datetime                    # UTC
    until: datetime                 # the next one comes, or the window closes
    cups: int                       # drunk so far on the day its window belongs to


def rings(water: Water, now: datetime, tz: ZoneInfo) -> list[Ring]:
    """The water reminders from now on, and the one that is due now, if any.

    The first comes ``every`` after the last cup, then one more each ``every``. One that would
    fall outside the window comes when it opens again. A day that has its cups is quiet.
    """
    if not water.on:
        return []
    overnight = water.stop <= water.start  # the window runs past midnight, and so does its day
    all_day = water.stop == water.start    # and never really closes

    def window_day(cup: Cup) -> date:
        early = overnight and cup.at is not None and cup.at < slot_moment(cup.day, water.stop, tz)
        return cup.day - DAY if early else cup.day

    drunk = Counter(map(window_day, water.cups))
    known = [t for t in (water.since, *(c.at for c in water.cups if c.at), *water.skips) if t <= now]
    # all of this in UTC: two hours stay two hours when the clocks change
    at = (max(known, default=water.since) + water.every).replace(second=0, microsecond=0)
    today = now.astimezone(tz).date()
    # from the last cup on, however long ago, or the rings would shift from one day to the next
    first = min(at.astimezone(tz).date(), today) - DAY
    out = []
    for day in (first + k * DAY for k in range((today - first).days + 2)):
        at = max(at, slot_moment(day, water.start, tz).astimezone(timezone.utc))
        close = slot_moment(day + DAY if overnight else day, water.stop, tz).astimezone(timezone.utc)
        if water.goal and drunk[day] >= water.goal:
            continue
        while at < close and at <= now + WATER_HORIZON:
            ring = Ring(at, at + water.every if all_day else min(at + water.every, close), drunk[day])
            if ring.until > now:
                out.append(ring)
            at += water.every
    return out


# ---------------------------------------------------------------- the feed

def name_list(names: list[str]) -> str:
    text = "、".join(names)
    kept, tail = len(names), f" 等 {len(names)} 样"
    while len(text) > MAX_BODY:
        kept -= 1
        text = "、".join(names[:kept]) + tail
    return text


def med_reminder(group: list[Slot]) -> dict:
    s = group[0]
    return {
        "id": f"med.{s.day:%Y%m%d}.{s.time.replace(':', '')}",
        "at": s.at.isoformat(),
        "title": "该吃药了",
        "body": name_list([s.med.name + ("（上次没记）" if s.again else "") for s in group]),
        "actions": MED_ACTIONS,
        "late": MED_LATE,
    }


def water_reminder(ring: Ring, water: Water, tz: ZoneInfo) -> dict:
    cups = f"{ring.cups} / {water.goal}" if water.goal else f"{ring.cups}"
    return {
        "id": f"water.{ring.at:%Y%m%d.%H%M}",
        "at": ring.at.astimezone(tz).isoformat(),
        "title": "该喝水了",
        "body": f"今天 {cups} 杯" if ring.cups else "今天还没喝",
        "actions": WATER_ACTIONS,
        "late": (ring.until - ring.at) // timedelta(minutes=1),
    }


def badge(waiting: int, cups: int) -> dict | None:
    """The line on the desk's home page. A count above 0 lights its dot."""
    if waiting:
        return {"count": waiting, "text": f"{waiting} 样还没记"}
    if cups:
        return {"count": 0, "text": f"今天 {cups} 杯水"}
    return None


def feed(meds: Iterable[Med], water: Water | None, now: datetime, tz: ZoneInfo) -> dict:
    """Everything the desk syncs. ``meds`` and ``water`` are only what is visible; ``now`` is UTC."""
    now = now.replace(microsecond=0)
    through = now + HORIZON
    today = now.astimezone(tz).date()
    last = through.astimezone(tz).date()
    days = [today + k * DAY for k in range(-1, (last - today).days + 1)]
    slots = [s for m in meds for s in open_slots(m, days, today, tz) if now - KEEP <= s.at <= through]

    groups: dict[tuple[date, str], list[Slot]] = {}
    for s in slots:
        groups.setdefault((s.day, s.time), []).append(s)
    # timestamp(): two datetimes that share a time zone compare by wall clock, not by moment
    listed = [(g[0].at.timestamp(), 0, med_reminder(g)) for g in groups.values()]
    if water:
        listed += [(r.at.timestamp(), 1, water_reminder(r, water, tz)) for r in rings(water, now, tz)]
    listed.sort(key=lambda x: (x[0], x[1], x[2]["id"]))
    if len(listed) > MAX_REMINDERS:
        # the desk takes a missing reminder up to "through" as cancelled: stop short of the first one left out
        through = datetime.fromtimestamp(listed[MAX_REMINDERS][0] - 1, timezone.utc)

    return {
        "spec": 1,
        "name": "healthy",
        "through": through.isoformat(),
        "reminders": [r for _, _, r in listed[:MAX_REMINDERS]],
        "badge": badge(sum(s.at <= now for s in slots), sum(c.day == today for c in water.cups) if water else 0),
        "windows": WINDOWS,
        "next": NEXT_SYNC,
    }


# ---------------------------------------------------------------- buttons

@dataclass(frozen=True)
class Press:
    """What a pressed button comes to: the answer, and what to write down."""
    result: str                     # "ok", "stale" or "refused"
    settled: tuple[tuple[str, date, str], ...] = ()  # (item id, date, HH:MM) as in the reminder's id
    status: str | None = None       # "taken" (write a record for each) or "skipped"
    at: datetime | None = None      # when it was pressed, in the caller's time zone


def parse_reminder(value: Any) -> tuple[str, date, str] | None:
    """A reminder id back to (class, date, HH:MM)."""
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
        at = at.astimezone(tz) if at is not None and at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None
    return at if at is not None and 2000 <= at.year < 2100 else None


def press(act: dict, meds: Iterable[Med], water: Water | None, tz: ZoneInfo) -> Press:
    """What one pressed button means. The order of the checks is the spec's table.
    ``meds`` and ``water`` are only what is visible."""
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
    group = [m for m in meds if hhmm in m.times] if cls == "med" else [water] if water else []
    if not group:  # the time is gone, or everything that had it is hidden
        return Press("stale")
    if action in ("pick", "ok"):  # seen, nothing recorded: the group keeps waiting
        return Press("ok")
    if cls == "med":
        # as things stood when it was pressed: it can arrive days later, after other doses
        settled = [s.med.id for m in group for s in open_slots(m, [day], at.date(), tz, at.replace(tzinfo=None))
                   if s.time == hhmm]
    else:
        # a cup written down since the popup came has already answered it
        ring = slot_moment(day, hhmm, timezone.utc)
        answered = ring in water.answered or any(c.at and ring <= c.at <= at for c in water.cups)
        settled = [] if answered else [water.id]
    return Press("ok", tuple((item_id, day, hhmm) for item_id in settled),
                 "skipped" if action == "skip" else "taken", at)
