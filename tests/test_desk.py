"""Reminders for 小修桌面. B1–B30 are the numbers in the spec's checklist; B15, B18 and the
/api/desk/today half of B6 are in test_window.py. All names and dates are made up."""

import json
import socket
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import desk, main
from app.main import create_app

SHANGHAI = {"X-Tz": "Asia/Shanghai"}
TORONTO = {"X-Tz": "America/Toronto"}


def at(text: str, tz: str = "Asia/Shanghai") -> datetime:
    """A local wall-clock time as the UTC moment."""
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)


class Clock:
    now = at("2030-02-20 12:00")

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(main, "utc_now", c)
    return c


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def client(db, clock):
    with TestClient(create_app(db)) as c:
        yield c


def set_times(client, item_id, *times, headers=SHANGHAI, **more):
    r = client.put(f"/api/items/{item_id}/reminders", json={"times": list(times), **more}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def remind_water(client, **settings):
    """Turn water reminders on: every 2 hours from 10:00 to 22:00 unless told otherwise."""
    names = {"every": "water_every", "start": "water_from", "stop": "water_to", "goal": "water_goal"}
    body = {"water_remind": 1, **{names[k]: v for k, v in settings.items()}}
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200, r.text


def add_med(client, name="药物A", *times, **more):
    r = client.post("/api/items", json={"category_id": "meds", "name": name, "kind": "medication", **more})
    assert r.status_code == 201, r.text
    if times:
        set_times(client, r.json()["id"], *times)
    return r.json()["id"]


def record(client, item_id, day, hhmm=None, headers=None, **more):
    r = client.post("/api/entries", json={"date": day, "item_id": item_id, "time": hhmm, **more}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def get_feed(client, headers=SHANGHAI):
    r = client.get("/api/desk", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def bodies(client, headers=SHANGHAI):
    return {r["id"]: r["body"] for r in get_feed(client, headers)["reminders"]}


def waters(client, headers=SHANGHAI):
    return [r for r in get_feed(client, headers)["reminders"] if r["id"].startswith("water")]


def press(client, action, reminder, key="k1", pressed="2030-03-01T13:38:00+08:00", headers=SHANGHAI, **more):
    act = {"key": key, "reminder": reminder, "action": action, "at": pressed, "due": None, "rev": None, **more}
    return client.post("/api/desk/act", json=act, headers=headers)


def rows(db, sql, *args):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def dump(db, *without):
    conn = sqlite3.connect(db)
    try:
        return [line for line in conn.iterdump() if not any(f'"{t}"' in line for t in without)]
    finally:
        conn.close()


def config_item(client, item_id, headers=SHANGHAI):
    cats = client.get("/api/config", headers=headers).json()["categories"]
    return next(i for c in cats for i in c["items"] if i["id"] == item_id)


# ---------------------------------------------------------------- the feed

def test_feed_format(client, clock):  # B1
    clock.now = at("2030-02-28 23:00")
    add_med(client, "药物A", "13:00")
    add_med(client, "药物B", "13:00")
    add_med(client, "药物C", "22:00")
    record(client, "water", "2030-03-01")
    record(client, "water", "2030-03-01")
    clock.now = at("2030-03-01 13:20") + timedelta(microseconds=250)

    r = client.get("/api/desk", headers=SHANGHAI)
    assert r.headers["content-type"] == "application/json" and r.headers["cache-control"] == "no-store"
    data = r.json()
    assert set(data) == {"spec", "name", "through", "reminders", "badge", "windows", "next"}
    assert (data["spec"], data["name"], data["next"]) == (1, "healthy", 300)
    assert data["through"] == "2030-03-08T05:20:00+00:00"
    assert data["badge"] == {"count": 2, "text": "2 样还没记"}
    assert data["windows"] == [{"id": "today", "name": "吃药喝水", "path": "/desk/today.html", "width": 320, "height": 440}]
    more = {"actions": [{"id": "taken", "label": "都吃了"}, {"id": "pick", "label": "挑着记", "open": "today"}],
            "open": "today", "late": 240}
    assert all(1 <= len(r.pop("rev")) <= 64 for r in data["reminders"])  # what is in it: see "a press that arrives late"
    assert data["reminders"][:3] == [
        {"id": "med.20300301.1300", "at": "2030-03-01T13:00:00+08:00", "title": "该吃药了", "body": "药物A、药物B", **more},
        {"id": "med.20300301.2200", "at": "2030-03-01T22:00:00+08:00", "title": "该吃药了", "body": "药物C", **more},
        {"id": "med.20300302.1300", "at": "2030-03-02T13:00:00+08:00", "title": "该吃药了", "body": "药物A、药物B", **more},
    ]
    assert data["reminders"][-1]["id"] == "med.20300308.1300"  # as far as "through"

    clock.now = at("2030-03-01 13:20")
    remind_water(client, goal=8)
    ring = waters(client)[0]
    assert 1 <= len(ring.pop("rev")) <= 64
    assert ring == {
        "id": "water.20300301.0720", "at": "2030-03-01T15:20:00+08:00", "title": "该喝水了", "body": "今天 2 / 8 杯",
        "actions": [{"id": "drink", "label": "喝了 +1"}, {"id": "skip", "label": "跳过"}], "open": "today", "late": 120}


def test_medication_comes_first_at_the_same_moment(client, clock):
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    add_med(client, "药物A", "13:00")
    assert list(bodies(client))[:2] == ["med.20300301.1300", "water.20300301.0500"]


def test_feed_follows_the_callers_time_zone(client, clock):  # B2
    add_med(client, "药物A", "16:00")
    clock.now = datetime(2030, 3, 1, 20, 0, tzinfo=timezone.utc)  # 04:00 on the 2nd in Shanghai, 15:00 on the 1st in Toronto

    def upcoming(headers):
        return next(r for r in get_feed(client, headers)["reminders"] if datetime.fromisoformat(r["at"]) > clock.now)

    assert (upcoming(SHANGHAI)["id"], upcoming(SHANGHAI)["at"]) == ("med.20300302.1600", "2030-03-02T16:00:00+08:00")
    assert (upcoming(TORONTO)["id"], upcoming(TORONTO)["at"]) == ("med.20300301.1600", "2030-03-01T16:00:00-05:00")
    for headers in ({}, {"X-Tz": ""}, {"X-Tz": "Mars/Base"}, {"X-Tz": "America"}, {"X-Tz": "../etc/passwd"}):
        r = client.get("/api/desk", headers=headers)
        assert r.status_code == 400 and r.json() == {"detail": "tz"}


def test_times_that_a_dst_change_skips_or_repeats():
    toronto = ZoneInfo("America/Toronto")
    assert desk.slot_moment(date(2025, 3, 9), "02:30", toronto).isoformat() == "2025-03-09T02:30:00-05:00"
    assert desk.slot_moment(date(2025, 11, 2), "01:30", toronto).isoformat() == "2025-11-02T01:30:00-04:00"


def test_same_time_is_one_reminder(client, clock):  # B3
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B", "13:00")
    clock.now = at("2030-03-01 13:20")
    for item_id in (a, b):  # yesterday's are done
        record(client, item_id, "2030-02-28", "13:05")
    assert bodies(client)["med.20300301.1300"] == "药物A、药物B"
    record(client, a, "2030-03-01", "13:10")
    assert bodies(client)["med.20300301.1300"] == "药物B"
    record(client, b, "2030-03-01", "13:15")
    assert "med.20300301.1300" not in bodies(client)
    assert "med.20300302.1300" in bodies(client)


def test_unhandled_reminders_stay_for_a_day(client, clock):  # B4
    add_med(client, "药物A", "13:00")
    clock.now = at("2030-03-02 12:00")
    assert next(iter(bodies(client))) == "med.20300301.1300"
    assert get_feed(client)["badge"] == {"count": 1, "text": "1 样还没记"}
    clock.now = at("2030-03-02 14:00")
    assert next(iter(bodies(client))) == "med.20300302.1300"


def test_badge(client, clock):  # B5
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A", "13:00")
    assert get_feed(client)["badge"] is None
    for _ in range(3):
        record(client, "water", "2030-03-01")
    record(client, "water", "2030-02-28")
    assert get_feed(client)["badge"] == {"count": 0, "text": "今天 3 杯水"}
    clock.now = at("2030-03-01 13:00")  # due counts from the minute itself
    remind_water(client, every=30)
    clock.now = at("2030-03-01 13:30")
    assert len(waters(client)) and get_feed(client)["badge"] == {"count": 1, "text": "1 样还没记"}  # water is not counted
    record(client, med, "2030-03-01", "13:00")
    client.patch("/api/items/water", json={"hidden": True})
    assert get_feed(client)["badge"] is None


def test_feed_changes_nothing(client, clock, db):  # B6
    add_med(client, "药物A", "13:00")
    set_times(client, add_med(client, "药物B"), "13:00", every=2)
    remind_water(client, goal=8)
    record(client, "water", "2030-03-01")
    clock.now = at("2030-03-01 13:20")
    before = dump(db)
    get_feed(client)
    get_feed(client, TORONTO)
    client.get("/api/config", headers=SHANGHAI)
    assert dump(db) == before


def test_at_most_200_reminders(client, clock):
    times = [[f"{4 * h:02d}:{k:02d}" for h in range(6)] for k in range(5)]
    for k, own in enumerate(times):
        add_med(client, f"药物{k}", *own)
    clock.now = at("2030-03-01 02:00")
    every = sorted(at(f"{date(2030, 2, 27) + timedelta(days=d)} {t}") for d in range(12) for own in times for t in own)
    every = [x for x in every if clock.now - timedelta(days=1) <= x <= clock.now + timedelta(days=7)]
    assert len(every) == 240
    data = get_feed(client)
    assert [datetime.fromisoformat(r["at"]) for r in data["reminders"]] == every[:200]
    # the desk cancels what is missing up to "through": the first one that did not fit is just past it
    assert data["through"] == (every[200] - timedelta(seconds=1)).isoformat()


def test_only_names_are_shown(client, clock):  # B17
    client.patch("/api/categories/meds", json={"name": "分类甲"})
    client.patch("/api/items/water", json={"name": "白开水"})
    for name in ("药物A", "药物B"):
        med = add_med(client, name, "08:00", "13:00", unit="粒", default_value=7.25)
        record(client, med, "2030-02-20", "08:00", text="备注甲")
    remind_water(client)
    for now in ("2030-03-01 07:00", "2030-03-01 13:20", "2030-03-02 09:00"):
        clock.now = at(now)
        data = get_feed(client)
        for r in data["reminders"]:
            if r["id"].startswith("med"):
                assert (r["title"], r["body"]) == ("该吃药了", "药物A、药物B")
        text = json.dumps(data, ensure_ascii=False)
        assert not [word for word in ("分类甲", "白开水", "粒", "7.25", "备注甲") if word in text]
        assert "药物" not in json.dumps(data["badge"], ensure_ascii=False)


def test_a_long_list_of_names_is_cut_at_a_name(client, clock):  # B17
    clock.now = at("2030-03-01 12:00")
    names = [f"药物{n:02d}" + "长" * 20 for n in range(9)]
    for name in names:
        add_med(client, name, "13:00")
    body = bodies(client)["med.20300301.1300"]
    assert body == "、".join(names[:4]) + " 等 9 样" and len(body) <= 120
    assert desk.name_list(["甲" * 40, "乙" * 40, "丙" * 38]) == "、".join(["甲" * 40, "乙" * 40, "丙" * 38])  # 120 fits


# ---------------------------------------------------------------- buttons

MED, WATER = "med.20300301.1300", "water.20300301.0500"  # the same moment: a water id is in UTC


@pytest.fixture
def due(client, clock):
    """Two medications and water, all due at 13:00 on 2030-03-01; it is 13:38."""
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    a = add_med(client, "药物A", "13:00", default_value=2.5)
    b = add_med(client, "药物B", "13:00")
    clock.now = at("2030-03-01 13:38")
    assert list(bodies(client))[:2] == [MED, WATER]
    return a, b


def entries(db):
    return rows(db, "SELECT item_id, date, time, value, choice, text, source FROM entries ORDER BY id")


def test_act_without_a_time_zone(client, due, db):  # B7, row 1
    before = dump(db)
    for headers in ({}, {"X-Tz": "Mars/Base"}):
        r = press(client, "taken", "med.20300301.1300", headers=headers)
        assert r.status_code == 400 and r.json() == {"detail": "tz"}
    assert client.post("/api/desk/act", content=b"not json").json() == {"detail": "tz"}  # checked before the body
    assert dump(db) == before


@pytest.mark.parametrize("body", [b"not json", b"\xff\xfe", b"", b"[]", b'"k1"', b"{}", b'{"key": ""}', b'{"key": 7}',
                                  json.dumps({"key": "k" * 129}).encode()])
def test_act_that_cannot_be_read(client, due, db, body):  # row 2
    before = dump(db)
    r = client.post("/api/desk/act", content=body, headers=SHANGHAI)
    assert r.status_code == 400 and "result" not in r.json()
    assert dump(db) == before


def test_the_same_key_gets_the_same_answer(client, due, db):  # row 3 and B8
    long_key = "k" * 128
    assert press(client, "taken", "med.20300301.1300", key=long_key).json() == {"result": "ok"}
    assert press(client, "nope", "med.20300301.1300", key="k2").json() == {"result": "refused"}
    before = dump(db)
    assert len(entries(db)) == 2
    for key, result in ((long_key, "ok"), ("k2", "refused")):
        r = press(client, "taken", "med.20300301.1300", key=key)
        assert r.status_code == 200 and r.json() == {"result": result}
    assert dump(db) == before


def check_only_the_key(client, db, result, action, reminder, **more):
    before = dump(db, "desk_keys")
    r = press(client, action, reminder, **more)
    assert r.status_code == 200 and r.json() == {"result": result}
    assert dump(db, "desk_keys") == before
    assert rows(db, "SELECT key, result FROM desk_keys") == [("act:k1", result)]


def test_snooze(client, due, db):  # row 4
    check_only_the_key(client, db, "ok", "later", "whatever", until="2030-03-01T13:48:00+08:00")
    assert "med.20300301.1300" in bodies(client)


@pytest.mark.parametrize("reminder", [
    "", "med", "med.20300301", "med.20300301.1300 ", "med.20300301.1300\n", "MED.20300301.1300", "tea.20300301.1300",
    "med.2030030１.1300", "med.20300230.1300", "med.20301301.1300", "med.00010101.1300", "med.99991231.1300",
    "med.20300301.2400", "med.20300301.1360", "water.00010101.0000", None, 5, ["med.20300301.1300"],
    "med.20300301.1300.", "med.20300301.1300.x", "med.20300301.1300.1000", "med.20300301.1300.2.2"])
def test_act_on_something_that_is_not_a_reminder(client, due, db, reminder):  # row 5
    check_only_the_key(client, db, "refused", "taken", reminder)


@pytest.mark.parametrize("action, cls", [("drink", "med"), ("skip", "med"), ("taken", "water"), ("pick", "water"),
                                         ("nope", "med"), (None, "med"), (["taken"], "med")])
def test_act_with_a_button_the_class_does_not_have(client, due, db, action, cls):  # row 6
    check_only_the_key(client, db, "refused", action, f"{cls}.20300301.1300")


@pytest.mark.parametrize("pressed", ["2030-03-01T13:38:00", "2030-03-01", "13:38", "", None, 1900000000,
                                     "0001-01-01T00:00:00+00:00", "9999-12-31T12:00:00+00:00", "9999-12-31T23:59:59-12:00"])
def test_act_without_a_usable_time(client, due, db, pressed):  # row 7
    check_only_the_key(client, db, "refused", "taken", "med.20300301.1300", pressed=pressed)


def test_act_on_something_that_is_gone(client, due, db):  # row 8
    a, b = due
    check_only_the_key(client, db, "stale", "taken", "med.20300301.1301")
    set_times(client, a)
    client.patch(f"/api/items/{b}", json={"hidden": True})
    assert press(client, "taken", MED, key="k2").json() == {"result": "stale"}
    client.patch("/api/categories/measures", json={"hidden": True})
    assert press(client, "drink", WATER, key="k3").json() == {"result": "stale"}
    client.patch("/api/categories/measures", json={"hidden": False})
    assert client.delete("/api/items/water").status_code == 200
    assert press(client, "drink", WATER, key="k4").json() == {"result": "stale"}
    assert entries(db) == []


def test_act_that_only_says_seen(client, due, db):  # row 9, water
    check_only_the_key(client, db, "ok", "ok", WATER)
    assert list(bodies(client))[:2] == [MED, WATER]


@pytest.mark.parametrize("action", ["pick", "ok"])
def test_act_that_records_nothing_yet(client, due, db, action):  # row 9, medication: see test_ask_again.py
    before = dump(db, "desk_keys")
    assert press(client, action, MED).json() == {"result": "ok"}
    assert dump(db, "desk_keys") == before
    assert dict(rows(db, "SELECT key, result FROM desk_keys")) == {
        "act:k1": "ok", f"popup:{MED}": "1", f"again:{MED}": "2030-03-01T06:08:30Z"}
    assert list(bodies(client))[:2] == [WATER, f"{MED}.2"]


def test_taken_records_what_is_left(client, due, db):  # row 10
    a, b = due
    assert press(client, "taken", "med.20300301.1300").json() == {"result": "ok"}
    assert entries(db) == [(a, "2030-03-01", "13:38", 2.5, None, None, "manual"),
                           (b, "2030-03-01", "13:38", 1.0, None, None, "manual")]
    assert rows(db, "SELECT item_id, date, time, status, entry_id, at FROM reminder_done ORDER BY entry_id") == [
        (a, "2030-03-01", "13:00", "taken", 1, "2030-03-01T05:38:00Z"),
        (b, "2030-03-01", "13:00", "taken", 2, "2030-03-01T05:38:00Z")]
    assert "med.20300301.1300" not in bodies(client)
    # again with a new key: nothing left to record, still fine
    assert press(client, "taken", "med.20300301.1300", key="k2").json() == {"result": "ok"}
    assert len(entries(db)) == 2


def test_taken_skips_what_was_already_recorded(client, due, db):
    a, b = due
    record(client, a, "2030-03-01", "13:05")
    assert press(client, "taken", "med.20300301.1300").json() == {"result": "ok"}
    assert [e[0] for e in entries(db)] == [a, b]


def test_drink_records_one_cup(client, due, db):  # row 10, water
    client.put("/api/settings", json={"cup_ml": 330})
    assert press(client, "drink", WATER).json() == {"result": "ok"}
    assert entries(db) == [("water", "2030-03-01", "13:38", 330.0, None, None, "manual")]
    assert waters(client)[0]["at"] == "2030-03-01T15:38:00+08:00"  # and the count starts again
    # the same popup on another computer, whatever its clock says: it was one cup
    for key, pressed in (("k2", "2030-03-01T13:39:00+08:00"), ("k3", "2030-03-01T13:20:00+08:00")):
        assert press(client, "drink", WATER, key=key, pressed=pressed).json() == {"result": "ok"}
    assert press(client, "skip", WATER, key="k4", pressed="2030-03-01T13:20:00+08:00").json() == {"result": "ok"}
    assert len(entries(db)) == 1 and len(rows(db, "SELECT * FROM reminder_done")) == 1


def test_drink_after_the_cup_was_already_recorded(client, due, db, clock):
    clock.now = at("2030-03-01 13:20") + timedelta(seconds=30)
    record(client, "water", "2030-03-01")  # on the phone; the popup is still there
    for key, action in (("k1", "drink"), ("k2", "skip")):
        assert press(client, action, WATER, key=key, pressed="2030-03-01T13:21:00+08:00").json() == {"result": "ok"}
    assert len(entries(db)) == 1 and rows(db, "SELECT * FROM reminder_done") == []
    # a cup from before the popup came has nothing to do with it
    clock.now = at("2030-03-01 15:30")
    record(client, "water", "2030-03-01", "15:10")
    assert press(client, "drink", "water.20300301.0720", key="k3", pressed="2030-03-01T15:22:00+08:00").json() == {"result": "ok"}
    assert len(entries(db)) == 3


def test_drink_counts_even_when_the_reminders_were_turned_off(client, due, db):
    client.put("/api/settings", json={"water_remind": 0})
    assert waters(client) == []
    assert press(client, "drink", WATER).json() == {"result": "ok"}
    assert len(entries(db)) == 1


def test_skip(client, due, db):  # row 11
    assert press(client, "skip", WATER).json() == {"result": "ok"}
    assert entries(db) == []
    assert rows(db, "SELECT item_id, date, time, status, entry_id, at FROM reminder_done") == [
        ("water", "2030-03-01", "05:00", "skipped", None, "2030-03-01T05:38:00Z")]
    assert waters(client)[0]["at"] == "2030-03-01T15:38:00+08:00"


def test_a_skip_that_arrives_late_counts_from_when_it_was_pressed(client, due, clock):
    clock.now = at("2030-03-01 14:30")
    press(client, "skip", WATER, pressed="2030-03-01T13:10:00+08:00")
    assert waters(client)[0]["at"] == "2030-03-01T15:10:00+08:00"


def test_a_press_is_recorded_at_the_moment_it_was_made(client, clock, db):  # B9
    clock.now = at("2030-03-01 12:00")
    add_med(client, "药物A", "11:00")
    clock.now = at("2030-03-07 09:00")  # it could only be sent five days later
    r = press(client, "taken", "med.20300302.1100", pressed="2030-03-02T03:30:00Z")  # does not say where: here
    assert r.json() == {"result": "ok"}
    assert [e[1:3] for e in entries(db)] == [("2030-03-02", "11:30")]


def test_a_press_that_cannot_be_recorded_is_refused_and_writes_nothing(client, due, db):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE items SET default_value = 0 WHERE id = ?", (due[1],))  # as a hand-made import could
    conn.commit()
    conn.close()
    check_only_the_key(client, db, "refused", "taken", "med.20300301.1300")


def test_old_keys_are_forgotten_after_30_days(client, due, db):
    press(client, "later", "med.20300301.1300", key="old")
    press(client, "later", "med.20300301.1300", key="recent")
    conn = sqlite3.connect(db)
    for key, days in (("act:old", 31), ("act:recent", 29)):
        conn.execute("UPDATE desk_keys SET at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) WHERE key = ?",
                     (f"-{days} days", key))
    conn.commit()
    conn.close()
    press(client, "later", "med.20300301.1300", key="new")
    assert {k for k, in rows(db, "SELECT key FROM desk_keys")} == {"act:recent", "act:new"}


# ---------------------------------------------------------------- which reminders still wait

ADDED = at("2030-01-01 00:00")


def medication(times, *doses, **more):
    """A medication with doses written like "03-10 09:00", or "03-10" for one without a time."""
    made = []
    for n, text in enumerate(doses, start=1):
        day, _, hhmm = text.partition(" ")
        made.append(desk.Dose(n, date.fromisoformat(f"2030-{day}"), hhmm or None))
    times = times if isinstance(times, dict) else dict.fromkeys(times.split(), ADDED)
    if "start" in more:
        more["start"] = date.fromisoformat(f"2030-{more['start']}")
    return desk.Med("i_1", "药物A", times, tuple(made), **more)


def left(med, today="03-10", days=4, **more):
    """What still waits, from the day before today on."""
    today = date.fromisoformat(f"2030-{today}")
    slots = desk.open_slots(med, [today + timedelta(days=k) for k in range(-1, days)], today, ZoneInfo("Asia/Shanghai"), **more)
    assert all(s.at == at(f"{s.day} {s.time}") for s in slots)
    return [f"{s.day:%m-%d} {s.time}" + ("!" if s.again else "") for s in slots]


@pytest.mark.parametrize("times, doses, waiting", [  # B10, B22
    ("22:00", [], ["03-09 22:00", "03-10 22:00", "03-11 22:00"]),
    # recorded at any hour of the day, that day is done. What was missed before does not come back
    ("22:00", ["03-10 09:00"], ["03-11 22:00"]),
    ("22:00", ["03-10 05:00"], ["03-11 22:00"]),
    ("22:00", ["03-10 23:59"], ["03-11 22:00"]),
    ("08:00", ["03-10 21:30"], ["03-11 08:00"]),
    ("22:00", ["03-09 09:00"], ["03-10 22:00", "03-11 22:00"]),
    # after midnight it can still be last night's dose, or already the morning one: the nearest decides
    ("22:00", ["03-10 00:30"], ["03-10 22:00", "03-11 22:00"]),
    ("22:00", ["03-10 04:59"], ["03-10 22:00", "03-11 22:00"]),
    ("08:00", ["03-10 03:00"], ["03-11 08:00"]),
    ("15:00", ["03-10 03:00"], ["03-10 15:00", "03-11 15:00"]),  # a tie: the earlier one
    # and a time after midnight can be taken the evening before
    ("00:30", ["03-10 23:50"], []),
    ("00:30", ["03-10 10:00"], ["03-11 00:30"]),
    ("00:30", ["03-10 00:40"], ["03-11 00:30"]),
    # several times a day: one record, one time, the nearest, and hours too early count double
    ("10:00 19:00", ["03-10 19:05"], ["03-11 10:00", "03-11 19:00"]),
    ("08:00 22:00", ["03-10 10:00"], ["03-10 22:00", "03-11 08:00", "03-11 22:00"]),
    ("08:00 22:00", ["03-10 15:30"], ["03-10 22:00", "03-11 08:00", "03-11 22:00"]),
    ("08:00 22:00", ["03-10 21:00"], ["03-11 08:00", "03-11 22:00"]),
    ("08:00 20:00", ["03-10 16:00"], ["03-10 20:00", "03-11 08:00", "03-11 20:00"]),  # a tie: the earlier one
    ("08:00 20:00", ["03-10 16:01"], ["03-11 08:00", "03-11 20:00"]),
    ("08:00 22:00", ["03-10 08:05", "03-10 14:00"], ["03-11 08:00", "03-11 22:00"]),
    ("08:00 22:00", ["03-10 08:05", "03-10 09:00", "03-10 10:00"], ["03-11 08:00", "03-11 22:00"]),
    # two records together: the way that fits both best, so that the evening still rings
    ("08:00 13:00 22:00", ["03-10 11:00", "03-10 15:30"], ["03-10 22:00", "03-11 08:00", "03-11 13:00", "03-11 22:00"]),
    ("08:00 13:00 22:00", ["03-10 12:50", "03-10 13:10"], ["03-10 22:00", "03-11 08:00", "03-11 13:00", "03-11 22:00"]),
    ("08:00 13:00 22:00", ["03-10 21:55", "03-10 08:10"], ["03-11 08:00", "03-11 13:00", "03-11 22:00"]),  # written down later
    # without a time: the first one left that day, after the ones that have a time
    ("10:00 19:00", ["03-10"], ["03-10 19:00", "03-11 10:00", "03-11 19:00"]),
    ("10:00 19:00", ["03-10", "03-10 09:30"], ["03-11 10:00", "03-11 19:00"]),
    ("10:00 19:00", ["03-09"], ["03-09 19:00", "03-10 10:00", "03-10 19:00", "03-11 10:00", "03-11 19:00"]),
])
def test_a_record_settles_its_day(times, doses, waiting):
    assert left(medication(times, *doses), days=2) == waiting


def test_a_popup_settles_its_own_slot_only():  # B23
    night, morning = (date(2030, 3, 9), "22:00"), (date(2030, 3, 10), "08:00")
    # yesterday's popup, pressed the next morning: tonight still rings
    pressed = medication("22:00", "03-10 10:00", answered={night: 1})
    assert left(pressed, days=2) == ["03-10 22:00", "03-11 22:00"]
    # and so does the other popup that is on the screen
    both = medication("08:00 22:00", "03-10 10:00", answered={night: 1})
    assert left(both, days=1) == ["03-09 08:00", "03-10 08:00", "03-10 22:00"]
    # a record from the page next to it counts as always
    more = medication("08:00 22:00", "03-10 08:10", "03-10 20:00", answered={morning: 1})
    assert left(more, days=2) == ["03-11 08:00", "03-11 22:00"]


def test_a_time_counts_from_when_it_was_added_but_an_older_dose_still_answers_it():
    added = at("2030-03-10 09:00")
    assert left(medication({"08:00": added, "13:00": added}), days=1) == ["03-10 13:00"]
    # 10:20 is the late 08:00 dose, although that one never rang
    assert left(medication({"08:00": added, "13:00": added}, "03-10 10:20"), days=1) == ["03-10 13:00"]
    # taken in the morning, the time only added later that day: done
    assert left(medication({"22:00": added}, "03-10 07:00"), days=2) == ["03-11 22:00"]


# -- every few days

@pytest.mark.parametrize("every, start, doses, today, waiting", [  # B24, B25
    (2, "03-10", [], "03-10", ["03-10 22:00", "03-12 22:00", "03-14 22:00"]),
    (2, "03-11", [], "03-10", ["03-11 22:00", "03-13 22:00", "03-15 22:00"]),
    (3, "03-10", [], "03-10", ["03-10 22:00", "03-13 22:00"]),
    # not recorded on its day: asked again every day, and the days after are counted from today
    (2, "03-10", [], "03-11", ["03-10 22:00", "03-11 22:00!", "03-13 22:00", "03-15 22:00"]),
    (2, "03-10", [], "03-20", ["03-19 22:00!", "03-20 22:00!", "03-22 22:00", "03-24 22:00"]),
    # counted from the day it was really taken: on time, late, early
    (2, "03-10", ["03-10 22:10"], "03-10", ["03-12 22:00", "03-14 22:00"]),
    (2, "03-10", ["03-11 09:00"], "03-11", ["03-13 22:00", "03-15 22:00"]),
    (2, "03-10", ["03-09 21:00"], "03-09", ["03-11 22:00", "03-13 22:00"]),
    (3, "03-01", ["03-01 22:00", "03-05 22:00", "03-08"], "03-10", ["03-11 22:00", "03-14 22:00"]),
    # after midnight is still that night
    (2, "03-10", ["03-11 00:30"], "03-11", ["03-12 22:00", "03-14 22:00", "03-16 22:00"]),
    # an older dose written down later does not pull the next day forward
    (2, "03-10", ["03-04 22:00"], "03-10", ["03-10 22:00", "03-12 22:00", "03-14 22:00"]),
])
def test_every_few_days(every, start, doses, today, waiting):
    assert left(medication("22:00", *doses, every=every, start=start), today=today, days=6) == waiting


def test_every_few_days_and_twice_that_day():
    twice = {"every": 2, "start": "03-10"}
    assert left(medication("08:00 20:00", "03-10 08:05", **twice)) == ["03-10 20:00", "03-12 08:00", "03-12 20:00"]
    # the same with the popup's button: its record must not use up the evening
    pressed = medication("08:00 20:00", "03-10 08:05", answered={(date(2030, 3, 10), "08:00"): 1}, **twice)
    assert left(pressed) == ["03-10 20:00", "03-12 08:00", "03-12 20:00"]
    assert left(medication("08:00 20:00", "03-10 08:05", "03-10 20:05", **twice)) == ["03-12 08:00", "03-12 20:00"]
    # both popups are there in the evening: pressing the first one leaves the second to be pressed
    both = medication("08:00 20:00", "03-10 21:00", answered={(date(2030, 3, 10), "08:00"): 1}, **twice)
    assert left(both) == ["03-10 20:00", "03-12 08:00", "03-12 20:00"]


def test_every_few_days_a_popup_pressed_the_next_day_counts_for_that_day():
    pressed = medication("22:00", "03-11 10:00", answered={(date(2030, 3, 10), "22:00"): 1}, every=2, start="03-10")
    assert left(pressed, today="03-11") == ["03-13 22:00"]


def test_every_few_days_the_day_that_was_set_wins_over_older_records():
    med = {"every": 2, "start": "03-10"}
    assert left(medication("22:00", "03-10 09:00", after=1, **med)) == ["03-10 22:00", "03-12 22:00"]
    assert left(medication("22:00", "03-10 09:00", "03-10 21:00", after=1, **med)) == ["03-12 22:00"]


def test_every_few_days_starts_on_a_day_that_rings():
    late = {"08:00": at("2030-03-10 15:00")}  # added after today's had passed
    med = medication(late, every=2, start="03-10")
    assert desk.next_due(med, ZoneInfo("Asia/Shanghai")) == (None, date(2030, 3, 11))
    assert left(med) == ["03-11 08:00", "03-13 08:00"]
    assert left(med, today="03-11", days=3) == ["03-11 08:00", "03-13 08:00"]  # not "asked again"


def test_as_things_stood_when_the_button_was_pressed():
    """A press can arrive days later, after other doses."""
    then = datetime(2030, 3, 10, 22, 5)
    daily = medication("22:00", "03-11 22:00", "03-12 22:00")
    assert left(daily, today="03-12", days=1) == [] and "03-10 22:00" in left(daily, until=then)
    second = medication("22:00", "03-12 22:00", every=2, start="03-10")
    assert "03-10 22:00" in left(second, until=then)
    # but the same dose, already written down that evening, is not taken twice
    for med in (medication("22:00", "03-10 23:00"), medication("22:00", "03-10 23:00", every=2, start="03-10")):
        assert "03-10 22:00" not in left(med, until=then)


def test_early_dose_on_the_page_stops_the_popup(client, clock):  # B22, the whole way
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A", "22:00")
    entry = record(client, med, "2030-03-01", "09:00")
    assert list(bodies(client))[0] == "med.20300302.2200"
    # moved to another time, then an import with one more: always worked out from what is there
    client.patch(f"/api/entries/{entry['id']}", json={"time": "21:30"})
    assert list(bodies(client))[0] == "med.20300302.2200"
    data = client.get("/api/export.json").json()
    data["entries"].append({"date": "2030-03-02", "item_id": med, "value": 1, "time": "11:45"})
    assert client.post("/api/import", json=data).json()["entries"] == 1
    assert list(bodies(client))[0] == "med.20300303.2200"


def test_a_press_that_arrives_late(client, clock, db):
    clock.now = at("2030-03-01 08:00")
    daily, second = add_med(client, "药物A", "22:00"), add_med(client, "药物B")
    set_times(client, second, "22:00", every=2)
    clock.now = at("2030-03-05 09:00")  # the computer was offline; the phone was not
    for day in ("2030-03-02", "2030-03-03", "2030-03-04"):
        record(client, daily, day, "22:00")
    record(client, second, "2030-03-03", "22:00")
    assert press(client, "taken", "med.20300301.2200", pressed="2030-03-01T22:05:00+08:00").json() == {"result": "ok"}
    assert [e[:3] for e in entries(db)][-2:] == [(daily, "2030-03-01", "22:05"), (second, "2030-03-01", "22:05")]
    assert list(bodies(client))[0] == "med.20300305.2200"


def test_a_popup_still_there_after_the_dose_was_recorded(client, clock, db):
    clock.now = at("2030-03-01 08:00")
    a, b = add_med(client, "药物A", "22:00"), add_med(client, "药物B", "22:00")
    clock.now = at("2030-03-02 09:00")
    record(client, a, "2030-03-02", "09:00")  # last night's popup lists both until the next sync
    assert press(client, "taken", "med.20300301.2200", pressed="2030-03-02T09:01:00+08:00").json() == {"result": "ok"}
    assert [e[0] for e in entries(db)] == [a, b]


# ---------------------------------------------------------------- water

def water(*cups, now="03-10 12:00", since="03-10 11:00", every=120, start="10:00", stop="22:00", goal=0, skips=(), ahead=9):
    """When it rings, as "03-10 13:00". Cups are written like "03-10 12:30", or "03-10" for one
    whose moment is not known."""
    tz = ZoneInfo("Asia/Shanghai")
    drunk = []
    for text in cups:
        day, _, hhmm = text.partition(" ")
        drunk.append(desk.Cup(date.fromisoformat(f"2030-{day}"), at(f"2030-{text}") if hhmm else None))
    w = desk.Water("water", True, timedelta(minutes=every), start, stop, goal, at(f"2030-{since}"), tuple(drunk),
                   tuple(at(f"2030-{t}") for t in skips))
    return [f"{r.at.astimezone(tz):%m-%d %H:%M}" for r in desk.rings(w, at(f"2030-{now}"), tz)][:ahead]


@pytest.mark.parametrize("cups, more, rings", [  # B26
    # from the moment it was set, every 2 hours until the window closes, and again from the morning on
    ([], {}, ["03-10 13:00", "03-10 15:00", "03-10 17:00", "03-10 19:00", "03-10 21:00", "03-11 10:00", "03-11 12:00"]),
    # from the last cup; one from before it was set, one that is still to come and one of unknown time change nothing
    (["03-10 12:30"], {"now": "03-10 12:40", "ahead": 2}, ["03-10 14:30", "03-10 16:30"]),
    (["03-10 09:00", "03-10 18:00", "03-10"], {"ahead": 2}, ["03-10 13:00", "03-10 15:00"]),
    (["03-10 11:30", "03-10 11:10"], {"ahead": 1}, ["03-10 13:30"]),
    # skipping starts the count again as well
    ([], {"skips": ["03-10 13:05"], "now": "03-10 13:06", "ahead": 2}, ["03-10 15:05", "03-10 17:05"]),
    # the window: it opens with a ring when the last cup is long enough ago, otherwise not yet
    ([], {"since": "03-09 12:00", "now": "03-10 08:00", "ahead": 2}, ["03-10 10:00", "03-10 12:00"]),
    (["03-10 09:30"], {"since": "03-09 12:00", "now": "03-10 09:40", "ahead": 2}, ["03-10 11:30", "03-10 13:30"]),
    ([], {"since": "03-10 20:00", "now": "03-10 20:01", "ahead": 1}, ["03-11 10:00"]),
    # of those already due only the newest, until the next one comes or the window closes
    ([], {"now": "03-10 13:00", "ahead": 2}, ["03-10 13:00", "03-10 15:00"]),
    ([], {"now": "03-10 14:59", "ahead": 2}, ["03-10 13:00", "03-10 15:00"]),
    ([], {"now": "03-10 15:00", "ahead": 2}, ["03-10 15:00", "03-10 17:00"]),
    ([], {"now": "03-10 21:59", "ahead": 2}, ["03-10 21:00", "03-11 10:00"]),
    ([], {"now": "03-10 22:00", "ahead": 1}, ["03-11 10:00"]),
    # enough for today
    (["03-10 09:00", "03-10", "03-10 11:30"], {"goal": 3, "ahead": 1}, ["03-11 10:00"]),
    (["03-10 09:00", "03-09 11:30", "03-10 11:30"], {"goal": 3, "ahead": 1}, ["03-10 13:30"]),
    # past midnight: the small hours still belong to the day before, its cups and its goal
    ([], {"stop": "02:00", "now": "03-10 23:30", "ahead": 3}, ["03-10 23:00", "03-11 01:00", "03-11 10:00"]),
    (["03-10 20:00", "03-11 00:10"], {"stop": "02:00", "now": "03-11 00:20", "goal": 3, "every": 60, "ahead": 2},
     ["03-11 01:10", "03-11 10:00"]),
    (["03-10 20:00", "03-11 00:10"], {"stop": "02:00", "now": "03-11 00:20", "goal": 2, "every": 60, "ahead": 2},
     ["03-11 10:00", "03-11 11:00"]),
    # from a time to the same time is all day, and never two rings close together
    ([], {"start": "10:00", "stop": "10:00", "every": 720}, ["03-10 23:00", "03-11 11:00"]),
    ([], {"start": "00:00", "stop": "00:00", "since": "03-10 19:30", "now": "03-10 21:00", "ahead": 3},
     ["03-10 21:30", "03-10 23:30", "03-11 01:30"]),
])
def test_when_water_rings(cups, more, rings):
    assert water(*cups, **more) == rings


def test_how_late_a_water_reminder_may_come(client, clock):  # until the next one, or the window closes
    clock.now = at("2030-03-01 17:30")
    remind_water(client, every=90)
    assert [(r["at"][11:16], r["late"]) for r in waters(client)][:4] == [
        ("19:00", 90), ("20:30", 90), ("10:00", 90), ("11:30", 90)]
    remind_water(client, every=180, stop=21 * 60)
    assert [(r["at"][11:16], r["late"]) for r in waters(client)][:2] == [("20:30", 30), ("10:00", 180)]


def test_water_reminders_from_settings_to_popup(client, clock):  # B26, B27
    clock.now = at("2030-03-01 11:00")
    assert waters(client) == []  # off until it is turned on
    record(client, "water", "2030-03-01")
    remind_water(client)
    ring = waters(client)[0]
    assert (ring["id"], ring["at"], ring["body"]) == ("water.20300301.0500", "2030-03-01T13:00:00+08:00", "今天 1 杯")
    assert [r["body"] for r in waters(client) if r["at"] > "2030-03-02"][0] == "今天还没喝"
    # one tap on the page has no time: the moment it was written down counts
    clock.now = at("2030-03-01 12:10") + timedelta(seconds=50)
    cup = record(client, "water", "2030-03-01")
    assert cup["time"] is None and waters(client)[0]["at"] == "2030-03-01T14:10:00+08:00"
    # yesterday's page is about yesterday
    record(client, "water", "2030-02-28")
    assert waters(client)[0]["at"] == "2030-03-01T14:10:00+08:00"
    client.delete(f"/api/entries/{cup['id']}")
    assert waters(client)[0]["at"] == "2030-03-01T13:00:00+08:00"
    # the same ring keeps its id wherever the computer is
    assert waters(client, TORONTO)[0]["at"] == "2030-03-01T10:00:00-05:00"
    client.patch("/api/items/water", json={"hidden": True})
    assert waters(client) == []


def test_changing_the_water_settings_starts_the_count_again(client, clock, db):  # B27
    def since():
        return dict(rows(db, "SELECT key, value FROM settings")).get("water_since")

    assert since() is None
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    clock.now = at("2030-03-01 14:30")
    client.put("/api/settings", json={"water_goal": 6, "water_every": 120, "cup_ml": 300})  # nothing about when
    assert since() == "2030-03-01T03:00:00Z" and waters(client)[0]["at"] == "2030-03-01T13:00:00+08:00"
    for key, value in (("water_every", 60), ("water_from", 540), ("water_to", 1380), ("water_remind", 0)):
        clock.now += timedelta(minutes=1)
        client.put("/api/settings", json={key: value})
        assert since() == clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"), key
    settings = client.get("/api/settings").json()
    assert "water_since" not in settings
    assert {k: v for k, v in settings.items() if k.startswith("water")} == {
        "water_remind": 0, "water_every": 60, "water_from": 540, "water_to": 1380, "water_goal": 6}
    for bad in ({"water_every": 29}, {"water_every": 721}, {"water_from": 1440}, {"water_to": -1}, {"water_goal": 100},
                {"water_remind": 2}, {"water_since": 5}):
        assert client.put("/api/settings", json=bad).status_code == 422


def test_water_across_a_clock_change(client, clock):
    """In Toronto the clocks go forward on 2030-03-10: two hours stay two hours."""
    clock.now = at("2030-03-10 01:00", "America/Toronto")
    remind_water(client, start=0, stop=1439)
    assert [r["at"] for r in waters(client, TORONTO)][:2] == ["2030-03-10T04:00:00-04:00", "2030-03-10T06:00:00-04:00"]
    clock.now = at("2030-03-10 01:40", "America/Toronto")
    record(client, "water", "2030-03-10", "01:30")
    assert [r["at"] for r in waters(client, TORONTO)][:2] == ["2030-03-10T04:30:00-04:00", "2030-03-10T06:30:00-04:00"]


def test_water_rings_do_not_shift_at_midnight(client, clock):
    """All day, every 7 hours, and nothing drunk for a week."""
    clock.now = at("2030-03-01 11:00")
    remind_water(client, every=420, start=0, stop=0)

    def around_midnight():
        clock.now = at("2030-03-09 23:59")
        before = [(r["id"], r["late"]) for r in waters(client)][:3]
        clock.now = at("2030-03-10 00:01")
        assert [(r["id"], r["late"]) for r in waters(client)][:3] == before
        return waters(client)[0]["at"]

    # 18:00 on the 1st, then every 7 hours: the one that is due stays, too
    assert around_midnight() == "2030-03-09T22:00:00+08:00"
    clock.now = at("2030-03-02 09:00")
    record(client, "water", "2030-03-02", "08:30")
    assert around_midnight() == "2030-03-09T22:30:00+08:00"
    press(client, "skip", "water.20300302.0730", pressed="2030-03-02T16:40:00+08:00")
    assert around_midnight() == "2030-03-09T23:40:00+08:00"


# ---------------------------------------------------------------- records

def test_deleting_the_record_brings_the_reminder_back(client, clock):  # B11
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A", "13:00")
    clock.now = at("2030-03-01 13:20")
    entry = record(client, med, "2030-03-01", "13:10")
    assert "med.20300301.1300" not in bodies(client)
    assert client.delete(f"/api/entries/{entry['id']}").status_code == 200
    assert "med.20300301.1300" in bodies(client)
    # the same for one that a popup's button wrote
    press(client, "taken", "med.20300301.1300", pressed="2030-03-01T13:19:00+08:00")
    assert "med.20300301.1300" not in bodies(client)
    client.delete(f"/api/entries/{client.get('/api/days/2030-03-01').json()['entries'][0]['id']}")
    assert "med.20300301.1300.2" in bodies(client)  # another id: the desk has an answer for the first one


def test_the_same_rid_adds_one_record(client, db):  # B12
    med = add_med(client, "药物A", "13:00")
    rid = {"X-Rid": "0f8fad5b-d9cb-469f-a165-70867728950e"}
    first = record(client, med, "2030-03-01", "13:10", headers=rid)
    assert record(client, med, "2030-03-01", "13:10", headers=rid) == first
    assert len(entries(db)) == 1
    client.delete(f"/api/entries/{first['id']}")
    body = {"date": "2030-03-01", "item_id": med, "time": "13:10"}
    assert client.post("/api/entries", json=body, headers=rid).status_code == 410
    for bad in ("", "short77", "x" * 65, "has space", "点点点点点点点点".encode()):
        assert client.post("/api/entries", json=body, headers={"X-Rid": bad}).status_code == 422
    assert entries(db) == []
    # a request that fails leaves the rid free
    other = {"X-Rid": "12345678"}
    assert client.post("/api/entries", json={**body, "time": "25:00"}, headers=other).status_code == 422
    assert client.post("/api/entries", json=body, headers=other).status_code == 200


def test_the_same_rid_or_key_at_the_same_time(client, due, db, monkeypatch):
    decide = desk.press
    monkeypatch.setattr(desk, "press", lambda *a: (time.sleep(0.02), decide(*a))[1])  # so that they really overlap
    rid = {"X-Rid": "12345678"}
    work = [lambda: record(client, "mood_01", "2030-03-01")["id"],
            lambda: record(client, "water", "2030-03-01", "20:00", headers=rid)["id"],
            lambda: press(client, "taken", "med.20300301.1300").json()["result"]]
    answers = [[], [], []]
    threads = [threading.Thread(target=lambda k=k: answers[k].append(work[k]())) for k in (0, 1, 2) * 8]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(e[0] for e in entries(db)) == sorted([*due, "mood_01", "water"])
    # and every one of them got the answer, not an error
    assert [(len(a), len(set(a))) for a in answers] == [(8, 1)] * 3 and answers[2][0] == "ok"


# ---------------------------------------------------------------- reminder times

def test_reminder_times(client):  # B13
    med = add_med(client, "药物A")
    assert config_item(client, med)["remindable"] is True and config_item(client, med)["reminders"] == []
    item = set_times(client, med, "22:00", "08:00", "13:00")
    assert item["reminders"] == ["08:00", "13:00", "22:00"]
    assert item == config_item(client, med)
    assert set_times(client, med)["reminders"] == []
    for other in ("lh", "water"):
        plain = config_item(client, other)
        assert (plain["remindable"], plain["reminders"], plain["every"], plain["next"]) == (False, [], 1, None)

    def put(item_id, times):
        return client.put(f"/api/items/{item_id}/reminders", json={"times": times})

    assert put("nope", ["13:00"]).status_code == 404
    for item_id in ("lh", "temperature", "mood_01", "period", "water"):
        r = put(item_id, ["13:00"])
        assert r.status_code == 400 and r.json()["detail"] == "这个项目不能设提醒"
    six = [f"{h:02d}:00" for h in range(6)]
    assert put(med, six).status_code == 200
    for times in (["24:00"], ["8:00"], ["13:60"], ["13:00:00"], ["13:00\n"], ["1３:00"], [""], ["13:00", "13:00"],
                  [*six, "06:00"], [1300], "13:00", None):
        assert put(med, times).status_code == 422, times
    assert config_item(client, med)["reminders"] == six


def test_a_new_time_counts_from_when_it_was_added(client, clock, db):  # B21
    clock.now = at("2030-03-01 15:00")
    med = add_med(client, "药物A", "13:00", "22:00")
    assert next(iter(bodies(client))) == "med.20300301.2200"
    assert get_feed(client)["badge"] is None
    assert press(client, "taken", "med.20300301.1300").json() == {"result": "ok"}  # nothing there to record
    assert entries(db) == []

    clock.now = at("2030-03-01 22:30")
    set_times(client, med, "13:00", "22:00", "20:00")  # the other two keep their start
    assert next(iter(bodies(client))) == "med.20300301.2200"
    assert get_feed(client)["badge"] == {"count": 1, "text": "1 样还没记"}
    set_times(client, med, "13:00")
    set_times(client, med, "13:00", "22:00")
    assert next(iter(bodies(client))) == "med.20300302.1300"
    assert get_feed(client)["badge"] is None


def test_the_interval(client, clock):  # B24
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A", "13:00")
    assert (config_item(client, med)["every"], config_item(client, med)["next"]) == (1, None)
    # no dose yet: from today on
    item = set_times(client, med, "13:00", every=2)
    assert (item["every"], item["next"]) == (2, "2030-03-01") and item == config_item(client, med)
    assert [i[4:12] for i in bodies(client)] == ["20300301", "20300303", "20300305", "20300307"]
    # taken: two days later, and that is what the settings say
    record(client, med, "2030-03-01", "12:30")
    assert config_item(client, med)["next"] == "2030-03-03"
    # a change of times leaves the interval alone, a change of the interval counts from the last dose
    assert set_times(client, med, "13:00", "21:00")["next"] == "2030-03-03"
    assert set_times(client, med, "13:00", every=5)["next"] == "2030-03-06"
    assert set_times(client, med, "13:00", every=4)["next"] == "2030-03-05"
    # or from the day that is given, whatever was recorded before
    assert set_times(client, med, "13:00", every=2, next="2030-03-01")["next"] == "2030-03-01"
    assert "med.20300301.1300" in bodies(client)
    assert set_times(client, med, "13:00", next="2030-03-04")["next"] == "2030-03-04"
    assert set_times(client, med, "13:00", "21:00", every=2)["next"] == "2030-03-04"
    set_times(client, med, "13:00")
    # missed: it says today until it is recorded
    clock.now = at("2030-03-06 09:00")
    assert config_item(client, med)["next"] == "2030-03-06"
    assert bodies(client)["med.20300306.1300"] == "药物A（上次没记）" and bodies(client)["med.20300308.1300"] == "药物A"
    # and back to every day
    item = set_times(client, med, "13:00", every=1, next="2030-03-20")
    assert (item["every"], item["next"]) == (1, None)
    assert [i[4:12] for i in bodies(client)][:3] == ["20300305", "20300306", "20300307"]


def test_the_interval_starts_from_the_last_dose_but_not_in_the_past(client, clock):
    clock.now = at("2030-03-10 12:00")
    for last, every, start in (("2030-03-10", 2, "2030-03-12"), ("2030-03-09", 3, "2030-03-12"), ("2030-03-02", 2, "2030-03-10")):
        med = add_med(client, "药物A", "13:00")
        record(client, med, last, "20:00")
        record(client, med, "2030-01-01", "20:00")
        assert set_times(client, med, "13:00", every=every)["next"] == start
    # today's time has already passed when it is added: nothing would ring today
    med = add_med(client, "药物B")
    assert set_times(client, med, every=2)["next"] == "2030-03-10"
    assert set_times(client, med, "08:00")["next"] == "2030-03-11"
    assert [i for i in bodies(client) if i.endswith("0800")][0] == "med.20300311.0800"


def test_an_interval_that_was_set_long_ago(client, clock):
    clock.now = at("2030-01-02 12:00")
    med = add_med(client, "药物A", "13:00")
    set_times(client, med, "13:00", every=60)
    record(client, med, "2030-01-02", "13:00")
    clock.now = at("2030-02-28 12:00")
    assert config_item(client, med)["next"] == "2030-03-03"
    assert [i[4:12] for i in bodies(client)] == ["20300303"]


def test_records_dated_ahead(client, clock):
    clock.now = at("2030-03-01 12:00")
    daily, second = add_med(client, "药物A", "13:00"), add_med(client, "药物B")
    set_times(client, second, "13:00", every=2)
    slip = [record(client, item_id, "2030-04-01")["id"] for item_id in (daily, second)]
    assert bodies(client)["med.20300301.1300"] == "药物A、药物B"  # the wrong page: nothing to do with today
    assert config_item(client, second)["next"] == "2030-03-01"
    for entry_id in slip:
        client.delete(f"/api/entries/{entry_id}")
    # taken this morning in Shanghai, now it is yesterday evening in Toronto
    for item_id in (daily, second):
        record(client, item_id, "2030-03-01", "08:00")
    clock.now = at("2030-02-28 20:00", "America/Toronto")
    assert "med.20300301.1300" not in bodies(client, TORONTO)
    assert config_item(client, second, TORONTO)["next"] == "2030-03-03"


def test_the_interval_follows_the_callers_day(client, clock):
    clock.now = datetime(2030, 3, 1, 20, 0, tzinfo=timezone.utc)  # already the 2nd in Shanghai
    a, b, c = (add_med(client, name, "23:00") for name in ("药物A", "药物B", "药物C"))
    assert set_times(client, a, "23:00", every=2)["next"] == "2030-03-02"
    assert set_times(client, b, "23:00", every=2, headers=TORONTO)["next"] == "2030-03-01"
    assert set_times(client, c, "23:00", every=2, headers={"X-Tz": "Mars/Base"})["next"] == "2030-03-01"  # UTC


def test_an_interval_that_makes_no_sense(client, clock, db):
    clock.now = at("2030-03-10 12:00")
    med = add_med(client, "药物A", "13:00")
    before = dump(db)
    for more in ({"every": 0}, {"every": 100}, {"every": 1.5}, {"every": "两"}, {"every": 2, "next": "2030-03-09"},
                 {"every": 2, "next": "2031-03-12"}, {"every": 2, "next": "03-10"}, {"every": 2, "next": ""}):
        r = client.put(f"/api/items/{med}/reminders", json={"times": ["14:00"], **more}, headers=SHANGHAI)
        assert r.status_code == 422, more
    assert dump(db) == before
    assert set_times(client, med, "13:00", every=99, next="2031-03-11")["next"] == "2031-03-11"


def test_hidden_and_deleted_items(client, clock, db):  # B14
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A", "13:00")
    client.patch(f"/api/items/{med}", json={"hidden": True})
    assert bodies(client) == {}
    client.patch(f"/api/items/{med}", json={"hidden": False})
    assert "med.20300301.1300" in bodies(client)
    client.patch("/api/categories/meds", json={"hidden": True})
    assert bodies(client) == {} and config_item(client, med)["reminders"] == ["13:00"]
    client.patch("/api/categories/meds", json={"hidden": False})

    record(client, med, "2030-03-01", "13:10")
    unused = add_med(client, "药物B", "13:00")
    assert client.delete(f"/api/items/{unused}").status_code == 200
    assert client.delete(f"/api/items/{med}", params={"with_entries": "true"}).status_code == 200
    for table in ("entries", "item_reminders", "reminder_done"):
        assert rows(db, f"SELECT * FROM {table}") == []
    assert bodies(client) == {}


def test_export_and_import(client, clock, tmp_path):  # B16
    clock.now = at("2030-02-27 12:00")
    daily, second = add_med(client, "药物A", "22:00", "13:00"), add_med(client, "药物B")
    set_times(client, second, "13:00", every=2)
    remind_water(client, every=90, goal=6)
    record(client, second, "2030-02-28", "13:10", headers={"X-Rid": "12345678"})
    press(client, "skip", "water.20300228.0500")
    text = client.get("/api/export.json").text
    data = json.loads(text)
    kept = {i["id"]: (i["reminders"], i["every"], i["next"]) for i in data["items"]}
    assert kept[daily] == (["13:00", "22:00"], 1, None) and kept[second] == (["13:00"], 2, "2030-03-02")
    assert kept["lh"] == kept["water"] == ([], 1, None)
    assert {k: v for k, v in data["settings"].items() if k.startswith("water")} == {
        "water_remind": 1, "water_every": 90, "water_from": 600, "water_to": 1320, "water_goal": 6}
    assert not [word for word in ("reminder_done", "desk_keys", "since", "remind_after", "12345678") if word in text]
    before_02 = {**data, "items": [{k: v for k, v in i.items() if k not in ("reminders", "every", "next")}
                                   for i in data["items"]]}

    def load(name, body, **params):
        with TestClient(create_app(str(tmp_path / f"{name}.db"))) as c:
            r = c.post("/api/import", json=body, params=params)
            assert r.status_code == 200, r.text
            return [(i["reminders"], i["every"], i["next"]) for i in (config_item(c, daily), config_item(c, second))], \
                len(waters(c)) > 0

    clock.now = at("2030-03-01 15:00")
    both = [(["13:00", "22:00"], 1, None), (["13:00"], 2, "2030-03-02")]
    assert load("merge", data) == (both, False)  # settings stay as they are
    assert load("restore", data, restore="true") == (both, True)
    assert load("restore", before_02, restore="true") == (both, True)  # nothing about it in the file
    with TestClient(create_app(str(tmp_path / "restore.db"))) as c:
        assert "med.20300301.1300" not in bodies(c)  # restored times count from the restore
        assert waters(c)[0]["at"] == "2030-03-01T16:30:00+08:00"  # and so does water
        # restored over something newer: the file wins
        set_times(c, second, "08:00", every=5)
        c.post("/api/import", json=data, params={"restore": "true"})
        assert config_item(c, second)["every"] == 2 and config_item(c, second)["next"] == "2030-03-02"

    for change in ({"reminders": ["25:00"]}, {"every": 0}, {"every": "2"}, {"every": True}, {"every": 2, "next": "3月2日"}):
        bad = {**data, "items": [{**i, **change} if i["id"] == second else i for i in data["items"]]}
        assert client.post("/api/import", json=bad, params={"restore": "true"}).status_code == 422, change
    assert config_item(client, second)["every"] == 2 and config_item(client, second)["reminders"] == ["13:00"]


def test_restoring_keeps_the_next_day_of_an_interval(client, clock, tmp_path):
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A", "13:00")
    record(client, med, "2030-03-01", "12:00")
    set_times(client, med, "13:00", every=7, next="2030-03-02")  # sooner than the last dose says
    backup = client.get("/api/export.json").json()
    with TestClient(create_app(str(tmp_path / "new.db"))) as c:
        for _ in range(2):  # into an empty database, and once more over itself
            c.post("/api/import", json=backup, params={"restore": "true"})
            assert config_item(c, med)["next"] == "2030-03-02"
    # over a database that went on after the backup: what was taken since then counts
    clock.now = at("2030-03-04 12:00")
    record(client, med, "2030-03-03", "13:00")
    record(client, med, "2030-06-01")  # a slip
    client.post("/api/import", json=backup, params={"restore": "true"})
    assert config_item(client, med)["next"] == "2030-03-10"


def old_database(path, version, monkeypatch, tmp_path, *statements):
    """A database as an earlier version left it."""
    from app import db as store
    old_dir = tmp_path / f"migrations-{version}"
    old_dir.mkdir()
    for sql in sorted(store.MIGRATIONS_DIR.glob("*.sql"))[:version]:
        (old_dir / sql.name).write_text(sql.read_text(encoding="utf-8"), encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(store, "MIGRATIONS_DIR", old_dir)
        conn = store.connect(path)
        assert store.migrate(conn) == version
        main.seed(conn)
        conn.execute("DELETE FROM settings WHERE key LIKE 'water%'")
        for sql in statements:
            conn.execute(sql)
        conn.commit()
        conn.close()


def test_version_and_upgrade(client, clock, tmp_path, monkeypatch):  # B28
    assert client.get("/api/health").json() == {"ok": True, "schema": 6, "version": "0.4.3"}
    # a database from before 0.2 keeps everything it has
    path = str(tmp_path / "old.db")
    old_database(path, 2, monkeypatch, tmp_path,
                 "INSERT INTO entries (date, item_id, value) VALUES ('2030-03-01', 'water', 500)")
    tables = {"entries": "id, date, item_id, value, choice, text, time, source, created_at",  # as they were then
              "categories": "*", "settings": "*"}
    before = {t: rows(path, f"SELECT {columns} FROM {t}") for t, columns in tables.items()}
    with TestClient(create_app(path)) as c:
        assert c.get("/api/health").json()["schema"] == 6
        record(c, "water", "2030-03-01")
    for t, columns in tables.items():
        assert set(before[t]) <= set(rows(path, f"SELECT {columns} FROM {t}"))


def test_upgrade_from_0_2(client, clock, tmp_path, monkeypatch):  # B28
    path = str(tmp_path / "old.db")
    old_database(
        path, 3, monkeypatch, tmp_path,
        "INSERT INTO items (id, category_id, name, kind) VALUES ('i_a', 'meds', '药物A', 'medication')",
        "INSERT INTO item_reminders VALUES ('i_a', '22:00', '2030-02-01T00:00:00Z'), ('water', '15:00', '2030-02-01T00:00:00Z')",
        # 0.2 took this one for last night's, so tonight would have rung
        "INSERT INTO entries (id, date, item_id, value, time) VALUES (7, '2030-03-01', 'i_a', 1, '09:00')",
        "INSERT INTO reminder_done (item_id, date, time, status, entry_id) VALUES ('i_a', '2030-02-28', '22:00', 'taken', 7)")
    clock.now = at("2030-03-01 12:00")
    as_it_was = "SELECT id, date, item_id, value, choice, text, time, source, created_at FROM entries"
    before = rows(path, as_it_was)
    with TestClient(create_app(path)) as c:
        assert list(bodies(c))[0] == "med.20300302.2200" and waters(c) == []  # water waits to be turned on
        item = config_item(c, "i_a")
        assert (item["reminders"], item["every"], item["next"]) == (["22:00"], 1, None)
        assert c.get("/api/settings").json()["water_remind"] == 0
    assert rows(path, as_it_was) == before
    assert rows(path, "SELECT item_id FROM item_reminders") == [("i_a",)]


# ---------------------------------------------------------------- in a real browser
# These need playwright and a Chromium or Chrome; without them they are skipped.

@pytest.fixture
def site(client, db):
    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(db), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started and thread.is_alive():
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join()


@pytest.fixture
def page(site):
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as p:
        browser = None
        for how in ({}, {"channel": "chrome"}):
            try:
                browser = p.chromium.launch(**how)
                break
            except api.Error:
                pass
        if browser is None:
            pytest.skip("no Chromium or Chrome to run")
        page = browser.new_page(base_url=site, timezone_id="Asia/Shanghai", viewport={"width": 430, "height": 900})
        page.set_default_timeout(5000)
        yield page
        browser.close()


def printed(page):
    page.wait_for_selector("pre")
    page.wait_for_function("() => [...document.querySelectorAll('pre')].some((x) => /\"(spec|fail)\"/.test(x.textContent))")
    return [json.loads(t) for t in page.locator("pre").all_text_contents()]


FAKE_DESK = """acts => {
  window.log = [];
  window.__xiuDesk = {
    spec: 1,
    acts: async () => acts,
    acted: async (key, result) => { window.log.push(['acted', key, result]); },
    sync: async (data) => { window.log.push(['sync', data.spec]); },
    fail: async (reason) => { window.log.push(['fail', reason]); },
  };
}"""


def in_desk(page, *acts):
    page.add_init_script(f"({FAKE_DESK})({json.dumps(acts)})")
    page.goto("/desk/sync.html")
    page.wait_for_function("() => window.log.some((x) => x[0] !== 'acted')")
    return page.evaluate("() => window.log")


def act(key, action="taken", reminder="med.20300301.1300"):
    return {"key": key, "reminder": reminder, "action": action, "at": "2030-03-01T13:38:00+08:00", "due": None, "rev": None}


def test_sync_page_in_a_plain_browser(page, due, db):
    page.goto("/desk/sync.html")
    data, = printed(page)
    assert data["spec"] == 1 and data["reminders"][0]["id"] == "med.20300301.1300"
    assert data["reminders"][0]["body"] == "药物A、药物B"
    assert data["reminders"][0]["at"].endswith("+08:00")  # the browser's own time zone
    for action, left, result in (("later", 2, "ok"), ("taken", 0, "ok"), ("taken", 0, "ok")):
        page.goto("about:blank")
        page.goto(f"/desk/sync.html#act=med.20300301.1300:{action}")
        answer, data = printed(page)
        assert answer == {"按键": action, "状态码": 200, "回答": result}
        assert (data["badge"] or {"count": 0})["count"] == left
    assert len(entries(db)) == 2
    page.goto("about:blank")
    page.goto("/desk/sync.html#act=med.20300301.0400:taken")
    assert printed(page)[0]["回答"] == "stale"


def test_sync_page_in_the_desk(page, due, db):
    assert in_desk(page, act("k1", "later"), act("k2", "nope"), act("k3")) == [
        ["acted", "k1", "ok"], ["acted", "k2", "refused"], ["acted", "k3", "ok"], ["sync", 1]]
    assert len(entries(db)) == 2


def test_sync_page_keeps_a_press_without_a_clear_answer(page, due, db):
    page.route("**/api/desk/act", lambda route: route.fulfill(status=500, body="oops"))
    assert in_desk(page, act("k1"), act("k2")) == [["sync", 1]]  # neither is reported, both come again
    assert entries(db) == []


def test_sync_page_hands_in_the_list_before_time_is_up(page, due, db):
    """50 presses at half a second each do not fit into the desk's 20 seconds: a part of them
    now, and the rest next time, instead of all of them for nothing."""
    page.add_init_script("""
        let clock = 0;
        performance.now = () => clock;
        const real = window.fetch;
        window.fetch = (path, options) => { clock += 500; return real(path, options); };""")
    log = in_desk(page, *(act(f"k{n}", "later") for n in range(50)))
    assert log == [["acted", f"k{n}", "ok"] for n in range(21)] + [["sync", 1]]


@pytest.mark.parametrize("answer, reason", [
    ({"status": 401}, "login"), ({"status": 302, "headers": {"location": "/login"}}, "login"),
    ({"status": 403}, "denied"), ({"status": 500}, "feed 500"),
    ({"status": 200, "content_type": "text/html", "body": "<p>login"}, "feed 200"),
    ({"status": 200, "json": {"spec": 2}}, "feed 200"), (None, "net")])
def test_sync_page_says_why_it_failed(page, due, answer, reason):
    page.route("**/api/desk", lambda route: route.fulfill(**answer) if answer else route.abort())
    assert in_desk(page) == [["fail", reason]]


def test_full_page_tells_the_desk(page, client):  # B19
    client.put("/api/settings", json={"onboarded": 1})
    add_med(client, "药物A", "13:00")
    page.add_init_script("window.calls = 0; window.__xiuDesk = { refresh() { window.calls += 1; throw new Error('x'); } };")
    problems = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto("/#/")
    page.get_by_label("上个月").click()
    page.get_by_label("下个月").click()
    page.wait_for_timeout(2600)
    assert page.evaluate("window.calls") == 0  # only looking around

    page.goto("/#/day")
    page.locator(".chip", has_text="药物A").click()
    page.locator(".entry-line", has_text="药物A").wait_for()
    page.wait_for_timeout(1000)
    page.get_by_role("button", name="+1 杯").click()
    page.get_by_text("1 杯 · 500 ml").wait_for()
    assert page.evaluate("window.calls") == 0  # still collecting
    page.wait_for_timeout(2600)
    assert page.evaluate("window.calls") == 1  # two records, one call
    assert problems == []


def sheet_for(page, name):
    page.locator(".item-row .grow", has_text=name).click()
    sheet = page.locator("#sheet")
    sheet.get_by_role("heading", name=name).wait_for()
    return sheet


def until(check, what="it did not happen"):
    for _ in range(100):
        if check():
            return
        time.sleep(0.05)
    raise AssertionError(what)


def test_reminder_times_in_settings(page, client):
    client.put("/api/settings", json={"onboarded": 1})
    med = add_med(client, "药物A")
    page.goto("/#/settings")
    row = page.locator(".item-row", has_text="药物A")
    sheet = sheet_for(page, "药物A")
    add = sheet.get_by_role("button", name="＋ 加上")
    assert sheet.get_by_role("button", name="隔天").count() == 0  # nothing to repeat yet
    for n, hhmm in enumerate(("22:00", "13:00"), start=1):
        page.fill("#sheet-reminder", hhmm)
        add.click()
        page.wait_for_function("n => document.querySelectorAll('.time-chip').length === n", arg=n)
    assert config_item(client, med)["reminders"] == ["13:00", "22:00"]  # saved without 完成
    page.fill("#sheet-reminder", "13:00")
    add.click()
    sheet.get_by_text("这个钟点已经有了").wait_for()
    page.route("**/reminders", lambda route: route.fulfill(status=500, json={"detail": "坏了"}), times=1)
    page.fill("#sheet-reminder", "16:00")
    add.click()
    sheet.get_by_text("坏了").wait_for()
    assert page.input_value("#sheet-reminder") == "16:00" and add.is_enabled()
    sheet.get_by_role("button", name="去掉 13:00").click()
    page.wait_for_function("() => document.querySelectorAll('.time-chip').length === 1")
    assert config_item(client, med)["reminders"] == ["22:00"]
    assert "null" not in sheet.inner_text()
    sheet.get_by_role("button", name="完成").click()
    row.get_by_text("22:00").wait_for()

    # opened again before the list behind it caught up: still nothing lost
    page.route("**/api/config", lambda route: None)
    sheet_for(page, "药物A")
    page.fill("#sheet-reminder", "08:00")
    add.click()
    page.wait_for_function("() => document.querySelectorAll('.time-chip').length === 2")
    page.keyboard.press("Escape")
    sheet_for(page, "药物A")
    page.fill("#sheet-reminder", "15:00")
    add.click()
    page.wait_for_function("() => document.querySelectorAll('.time-chip').length === 3")
    assert config_item(client, med)["reminders"] == ["08:00", "15:00", "22:00"]
    page.unroute_all()

    client.put(f"/api/items/{med}/reminders", json={"times": [f"{h:02d}:00" for h in range(6)]})
    page.reload()
    sheet_for(page, "药物A")
    sheet.get_by_text("最多 6 个").wait_for()
    assert page.locator("#sheet-reminder").count() == 0 and add.count() == 0
    page.keyboard.press("Escape")
    sheet_for(page, "体温")
    assert "提醒" not in sheet.inner_text()


def test_the_interval_in_settings(page, client, clock):  # B29
    clock.now = datetime.now(timezone.utc)  # the browser has the real one
    today = clock.now.astimezone(ZoneInfo("Asia/Shanghai")).date()
    client.put("/api/settings", json={"onboarded": 1})
    med = add_med(client, "药物A", "23:59")
    page.goto("/#/settings")
    sheet = sheet_for(page, "药物A")
    each = {name: sheet.get_by_role("button", name=name, exact=True) for name in ("每天", "隔天", "每几天")}
    assert each["每天"].get_attribute("aria-pressed") == "true"
    assert not page.is_visible("#sheet-next") and not page.is_visible("#sheet-every")
    with page.expect_request("**/reminders") as sent:
        each["隔天"].click()
    assert sent.value.headers["x-tz"] == "Asia/Shanghai"  # the browser's own time zone
    page.locator("#sheet-next").wait_for()
    item = config_item(client, med)
    assert item["every"] == 2 and page.input_value("#sheet-next") == item["next"]
    assert each["隔天"].get_attribute("aria-pressed") == "true" and not page.is_visible("#sheet-every")

    # the next day, chosen by hand: saved a moment after the last digit
    later = (today + timedelta(days=3)).isoformat()
    page.fill("#sheet-reminder", "16:00")  # typed, not added yet
    with page.expect_response("**/api/config"):
        page.fill("#sheet-next", later)
    assert config_item(client, med)["next"] == later
    assert page.input_value("#sheet-reminder") == "16:00"
    page.fill("#sheet-next", "2020-01-01")
    page.wait_for_function("() => document.querySelector('#sheet .field-group .error').textContent")
    assert config_item(client, med)["next"] == later

    each["每几天"].click()
    page.locator("#sheet-every").wait_for()
    assert page.input_value("#sheet-every") == "3"
    page.locator("#sheet-every").select_text()
    page.keyboard.type("14")
    until(lambda: config_item(client, med)["every"] == 14)
    page.fill("#sheet-every", "5")
    with page.expect_request("**/reminders", timeout=500):  # closed at once: saved at once
        page.keyboard.press("Escape")
    until(lambda: config_item(client, med)["every"] == 5)
    page.locator(".item-row", has_text="药物A").get_by_text("每 5 天 23:59").wait_for()
    sheet_for(page, "药物A")
    each["每天"].click()
    page.locator("#sheet-next").wait_for(state="hidden")
    assert config_item(client, med)["every"] == 1


def test_water_reminders_in_settings(page, client):  # B29
    client.put("/api/settings", json={"onboarded": 1, "cup_ml": 250})
    page.goto("/#/settings")
    row = page.locator(".item-row", has_text="喝水")
    sheet = sheet_for(page, "喝水")
    switch = sheet.get_by_role("switch", name="提醒喝水")
    assert switch.get_attribute("aria-checked") == "false" and not page.is_visible("#water-every")
    switch.click()
    page.locator("#water-every").wait_for()
    assert [page.input_value(f"#water-{k}") for k in ("every", "from", "to", "goal")] == ["2", "10:00", "22:00", ""]
    page.fill("#water-every", "1.5")
    page.fill("#water-to", "01:30")
    page.fill("#water-goal", "6")
    wanted = {"water_remind": 1, "water_every": 90, "water_from": 600, "water_to": 90, "water_goal": 6}
    until(lambda: wanted.items() <= client.get("/api/settings").json().items())
    sheet.get_by_text("第二天").wait_for()
    sheet.get_by_text("1500 ml").wait_for()
    page.fill("#water-every", "20")  # too long: said so, not saved
    page.wait_for_function("() => document.querySelector('#sheet .field-group .error').textContent")
    page.fill("#water-goal", "")
    sheet.get_by_text("空着就不停").wait_for()
    assert client.get("/api/settings").json()["water_goal"] == 0
    assert client.get("/api/settings").json()["water_every"] == 90
    sheet.get_by_role("button", name="完成").click()
    row.get_by_text("每 1.5 小时").wait_for()
    sheet_for(page, "喝水")
    switch.click()
    page.locator("#water-every").wait_for(state="hidden")
    assert client.get("/api/settings").json()["water_remind"] == 0


def test_a_dose_put_on_another_day_has_no_time(page, client):  # B30
    client.put("/api/settings", json={"onboarded": 1})
    add_med(client, "药物A")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    for day, hint in ((today, "点一下记默认量和当前时间"), (today - timedelta(days=1), "点一下记默认量，")):
        page.goto(f"/#/day/{day}")
        page.get_by_text(hint).wait_for()
        chip = page.locator(".chip", has_text="药物A")
        chip.click()
        page.locator(".entry-line", has_text="药物A").wait_for()
        made, = client.get(f"/api/days/{day}").json()["entries"]
        assert (made["time"] is not None) == (day == today)
        page.locator(".entry-line", has_text="药物A").click()
        page.locator("#sheet").get_by_role("button", name="＋ 再记一次").click()
        assert bool(page.input_value("#sheet-time")) == (day == today)
        page.keyboard.press("Escape")
