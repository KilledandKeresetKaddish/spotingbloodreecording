"""After 「挑着记」, what is still not recorded rings again. The desk never rings twice for an id
that it has an answer for, so the rest has to come under a new one, and a while later: it is
being ticked one by one in the small window. All names and dates are made up."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from test_desk import (
    SHANGHAI, TORONTO, add_med, at, bodies, client, clock, db, entries, get_feed, record, rows,
)
from test_late_and_restored import popup, send, written
from test_window import skip, take

ONE = "med.20300301.1300"


class Desk:
    """What the desk does with the list: an id that was answered never rings again, and one
    that is there rings once its time has come."""

    def __init__(self, client, clock):
        self.client, self.clock, self.answered, self.keys = client, clock, set(), 0

    def ringing(self, now):
        self.clock.now = at(now)
        return {r["id"]: r["body"] for r in get_feed(self.client)["reminders"] if r["id"].startswith("med.")
                and r["id"] not in self.answered and datetime.fromisoformat(r["at"]) <= self.clock.now}

    def press(self, reminder_id, action="pick"):
        shown = popup(self.client, reminder_id)
        self.keys += 1
        pressed = f"{self.clock.now.astimezone(ZoneInfo("Asia/Shanghai")):%Y-%m-%d %H:%M}"
        assert send(self.client, shown, pressed, action, key=f"k{self.keys}") == "ok"
        self.answered.add(reminder_id)
        return shown


@pytest.fixture
def desk(client, clock):
    clock.now = at("2030-03-01 08:00")
    return Desk(client, clock)


def test_the_other_one_rings_again(client, desk, db):
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:00")
    assert desk.ringing("2030-03-01 13:05") == {ONE: "药物A、药物B"}
    desk.press(ONE)
    take(client, a, ONE, "2030-03-01", "13:05")
    for quiet in ("13:05", "13:06", "13:20", "13:35"):
        assert desk.ringing(f"2030-03-01 {quiet}") == {}
    assert get_feed(client)["badge"] == {"count": 1, "text": "1 样还没记"}  # the home page says so all along
    assert desk.ringing("2030-03-01 13:36") == {f"{ONE}.2": "药物B"}
    # picked again and still not taken: again half an hour later, as often as it takes
    desk.press(f"{ONE}.2")
    assert desk.ringing("2030-03-01 14:06") == {}
    assert desk.ringing("2030-03-01 14:07") == {f"{ONE}.3": "药物B"}
    desk.press(f"{ONE}.3", "taken")
    assert desk.ringing("2030-03-01 20:00") == {}
    assert [(e[0], e[2]) for e in written(db)] == [(a, "13:05"), (b, "14:07")]


def test_all_of_them_ticked_in_the_window(client, desk):
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:00")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    take(client, a, ONE, "2030-03-01", "13:05")
    skip(client, b, ONE)
    assert desk.ringing("2030-03-01 14:30") == {}


def test_nothing_ticked_in_the_window(client, desk):
    add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:00")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    assert desk.ringing("2030-03-01 13:36") == {f"{ONE}.2": "药物A、药物B"}


def test_two_times_that_wait_together(client, desk):
    """Put off until both were there: two popups, and picking on one says nothing about the other."""
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:30")
    two = "med.20300301.1330"
    assert desk.ringing("2030-03-01 13:40") == {ONE: "药物A", two: "药物B"}
    desk.press(ONE)
    take(client, a, ONE, "2030-03-01", "13:40")
    assert desk.ringing("2030-03-01 13:41") == {two: "药物B"}
    desk.press(two)  # both picked, only one taken
    assert desk.ringing("2030-03-01 13:42") == {}
    assert desk.ringing("2030-03-01 14:12") == {f"{two}.2": "药物B"}


def test_the_list_keeps_its_order(client, desk):
    """By when they ring: the desk takes what is missing up to "through" as cancelled."""
    add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:20")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    moments = [datetime.fromisoformat(r["at"]) for r in get_feed(client)["reminders"]]
    assert moments == sorted(moments)
    assert list(bodies(client))[:2] == ["med.20300301.1320", f"{ONE}.2"]


def test_the_same_popup_on_a_second_computer(client, clock, desk):
    add_med(client, "药物A", "13:00")
    desk.ringing("2030-03-01 13:05")
    shown = desk.press(ONE)
    desk.ringing("2030-03-01 13:30")
    assert send(client, shown, "2030-03-01 13:30", "pick", key="other") == "ok"
    assert popup(client, f"{ONE}.2")["at"] == "2030-03-01T13:35:30+08:00"  # as the first one put it off
    # and the same press, sent again, puts off nothing either
    desk.press(f"{ONE}.2")
    again = popup(client, f"{ONE}.3")
    clock.now = at("2030-03-01 13:50")
    assert send(client, shown, "2030-03-01 13:05", "pick", key="k1") == "ok"
    assert popup(client, f"{ONE}.3") == {**again, "rev": popup(client, f"{ONE}.3")["rev"]}


@pytest.mark.parametrize("pressed, arrives, rings", [
    ("13:05", "13:20", "13:35:30"),     # offline for a while: counted from the press
    ("13:05", "19:00", "19:00:30"),     # for longer than that: when it arrives, not silently in the past
    ("15:00", "13:05", "13:35:30"),     # a computer whose clock is ahead
])
def test_a_press_that_arrives_later(client, clock, desk, pressed, arrives, rings):
    add_med(client, "药物A", "13:00")
    clock.now = at("2030-03-01 13:04")
    shown = popup(client, ONE)
    clock.now = at(f"2030-03-01 {arrives}")
    assert send(client, shown, f"2030-03-01 {pressed}", "pick") == "ok"
    assert popup(client, f"{ONE}.2")["at"] == f"2030-03-01T{rings}+08:00"


@pytest.mark.parametrize("minute", ["13:00", "13:15", "14:00"])
def test_taken_on_the_one_that_came_again(client, desk, db, minute):
    """The id says 13:00 and the popup rang at another time: that is no other time zone."""
    a = add_med(client, "药物A", "13:00", default_value=2.5)
    desk.ringing(f"2030-03-01 {minute}")
    desk.press(ONE)
    desk.ringing("2030-03-01 15:00")
    desk.press(f"{ONE}.2", "taken")
    assert entries(db) == [(a, "2030-03-01", "15:00", 2.5, None, None, "manual")]
    assert rows(db, "SELECT item_id, date, time, status FROM reminder_done") == [(a, "2030-03-01", "13:00", "taken")]
    assert list(bodies(client))[0] == "med.20300302.1300"


def test_taken_elsewhere_closes_the_one_that_came_again(client, desk):
    a = add_med(client, "药物A", "13:00")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    assert desk.ringing("2030-03-01 13:40") == {f"{ONE}.2": "药物A"}
    record(client, a, "2030-03-01", "13:40")  # on the phone
    assert desk.ringing("2030-03-01 13:41") == {}


def test_seen_from_another_time_zone(client, desk):
    """The moment stays the same one, and the id stays what the clock says there."""
    add_med(client, "药物A", "13:00")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    there = [r for r in get_feed(client, TORONTO)["reminders"] if r["id"] == f"{ONE}.2"]
    assert [r["at"] for r in there] == ["2030-03-01T00:35:30-05:00"]


def test_the_next_day_starts_anew(client, desk):
    add_med(client, "药物A", "13:00")
    desk.ringing("2030-03-01 13:05")
    desk.press(ONE)
    assert popup(client, "med.20300302.1300")["at"] == "2030-03-02T13:00:00+08:00"
    assert set(desk.ringing("2030-03-02 13:30")) == {"med.20300302.1300"}


@pytest.mark.parametrize("sent_from", [SHANGHAI, TORONTO])  # the press can arrive after a flight
def test_a_dose_on_the_phone_is_not_recorded_twice(client, clock, desk, db, sent_from):
    """Read as a time zone, 13:00 that rings at 15:10 would put the press before that dose."""
    a = add_med(client, "药物A", "13:00", "14:30")
    desk.ringing("2030-03-01 14:40")
    desk.press(ONE)
    clock.now = at("2030-03-01 15:12")
    shown = popup(client, f"{ONE}.2")
    clock.now = at("2030-03-01 15:15")
    record(client, a, "2030-03-01", "15:15")
    clock.now = at("2030-03-01 15:20")
    assert send(client, shown, "2030-03-01 15:20", key="late", headers=sent_from) == "ok"
    assert len(entries(db)) == 1
