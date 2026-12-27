"""Reminders for 小修桌面. B1–B21 are the numbers in the spec's checklist; B15, B18 and the
/api/desk/today half of B6 come with the small window. All names and dates are made up."""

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


def set_times(client, item_id, *times):
    r = client.put(f"/api/items/{item_id}/reminders", json={"times": list(times)})
    assert r.status_code == 200, r.text
    return r.json()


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


def config_item(client, item_id):
    return next(i for c in client.get("/api/config").json()["categories"] for i in c["items"] if i["id"] == item_id)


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
    # only the reminders are here so far: no small window, so nothing opens one
    assert data["windows"] == []
    taken = [{"id": "taken", "label": "都吃了"}]
    assert data["reminders"][:3] == [
        {"id": "med.20300301.1300", "at": "2030-03-01T13:00:00+08:00", "title": "该吃药了", "body": "13:00 · 2 样",
         "actions": taken, "late": 240},
        {"id": "med.20300301.2200", "at": "2030-03-01T22:00:00+08:00", "title": "该吃药了", "body": "22:00 · 1 样",
         "actions": taken, "late": 240},
        {"id": "med.20300302.1300", "at": "2030-03-02T13:00:00+08:00", "title": "该吃药了", "body": "13:00 · 2 样",
         "actions": taken, "late": 240},
    ]
    assert data["reminders"][-1]["id"] == "med.20300308.1300"  # as far as "through"

    set_times(client, "water", "13:30")
    waters = [r for r in get_feed(client)["reminders"] if r["id"].startswith("water")]
    assert waters[0] == {
        "id": "water.20300301.1330", "at": "2030-03-01T13:30:00+08:00", "title": "该喝水了", "body": "13:30",
        "actions": [{"id": "drink", "label": "喝了 +1"}, {"id": "skip", "label": "跳过"}], "late": 90}


def test_medication_comes_first_at_the_same_moment(client, clock):
    set_times(client, "water", "13:00")
    add_med(client, "药物A", "13:00")
    clock.now = at("2030-03-01 12:00")
    assert list(bodies(client))[2:4] == ["med.20300301.1300", "water.20300301.1300"]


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
    assert bodies(client)["med.20300301.1300"] == "13:00 · 2 样"
    record(client, a, "2030-03-01", "13:10")
    assert bodies(client)["med.20300301.1300"] == "13:00 · 1 样"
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
    assert get_feed(client)["badge"] == {"count": 1, "text": "1 样还没记"}
    record(client, med, "2030-03-01", "13:00")
    client.patch("/api/items/water", json={"hidden": True})
    assert get_feed(client)["badge"] is None


def test_feed_changes_nothing(client, clock, db):  # B6
    add_med(client, "药物A", "13:00")
    set_times(client, "water", "15:00")
    record(client, "water", "2030-03-01")
    clock.now = at("2030-03-01 13:20")
    before = dump(db)
    get_feed(client)
    get_feed(client, TORONTO)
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
    assert data["through"] == every[200].isoformat()  # the first one that did not fit


def test_names_never_leave(client, clock):  # B17
    client.patch("/api/categories/meds", json={"name": "分类甲"})
    client.patch("/api/items/water", json={"name": "白开水"})
    names = ["药物A", "药物B 50mg", "白开水", "分类甲", "片"]
    for name in names[:2]:
        add_med(client, name, "08:00", "13:00", unit="片", default_value=2)
    set_times(client, "water", "10:00")
    record(client, "water", "2030-03-01")
    for now in ("2030-03-01 07:00", "2030-03-01 13:20", "2030-03-02 09:00"):
        clock.now = at(now)
        text = client.get("/api/desk", headers=SHANGHAI).text
        assert not [n for n in names if n in text]


# ---------------------------------------------------------------- buttons

@pytest.fixture
def due(client, clock):
    """Two medications and water, all due at 13:00 on 2030-03-01; it is 13:38."""
    clock.now = at("2030-03-01 12:00")
    a = add_med(client, "药物A", "13:00", default_value=2.5)
    b = add_med(client, "药物B", "13:00")
    set_times(client, "water", "13:00")
    clock.now = at("2030-03-01 13:38")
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
    "med.2030030１.1300", "med.20300230.1300", "med.20301301.1300", "med.00000101.1300", "med.20300301.2400",
    "med.20300301.1360", None, 5, ["med.20300301.1300"]])
def test_act_on_something_that_is_not_a_reminder(client, due, db, reminder):  # row 5
    check_only_the_key(client, db, "refused", "taken", reminder)


@pytest.mark.parametrize("action, cls", [("drink", "med"), ("skip", "med"), ("taken", "water"), ("pick", "water"),
                                         ("nope", "med"), (None, "med"), (["taken"], "med")])
def test_act_with_a_button_the_class_does_not_have(client, due, db, action, cls):  # row 6
    check_only_the_key(client, db, "refused", action, f"{cls}.20300301.1300")


@pytest.mark.parametrize("pressed", ["2030-03-01T13:38:00", "2030-03-01", "13:38", "", None, 1900000000,
                                     "9999-12-31T23:59:59-12:00"])
def test_act_without_a_usable_time(client, due, db, pressed):  # row 7
    check_only_the_key(client, db, "refused", "taken", "med.20300301.1300", pressed=pressed)


def test_act_on_a_time_nobody_has(client, due, db):  # row 8
    a, b = due
    check_only_the_key(client, db, "stale", "taken", "med.20300301.1301")
    set_times(client, a)
    client.patch(f"/api/items/{b}", json={"hidden": True})
    assert press(client, "taken", "med.20300301.1300", key="k2").json() == {"result": "stale"}
    client.patch("/api/categories/measures", json={"hidden": True})
    assert press(client, "drink", "water.20300301.1300", key="k3").json() == {"result": "stale"}
    assert entries(db) == []


@pytest.mark.parametrize("action", ["pick", "ok"])
def test_act_that_only_says_seen(client, due, db, action):  # row 9
    check_only_the_key(client, db, "ok", action, "med.20300301.1300")
    assert bodies(client)["med.20300301.1300"] == "13:00 · 2 样"


def test_taken_records_what_is_left(client, due, db):  # row 10
    a, b = due
    assert press(client, "taken", "med.20300301.1300").json() == {"result": "ok"}
    assert entries(db) == [(a, "2030-03-01", "13:38", 2.5, None, None, "manual"),
                           (b, "2030-03-01", "13:38", 1.0, None, None, "manual")]
    assert rows(db, "SELECT item_id, date, time, status, entry_id FROM reminder_done ORDER BY entry_id") == [
        (a, "2030-03-01", "13:00", "taken", 1), (b, "2030-03-01", "13:00", "taken", 2)]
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
    assert press(client, "drink", "water.20300301.1300").json() == {"result": "ok"}
    assert entries(db) == [("water", "2030-03-01", "13:38", 330.0, None, None, "manual")]
    assert "water.20300301.1300" not in bodies(client)


def test_skip(client, due, db):  # row 11
    assert press(client, "skip", "water.20300301.1300").json() == {"result": "ok"}
    assert entries(db) == []
    assert rows(db, "SELECT item_id, date, time, status, entry_id FROM reminder_done") == [
        ("water", "2030-03-01", "13:00", "skipped", None)]
    assert "water.20300301.1300" not in bodies(client)


def test_a_press_is_recorded_at_the_moment_it_was_made(client, clock, db):  # B9
    clock.now = at("2030-03-01 12:00")
    add_med(client, "药物A", "11:00")
    clock.now = at("2030-03-07 09:00")  # it could only be sent five days later
    r = press(client, "taken", "med.20300302.1100", pressed="2030-03-02T03:30:00+00:00")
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


# ---------------------------------------------------------------- records settle reminders

@pytest.mark.parametrize("times, day, hhmm, claimed", [  # B10: the spec's five examples
    (["22:00"], "2030-03-02", "00:30", ("2030-03-01", "22:00")),
    (["22:00"], "2030-03-01", "18:30", ("2030-03-01", "22:00")),
    (["22:00"], "2030-03-01", "15:00", None),
    (["10:00", "19:00"], "2030-03-01", "19:05", ("2030-03-01", "19:00")),
    (["22:00"], "2030-03-01", "21:00", ("2030-03-01", "22:00")),
    # the edges of the window count, a minute more does not
    (["12:00"], "2030-03-01", "06:00", ("2030-03-01", "12:00")),
    (["12:00"], "2030-03-01", "05:59", None),
    (["12:00"], "2030-03-02", "00:00", ("2030-03-01", "12:00")),
    (["12:00"], "2030-03-02", "00:01", None),
    # a tie goes to the earlier one
    (["10:00", "14:00"], "2030-03-01", "12:00", ("2030-03-01", "10:00")),
    # without a time: the first one left that day
    (["10:00", "19:00"], "2030-03-01", None, ("2030-03-01", "10:00")),
])
def test_a_record_settles_the_nearest_reminder(client, times, day, hhmm, claimed):
    med = add_med(client, "药物A", *times)
    entry = record(client, med, day, hhmm)
    assert entry["claimed"] == (dict(zip(("date", "time"), claimed)) if claimed else None)


def test_two_records_settle_two_reminders(client):
    med = add_med(client, "药物A", "10:00", "12:00")
    claimed = [record(client, med, "2030-03-01", "11:50")["claimed"] for _ in range(3)]
    assert claimed == [{"date": "2030-03-01", "time": "12:00"}, {"date": "2030-03-01", "time": "10:00"}, None]


def test_records_of_other_items_settle_nothing(client):
    assert record(client, "mood_01", "2030-03-01")["claimed"] is None
    assert record(client, "water", "2030-03-01")["claimed"] is None  # water without times


def test_editing_and_importing_records_settle_nothing(client, clock, db):  # B10
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A", "22:00")
    entry = record(client, med, "2030-03-01", "11:00")  # 13 hours after last night's, 11 before tonight's
    assert entry["claimed"] is None
    client.patch(f"/api/entries/{entry['id']}", json={"time": "21:30"})
    data = client.get("/api/export.json").json()
    data["entries"].append({"date": "2030-03-01", "item_id": med, "value": 1, "time": "21:45"})
    assert client.post("/api/import", json=data).json()["entries"] == 1
    assert rows(db, "SELECT * FROM reminder_done") == []
    assert "med.20300301.2200" in bodies(client)


def test_deleting_the_record_brings_the_reminder_back(client, clock):  # B11
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A", "13:00")
    clock.now = at("2030-03-01 13:20")
    entry = record(client, med, "2030-03-01", "13:10")
    assert "med.20300301.1300" not in bodies(client)
    assert client.delete(f"/api/entries/{entry['id']}").status_code == 200
    assert "med.20300301.1300" in bodies(client)


def test_the_same_rid_adds_one_record(client, db):  # B12
    med = add_med(client, "药物A", "13:00")
    rid = {"X-Rid": "0f8fad5b-d9cb-469f-a165-70867728950e"}
    first = record(client, med, "2030-03-01", "13:10", headers=rid)
    assert record(client, med, "2030-03-01", "13:10", headers=rid) == first
    assert first["claimed"] == {"date": "2030-03-01", "time": "13:00"}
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
    assert config_item(client, "water")["remindable"] is True
    lh = config_item(client, "lh")
    assert lh["remindable"] is False and lh["reminders"] == []

    def put(item_id, times):
        return client.put(f"/api/items/{item_id}/reminders", json={"times": times})

    assert put("nope", ["13:00"]).status_code == 404
    for item_id in ("lh", "temperature", "mood_01", "period"):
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


def test_a_late_dose_does_not_use_up_the_next_reminder(client, clock):
    clock.now = at("2030-03-01 09:00")
    med = add_med(client, "药物A", "08:00", "13:00")
    assert record(client, med, "2030-03-01", "10:20")["claimed"] == {"date": "2030-03-01", "time": "08:00"}
    assert next(iter(bodies(client))) == "med.20300301.1300"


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
    med = add_med(client, "药物A", "22:00", "13:00")
    set_times(client, "water", "10:00")
    record(client, med, "2030-03-01", "13:10", headers={"X-Rid": "12345678"})
    text = client.get("/api/export.json").text
    data = json.loads(text)
    times = {i["id"]: i["reminders"] for i in data["items"]}
    assert times[med] == ["13:00", "22:00"] and times["water"] == ["10:00"] and times["lh"] == []
    assert not [word for word in ("reminder_done", "desk_keys", "since", "12345678") if word in text]
    old = {**data, "items": [{k: v for k, v in i.items() if k != "reminders"} for i in data["items"]]}

    def load(name, body, **params):
        with TestClient(create_app(str(tmp_path / f"{name}.db"))) as c:
            r = c.post("/api/import", json=body, params=params)
            assert r.status_code == 200, r.text
            return {i: config_item(c, i)["reminders"] for i in (med, "water")}

    clock.now = at("2030-03-01 15:00")
    assert load("merge", data) == {med: ["13:00", "22:00"], "water": []}  # water was already there
    assert load("restore", data, restore="true") == {med: ["13:00", "22:00"], "water": ["10:00"]}
    assert load("restore", old, restore="true") == {med: ["13:00", "22:00"], "water": ["10:00"]}  # none in the file
    with TestClient(create_app(str(tmp_path / "restore.db"))) as c:
        assert next(iter(bodies(c))) == "med.20300301.2200"  # restored times count from the restore

    bad = {**data, "items": [{**i, "reminders": ["25:00"]} if i["id"] == med else i for i in data["items"]]}
    assert client.post("/api/import", json=bad, params={"restore": "true"}).status_code == 422
    assert config_item(client, med)["reminders"] == ["13:00", "22:00"]


def test_version_and_upgrade(client, db, tmp_path, monkeypatch):
    assert client.get("/api/health").json() == {"ok": True, "schema": 3, "version": "0.2.0"}
    # a database from before 0.2 keeps everything it has
    from app import db as store
    old_dir = tmp_path / "migrations"
    old_dir.mkdir()
    for sql in sorted(store.MIGRATIONS_DIR.glob("*.sql"))[:2]:
        (old_dir / sql.name).write_text(sql.read_text(encoding="utf-8"), encoding="utf-8")
    path = str(tmp_path / "old.db")
    with monkeypatch.context() as m:
        m.setattr(store, "MIGRATIONS_DIR", old_dir)
        conn = store.connect(path)
        assert store.migrate(conn) == 2
        main.seed(conn)
        conn.execute("INSERT INTO entries (date, item_id, value) VALUES ('2030-03-01', 'water', 500)")
        conn.commit()
        conn.close()
    before = dump(path, "schema_version", "sqlite_sequence")
    with TestClient(create_app(path)) as c:
        assert c.get("/api/health").json()["schema"] == 3
        assert record(c, "water", "2030-03-01")["claimed"] is None
    assert set(before) <= set(dump(path))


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
    assert data["reminders"][0]["at"].endswith("+08:00")  # the browser's own time zone
    for action, left, result in (("later", 2, "ok"), ("taken", 0, "ok"), ("taken", 0, "ok")):
        page.goto("about:blank")
        page.goto(f"/desk/sync.html#act=med.20300301.1300:{action}")
        answer, data = printed(page)
        assert answer == {"按键": action, "状态码": 200, "回答": result}
        assert data["badge"]["count"] == left + 1  # + water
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


def test_reminder_times_in_settings(page, client):
    client.put("/api/settings", json={"onboarded": 1})
    med = add_med(client, "药物A")
    page.goto("/#/settings")
    row = page.locator(".item-row", has_text="药物A")
    row.locator(".grow").click()
    sheet = page.locator("#sheet")
    add = sheet.get_by_role("button", name="＋ 加上")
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
    row.locator(".grow").click()
    page.fill("#sheet-reminder", "08:00")
    add.click()
    page.wait_for_function("() => document.querySelectorAll('.time-chip').length === 2")
    page.keyboard.press("Escape")
    row.locator(".grow").click()
    page.fill("#sheet-reminder", "15:00")
    add.click()
    page.wait_for_function("() => document.querySelectorAll('.time-chip').length === 3")
    assert config_item(client, med)["reminders"] == ["08:00", "15:00", "22:00"]
    page.unroute_all()

    client.put(f"/api/items/{med}/reminders", json={"times": [f"{h:02d}:00" for h in range(6)]})
    page.reload()
    row.locator(".grow").click()
    sheet.get_by_text("最多 6 个").wait_for()
    assert page.locator("#sheet-reminder").count() == 0 and add.count() == 0
    page.keyboard.press("Escape")
    page.locator(".item-row .grow", has_text="体温").click()
    assert "每天提醒" not in sheet.inner_text()
