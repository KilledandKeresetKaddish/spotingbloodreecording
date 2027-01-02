"""Reminders for 小修桌面: the feed it syncs, and what a pressed popup button means.
Pure functions, no database, no HTTP.

The rules are in SPEC.md, section 「小修桌面」. Words used here:

- A reminder time is an HH:MM on a medication. It counts from the moment it was added,
  never for anything before that.
- A slot is one occurrence of it: (medication, local date, HH:MM). Whether a slot still
  waits is worked out from the records each time. Only a pressed popup button is
  remembered, because it answers exactly the slot on the popup.
- A group is every slot at the same date and time. One group is one popup.
- A rev says when a popup was synced and what its button will record. The desk hands it
  back with the press.
- A ring is one water reminder: so many hours after the last cup, inside a daily window.

The server does not know which time zone the user is in. Every call gets it from
the computer that asks, and nothing here keeps it.
"""

from __future__ import annotations

import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from hashlib import sha256
from itertools import combinations
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY = timedelta(days=1)
LONG_AGO = datetime.fromtimestamp(0, timezone.utc)

MAX_TIMES = 6                       # reminder times on one medication
MAX_EVERY = 99                      # days from one dose to the next
NIGHT_ENDS = "05:00"                # before this, a dose or a reminder time can belong to the night before
HORIZON = 7 * DAY                   # how far ahead the feed goes
WATER_HORIZON = DAY                 # water changes with every cup, so less is enough
KEEP = DAY                          # how long an unhandled slot stays after its time
MAX_REMINDERS = 200                 # the most the desk takes in one feed
MAX_BODY = 120                      # characters the desk shows under a popup's title
MAX_REV = 64                        # characters it keeps of a rev
NEXT_SYNC = 300                     # seconds

MED_LATE = 240                      # minutes a popup may come late, after the computer was off
ASK_AGAIN = timedelta(minutes=30)   # after 「挑着记」, until what is still not recorded rings again
WINDOW = {"id": "today", "name": "吃药喝水", "path": "/desk/today.html", "width": 320, "height": 440}
MED_ACTIONS = [{"id": "taken", "label": "都吃了"}, {"id": "pick", "label": "挑着记", "open": WINDOW["id"]}]
WATER_ACTIONS = [{"id": "drink", "label": "喝了 +1"}, {"id": "skip", "label": "跳过"}]
ACCEPTS = {"med": ("taken", "pick", "ok"), "water": ("drink", "skip", "ok")}  # buttons the server takes

REMINDER_RE = re.compile(r"(med|water)\.(20[0-9]{2})([0-9]{2})([0-9]{2})\.([0-9]{2})([0-9]{2})(?:\.([0-9]{1,3}))?")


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
    written: datetime = LONG_AGO    # when it was written down (UTC)

    @property
    def at(self) -> datetime:       # on the clock; without a time, the start of its day
        return wall(self.day, self.time or "00:00")


@dataclass(frozen=True)
class Med:
    id: str
    name: str
    times: dict[str, datetime]      # HH:MM -> when it was added (UTC)
    doses: tuple[Dose, ...] = ()
    # slots answered on a popup or in the small window, and the record that wrote (None: 不吃)
    answered: dict[tuple[date, str], int | None] = field(default_factory=dict)
    every: int = 1                  # days from one dose to the next
    # only for every > 1: the first day to ask, as it was set, and the newest record
    # there was then. Only later records move the day on.
    start: date | None = None
    after: int = 0
    amount: float = 1               # what one tap records
    hidden: bool = False            # it, or its category

    @property
    def counted(self) -> list[Dose]:
        """The records that decide which slots still wait.

        A popup's button, or a row of the small window, answers its own slot. For a daily
        medication the record then does nothing else: pressed the next morning, it must not
        use up that day's reminder too.
        Taken every few days, what counts is the day it was really taken. Records from before
        the next day was set neither move that day nor settle it, only the days before it.
        """
        if self.every > 1:
            return [d for d in self.doses if d.id > self.after or dose_day(d, self.times) < self.start]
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
    ask again. Records after ``until``, a time on the clock, are left out. A day with a 「不吃」
    counts like one it was taken on."""
    taken = [(dose_day(d, med.times), d.id > med.after) for d in med.counted if d.at <= until]
    taken += [(day, day >= med.start) for (day, _), entry in med.answered.items() if entry is None]
    last = max((day for day, _ in taken), default=None)
    moved = max((day for day, later in taken if later), default=None)
    due = max(med.start, moved + med.every * DAY) if moved else med.start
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


def waiting(med: Med, now: datetime, tz: ZoneInfo) -> list[Slot]:
    """The slots that are due and still wait, at most a day old, earliest first."""
    today = now.astimezone(tz).date()
    return [s for s in open_slots(med, [today - DAY, today], today, tz) if now - KEEP <= s.at <= now]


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
    amount: float = 1                               # of one cup, in ml


@dataclass(frozen=True)
class Ring:
    at: datetime                    # UTC
    until: datetime                 # the next one comes, or the window closes
    cups: int                       # drunk so far on the day its window belongs to


def rings(water: Water, now: datetime, tz: ZoneInfo) -> list[Ring]:
    """The water reminders from now on, and the one that is due now, if any.

    The first comes ``every`` after the last cup, then one more each ``every``. One that would
    fall outside the window comes when it opens again. A day that has its cups is quiet, and
    so is a ring that was answered, even by a computer whose clock is ahead of this one.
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
            if ring.until > now and ring.at not in water.answered:
                out.append(ring)
            at += water.every
    return out


# ---------------------------------------------------------------- the feed

def reminder_id(cls: str, day: date, hhmm: str) -> str:
    """What parse_reminder reads: the local date and time of a group of medications, or those of
    a water ring in UTC."""
    return f"{cls}.{day:%Y%m%d}.{hhmm.replace(':', '')}"


def next_popup(first: str, popups: dict[str, int]) -> str:
    """The id for what still waits. The desk never rings again for an id it has an answer for,
    so when a popup was answered and something still waits, or waits again, that comes as the
    next one. ``popups``: the id of the first popup -> the number of the last one answered."""
    answered = popups.get(first, 0)
    return f"{first}.{answered + 1}" if answered else first


def asked_again(pressed: datetime, now: datetime) -> datetime:
    """When the popup after a 「挑着记」 rings. Not at once: the rest is being ticked one by one in
    the small window. A press that arrives later than that rings when it arrives.
    Never on a whole minute, which is how zone_of tells it from a time of day."""
    return max(min(pressed, now) + ASK_AGAIN, now).replace(second=30, microsecond=0)


def tag(item_id: str) -> bytes:
    """Three bytes that stand for an item."""
    return sha256(item_id.encode()).digest()[:3]


def make_rev(items: list[Med | Water], now: datetime) -> str | None:
    """When a popup was synced and what its button will record: a tag and an amount for each
    item. None when that does not fit: about 9 amounts like "1", 6 like "2.5". Encoded,
    because amounts are not for the desk to read."""
    listed = b"\n".join(tag(x.id) + b"%.15g" % x.amount for x in items)
    text = urlsafe_b64encode(int(now.timestamp()).to_bytes(4, "big") + listed).decode()
    return text if len(text) <= MAX_REV else None


def read_rev(value: Any) -> tuple[datetime, dict[bytes, float]] | None:
    """A rev back to the moment of the sync and {tag: amount}. None when the popup had no rev;
    one with too many to name, or not made here, gives no tags that an item has."""
    if not isinstance(value, str):
        return None
    try:
        raw = urlsafe_b64decode(value)
        listed = {m[1]: float(m[2]) for m in re.finditer(rb"(?s)(...)([^\n]*)\n?", raw[4:])}
    except ValueError:
        return LONG_AGO, {}
    return datetime.fromtimestamp(int.from_bytes(raw[:4], "big"), timezone.utc), listed


def name_list(names: list[str]) -> str:
    text = "、".join(names)
    kept, tail = len(names), f" 等 {len(names)} 样"
    while len(text) > MAX_BODY:
        kept -= 1
        text = "、".join(names[:kept]) + tail
    return text


def med_reminder(group: list[Slot], now: datetime, popups: dict[str, int], at: datetime) -> dict:
    s = group[0]
    names = [s.med.name + ("（上次没记）" if s.again else "") for s in group]
    body = name_list(names)
    # one click for all of them only if the popup names every one of them and its rev can say
    # what was confirmed; otherwise just 「挑着记」
    rev = make_rev([s.med for s in group], now) if body == "、".join(names) else None
    return {
        "id": next_popup(reminder_id("med", s.day, s.time), popups),
        "rev": rev or make_rev([], now),
        "at": at.isoformat(),
        "title": "该吃药了",
        "body": body,
        "actions": MED_ACTIONS if rev else MED_ACTIONS[1:],
        "open": WINDOW["id"],
        "late": MED_LATE,
    }


def water_reminder(ring: Ring, water: Water, tz: ZoneInfo, now: datetime, popups: dict[str, int]) -> dict:
    cups = f"{ring.cups} / {water.goal}" if water.goal else f"{ring.cups}"
    return {
        "id": next_popup(reminder_id("water", ring.at.date(), f"{ring.at:%H:%M}"), popups),
        "rev": make_rev([water], now),
        "at": ring.at.astimezone(tz).isoformat(),
        "title": "该喝水了",
        "body": f"今天 {cups} 杯" if ring.cups else "今天还没喝",
        "actions": WATER_ACTIONS,
        "open": WINDOW["id"],
        "late": (ring.until - ring.at) // timedelta(minutes=1),
    }


def badge(waiting: int, cups: int) -> dict | None:
    """The line on the desk's home page. A count above 0 lights its dot."""
    if waiting:
        return {"count": waiting, "text": f"{waiting} 样还没记"}
    if cups:
        return {"count": 0, "text": f"今天 {cups} 杯水"}
    return None


def feed(meds: Iterable[Med], water: Water | None, now: datetime, tz: ZoneInfo, popups: dict[str, int],
         again: dict[str, datetime]) -> dict:
    """Everything the desk syncs. ``meds`` and ``water`` are only what is visible; ``now`` is UTC;
    ``popups``: see next_popup. ``again``: the id of a first popup -> see asked_again."""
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
    listed = []
    for (day, hhmm), g in groups.items():
        at = again.get(reminder_id("med", day, hhmm), g[0].at).astimezone(tz)
        listed.append((at.timestamp(), 0, med_reminder(g, now, popups, at)))
    if water:
        listed += [(r.at.timestamp(), 1, water_reminder(r, water, tz, now, popups)) for r in rings(water, now, tz)]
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
        "windows": [WINDOW],
        "next": NEXT_SYNC,
    }


# ---------------------------------------------------------------- buttons

@dataclass(frozen=True)
class Press:
    """What a pressed button comes to: the answer, and what to write down."""
    result: str                     # "ok", "stale" or "refused"
    settled: tuple[tuple[str, date, str, float], ...] = ()  # (item id, date, HH:MM as in the reminder's id, amount)
    status: str | None = None       # "taken" (write a record for each) or "skipped"
    at: datetime | None = None      # when it was pressed, by the clocks where that was


def parse_reminder(value: Any) -> tuple[str, date, str, int] | None:
    """A reminder id back to (class, date, HH:MM, which popup of that group)."""
    m = REMINDER_RE.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        return None
    cls, *numbers = m.groups(default="1")
    year, month, day, hour, minute, number = map(int, numbers)
    try:
        return cls, date(year, month, day), time(hour, minute).isoformat("minutes"), number
    except ValueError:
        return None


def parse_moment(value: Any, tz: ZoneInfo) -> datetime | None:
    """An ISO time that names its own time zone, by the clocks there: +00:00 is a place too.
    One that ends in Z is a plain UTC stamp and does not say where it was: by the caller's clocks."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
        if at is not None and value.endswith("Z"):
            at = at.astimezone(tz)
    except (ValueError, OverflowError):
        return None
    return at if at is not None and at.tzinfo and 2000 <= at.year < 2100 else None


def zone_of(day: date, hhmm: str, due: datetime | None, pressed: datetime, tz: ZoneInfo) -> tzinfo:
    """Where the computer was when a medication's popup was synced: its id says what the clocks
    there showed at the moment it was due. The press can arrive from somewhere else.
    One that was asked again rang at another moment, which says nothing about that: for it, by
    the clocks where it was pressed."""
    if due and due.second:
        return pressed.tzinfo
    ahead = wall(day, hhmm) - due.astimezone(timezone.utc).replace(tzinfo=None) if due else None
    return timezone(ahead) if ahead is not None and abs(ahead) <= timedelta(hours=14) else tz


def as_shown(med: Med, day: date, hhmm: str, synced: datetime, tz: tzinfo) -> Med:
    """A medication, with what was set when this slot's popup was synced, for the press on it.
    What an earlier popup's button wrote down since was about that dose and does not answer
    this one, nor does a 「不吃」 of another day."""
    answered = {slot: entry for slot, entry in med.answered.items() if entry is not None or slot[0] == day}
    med = replace(med, times={**med.times, hhmm: LONG_AGO}, answered=answered)
    pressed = set(answered.values())
    before = tuple(d for d in med.doses if d.written < synced)
    since = tuple(d for d in med.doses
                  if d.written >= synced and (d.id not in pressed or dose_day(d, med.times) >= day))
    if any(s.time == hhmm for s in open_slots(replace(med, doses=before), [day], day, tz)):
        return replace(med, doses=before + since)
    # The popup was there, so what was set then is not known here: a server that was set up from
    # another file. Due that day all the same, and only what was written since can answer it.
    return replace(med, doses=since, start=day)


def press(act: dict, meds: Iterable[Med], water: Water | None, tz: ZoneInfo) -> Press:
    """What one pressed button means. The order of the checks is the spec's table.
    ``meds`` are all of them, as they were set when the popup was synced; ``water`` is None
    while it is hidden.

    A press can arrive days later, after changes made elsewhere. The popup's rev says what
    was confirmed, so exactly that is recorded: nothing more, nothing less, and as much.
    """
    action = act.get("action")
    if action == "later":  # snoozing is the desk's own business
        return Press("ok")
    target = parse_reminder(act.get("reminder"))
    if target is None:
        return Press("refused")
    cls, day, hhmm, _ = target
    if action not in ACCEPTS[cls]:
        return Press("refused")
    at = parse_moment(act.get("at"), tz)
    if at is None:
        return Press("refused")
    rev = read_rev(act.get("rev"))
    if rev and not rev[1] and action in ("pick", "ok"):  # one with too many to name, only looked at
        rev = None
    there = zone_of(day, hhmm, parse_moment(act.get("due"), tz), at, tz)
    group: list = [water] if water else []
    if cls == "med" and rev:
        group = [as_shown(m, day, hhmm, rev[0], there) for m in meds]
    elif cls == "med":  # a popup from before 0.3.1: as things are now
        group = [m for m in meds if hhmm in m.times and not m.hidden]
    if rev:
        group = [replace(x, amount=rev[1][tag(x.id)]) for x in group if tag(x.id) in rev[1]]
    if not group:  # nothing that was on the popup is there any more
        return Press("stale")
    if action in ("pick", "ok"):  # seen, nothing recorded: the group keeps waiting
        return Press("ok", at=at)
    if cls == "med":  # as things stood when it was pressed, not after later doses
        clock = at.astimezone(there).replace(tzinfo=None)
        settled = [s.med for m in group for s in open_slots(m, [day], clock.date(), there, clock) if s.time == hhmm]
    else:
        # a cup written down since the popup came has already answered it
        ring = slot_moment(day, hhmm, timezone.utc)
        answered = ring in water.answered or any(c.at and ring <= c.at <= at for c in water.cups)
        settled = [] if answered else group
    return Press("ok", tuple((x.id, day, hhmm, x.amount) for x in settled),
                 "skipped" if action == "skip" else "taken", at)
