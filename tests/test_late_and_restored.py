"""Presses that arrive after something was changed, and databases brought back from an export.
More cases next to test_healthy_pr8_review.py. All names and dates are made up."""

import json
import sqlite3
from datetime import timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import desk
from test_desk import (
    SHANGHAI, TORONTO, add_med, at, bodies, client, clock, config_item, create_app, db, dump, entries, get_feed,
    left, medication, press, record, remind_water, rows, set_times, waters,
)


def popup(client, reminder_id, headers=SHANGHAI):
    return next(r for r in get_feed(client, headers)["reminders"] if r["id"] == reminder_id)


def send(client, reminder, pressed, action="taken", key="k1", headers=SHANGHAI):
    """Press a button on a popup as it was synced. ``pressed`` is Shanghai time."""
    at_ = pressed.replace(" ", "T") + ":00+08:00"
    return press(client, action, reminder["id"], key, at_, headers, due=reminder["at"], rev=reminder["rev"]).json()["result"]


def written(db):
    return [row[:4] for row in entries(db)]


def restored(tmp_path, data, name="restored", **params):
    """A new database with this export in it."""
    c = TestClient(create_app(str(tmp_path / f"{name}.db")))
    c.__enter__()
    r = c.post("/api/import", json=data, params={"restore": "true", **params})
    assert r.status_code == 200, r.text
    return c


# ---------------------------------------------------------------- presses that arrive late

@pytest.fixture
def two(client, clock):
    """药物A (2.5) and 药物B at 13:00, as the desk synced them; then it went offline."""
    clock.now = at("2030-03-01 11:00")
    a, b = add_med(client, "药物A", "13:00", default_value=2.5), add_med(client, "药物B", "13:00")
    shown = popup(client, "med.20300301.1300")
    assert shown["body"] == "药物A、药物B"
    clock.now = at("2030-03-01 13:30")  # pressed at 13:01, still on its way
    return a, b, shown


CHANGES = {
    "one hidden": lambda c, a, b: c.patch(f"/api/items/{b}", json={"hidden": True}),
    "both hidden": lambda c, a, b: [c.patch(f"/api/items/{x}", json={"hidden": True}) for x in (a, b)],
    "their category hidden": lambda c, a, b: c.patch("/api/categories/meds", json={"hidden": True}),
    "one moved to another time": lambda c, a, b: set_times(c, b, "15:00"),
    "one without times": lambda c, a, b: set_times(c, b),
    "taken off and put back": lambda c, a, b: (set_times(c, a), set_times(c, a, "13:00")),
    "every two days, from tomorrow": lambda c, a, b: set_times(c, a, "13:00", every=2, next="2030-03-02"),
    "other amounts": lambda c, a, b: [c.patch(f"/api/items/{x}", json={"default_value": 9}) for x in (a, b)],
    "another name": lambda c, a, b: c.patch(f"/api/items/{a}", json={"name": "药物Z"}),
    "one more at that time": lambda c, a, b: set_times(c, add_med(c, "药物C"), "13:00"),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_a_press_records_what_the_popup_said(client, two, db, change):
    a, b, shown = two
    change(client, a, b)
    assert send(client, shown, "2030-03-01 13:01") == "ok"
    assert written(db) == [(a, "2030-03-01", "13:01", 2.5), (b, "2030-03-01", "13:01", 1.0)]


def test_a_popup_from_before_the_move_to_another_server(client, two, tmp_path):
    """There the times only count from the restore on; the popup came before that."""
    a, b, shown = two
    c = restored(tmp_path, client.get("/api/export.json").json())
    assert send(c, shown, "2030-03-01 13:01") == "ok"
    assert [e["item_id"] for e in c.get("/api/days/2030-03-01").json()["entries"]] == [a, b]


def test_a_popup_that_fits_nothing_that_is_known(client, clock, db, tmp_path):
    """The new server was set up from a file without 08:00, which the popup before the move still
    had. The morning's dose does not answer the evening's popup."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "22:00")
    record(client, med, "2030-03-01", "08:05")
    clock.now = at("2030-03-01 09:00")
    shown, morning = (popup(client, i) for i in ("med.20300301.2200", "med.20300302.0800"))
    data = client.get("/api/export.json").json()
    c = restored(tmp_path, {**data, "items": [{**i, "reminders": ["22:00"]} if i["id"] == med else i for i in data["items"]]})
    clock.now = at("2030-03-01 22:30")
    assert send(c, shown, "2030-03-01 22:01") == "ok"
    assert [e["time"] for e in c.get("/api/days/2030-03-01").json()["entries"]] == ["08:05", "22:01"]
    # 08:00 is not known there at all, and by the next file not even the day
    assert send(c, morning, "2030-03-02 08:01", key="k2") == "ok"
    assert [e["time"] for e in c.get("/api/days/2030-03-02").json()["entries"]] == ["08:01"]
    c = restored(tmp_path, {**data, "entries": [], "items": [
        {**i, "every": 3, "next": "2030-03-09", "next_set": "2030-03-09"} if i["id"] == med else i for i in data["items"]]}, "other")
    assert send(c, shown, "2030-03-01 22:01") == "ok"
    assert [e["time"] for e in c.get("/api/days/2030-03-01").json()["entries"]] == ["22:01"]


def test_a_press_for_something_that_was_deleted(client, two, db):
    a, b, shown = two
    client.delete(f"/api/items/{b}")
    assert send(client, shown, "2030-03-01 13:01") == "ok" and [e[0] for e in written(db)] == [a]
    client.delete(f"/api/items/{a}", params={"with_entries": "true"})
    assert send(client, shown, "2030-03-01 13:01", key="k2") == "stale" and written(db) == []


@pytest.mark.parametrize("rev", ["", "7", "AAAA", "一", "x" * 64, "KRM1MQ=="])
def test_a_rev_that_is_not_ours(client, two, db, rev):  # the convention's own check: answer "stale"
    before = dump(db, "desk_keys")
    assert send(client, {**two[2], "rev": rev}, "2030-03-01 13:01") == "stale"
    assert dump(db, "desk_keys") == before


def test_what_was_not_on_the_popup_comes_as_another_one(client, clock, two, db):
    """The desk never rings again for a reminder that was answered, so the rest needs its own id."""
    a, b, shown = two
    clock.now = at("2030-03-01 12:58")
    c = add_med(client, "药物C", "13:00")
    clock.now = at("2030-03-01 13:30")
    assert bodies(client)["med.20300301.1300"] == "药物A、药物B、药物C"
    assert send(client, shown, "2030-03-01 13:01") == "ok"
    now = bodies(client)
    assert "med.20300301.1300" not in now and now["med.20300301.1300.2"] == "药物C"
    assert now["med.20300302.1300"] == "药物A、药物B、药物C"  # tomorrow is one popup again
    # the first popup once more, on another computer: nothing new
    assert send(client, shown, "2030-03-01 13:02", key="k2") == "ok"
    rest = popup(client, "med.20300301.1300.2")
    assert send(client, rest, "2030-03-01 13:31", key="k3") == "ok"
    assert send(client, shown, "2030-03-01 13:03", key="k4") == "ok"
    assert [e[0] for e in written(db)] == [a, b, c]
    assert not [i for i in bodies(client) if i.startswith("med.20300301")]
    # what is ticked on the page does not split a popup that is on the screen
    record(client, a, "2030-03-02", "09:00")
    assert bodies(client)["med.20300302.1300"] == "药物B、药物C"


@pytest.mark.parametrize("change, body", [
    (lambda c, a: c.patch(f"/api/items/{a}", json={"hidden": True}), "药物C"),
    (lambda c, a: c.delete(f"/api/items/{a}", params={"with_entries": "true"}), "药物C"),
    (lambda c, a: c.delete(f"/api/entries/{c.get('/api/days/2030-03-01').json()['entries'][0]['id']}"), "药物A、药物C"),
], ids=["hidden", "deleted", "undone"])
def test_an_id_that_was_answered_never_comes_back(client, clock, two, change, body):
    """Whatever happens to what the first popup answered, the desk would not ring for that id again."""
    a, b, shown = two
    clock.now = at("2030-03-01 12:58")
    add_med(client, "药物C", "13:00")
    clock.now = at("2030-03-01 13:30")
    send(client, shown, "2030-03-01 13:01")
    change(client, a)
    now = bodies(client)
    assert now["med.20300301.1300.2"] == body and "med.20300301.1300" not in now
    send(client, popup(client, "med.20300301.1300.2"), "2030-03-01 13:31", key="k2")
    send(client, shown, "2030-03-01 13:02", key="k3")  # the first one, late, from another computer
    last = client.get("/api/days/2030-03-01").json()["entries"][-1]
    client.delete(f"/api/entries/{last['id']}")
    assert "med.20300301.1300.3" in bodies(client)


def test_undoing_a_cup_brings_its_popup_back(client, clock):
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    clock.now = at("2030-03-01 13:06")
    assert send(client, waters(client)[0], "2030-03-01 13:05", action="drink") == "ok"
    assert waters(client)[0]["id"] == "water.20300301.0705"
    client.delete(f"/api/entries/{client.get('/api/days/2030-03-01').json()['entries'][0]['id']}")
    ring = waters(client)[0]
    assert (ring["id"], ring["at"]) == ("water.20300301.0500.2", "2030-03-01T13:00:00+08:00")
    assert send(client, ring, "2030-03-01 13:06", action="skip", key="k2") == "ok"
    assert waters(client)[0]["id"] == "water.20300301.0706"


@pytest.mark.parametrize("action", ["drink", "skip"])
def test_a_computer_whose_clock_is_ahead(client, clock, action):
    """The press seems to come from the future: still the popup must not come back at once."""
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    clock.now = at("2030-03-01 13:00") + timedelta(seconds=58)
    assert send(client, waters(client)[0], "2030-03-01 13:01", action=action) == "ok"
    assert waters(client)[0]["at"] > "2030-03-01T14"
    clock.now += timedelta(seconds=2)
    assert waters(client)[0]["at"] == "2030-03-01T15:01:00+08:00"


def test_the_same_dose_written_down_since_the_sync(client, clock, two, db):
    a, b, shown = two
    record(client, a, "2030-03-01", "12:40")  # early, on the phone
    record(client, b, "2030-03-01", "13:20")  # after the press, before it arrived
    assert send(client, shown, "2030-03-01 13:01") == "ok"
    assert len(written(db)) == 2
    # the same popup on a second computer
    clock.now = at("2030-03-02 08:00")
    shown = popup(client, "med.20300302.1300")
    assert [send(client, shown, f"2030-03-02 13:0{k}", key=f"pc{k}") for k in (1, 2)] == ["ok", "ok"]
    assert len(written(db)) == 4
    # in the same second as the sync
    shown = popup(client, "med.20300303.1300")
    record(client, a, "2030-03-03", "12:00")
    assert send(client, shown, "2030-03-03 13:01", key="k3") == "ok"
    assert len(written(db)) == 6
    # and with the next day set after it was written down
    set_times(client, b, "13:00", every=2, next="2030-03-04")
    shown = popup(client, "med.20300304.1300")
    clock.now = at("2030-03-04 13:10")
    record(client, b, "2030-03-04", "13:05")
    set_times(client, b, "13:00", next="2030-03-06")
    assert send(client, shown, "2030-03-04 13:01", key="k4") == "ok"
    assert [e[0] for e in written(db)][6:] == [b, a]


def test_without_a_rev_as_things_are_now(client, clock, two, db):
    """Popups that were synced by 0.3.0 have none."""
    a, b, shown = two
    client.patch("/api/categories/meds", json={"hidden": True})
    assert send(client, {**shown, "rev": None}, "2030-03-01 13:01") == "stale"
    client.patch("/api/categories/meds", json={"hidden": False})
    set_times(client, b, "15:00")
    assert send(client, {**shown, "rev": None}, "2030-03-01 13:01", key="k2") == "ok"
    assert [e[0] for e in written(db)] == [a]


def test_the_morning_dose_does_not_answer_for_the_evening(client, clock, db):
    """Twice a day, both taken; then once a day, only in the evening. The evening's press was offline."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "22:00")
    clock.now = at("2030-03-01 08:05")
    record(client, med, "2030-03-01", "08:05")
    clock.now = at("2030-03-01 21:00")
    shown = popup(client, "med.20300301.2200")
    clock.now = at("2030-03-01 23:00")
    set_times(client, med, "22:00")
    assert send(client, shown, "2030-03-01 22:01") == "ok"
    assert [e[2] for e in written(db)] == ["08:05", "22:01"]


@pytest.mark.parametrize("how", ["set", "restored"])
def test_what_was_set_when_the_popup_was_synced(client, clock, db, how):
    """08:00 was still open then, and the dose written down after it was the one of 08:00. On the
    way the times changed twice: by them alone it would have answered the evening's popup."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "22:00")
    clock.now = at("2030-03-01 09:00")
    shown = popup(client, "med.20300301.2200")
    clock.now = at("2030-03-01 10:00")
    record(client, med, "2030-03-01")
    clock.now = at("2030-03-02 09:00")
    if how == "set":
        set_times(client, med, "22:00")
        clock.now = at("2030-03-02 10:00")
        set_times(client, med, "21:00", every=3)
    else:
        data = client.get("/api/export.json").json()
        data["items"] = [{**i, "reminders": ["22:00"]} if i["id"] == med else i for i in data["items"]]
        assert client.post("/api/import", json=data, params={"restore": "true"}).status_code == 200
    assert send(client, shown, "2030-03-01 22:01") == "ok"
    assert [e[2] for e in written(db)] == [None, "22:01"]


@pytest.mark.parametrize("was, early, becomes, count", [
    (1, True, {"every": 3}, 2),                         # daily then: the dose of the 2nd was the one of the 2nd
    (2, True, {"every": 1}, 1),                         # every two days then: it was the one of the 3rd, a day early
    (2, False, {"every": 2, "next": "2030-03-10"}, 1),  # due then, whatever comes next
])
def test_how_often_it_was_taken_when_the_popup_was_synced(client, clock, db, was, early, becomes, count):
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    set_times(client, med, "22:00", every=was)
    shown = popup(client, "med.20300303.2200")
    if early:
        clock.now = at("2030-03-02 21:00")
        record(client, med, "2030-03-02", "21:00")
    clock.now = at("2030-03-03 23:00")
    set_times(client, med, "22:00", **becomes)
    assert send(client, shown, "2030-03-03 22:01") == "ok" and len(written(db)) == count


def test_the_evening_of_a_day_it_was_taken(client, clock, db):
    """Set to every three days after the morning's dose, then an older dose is written down: the
    evening still rings, because of the morning, and its press is a second dose."""
    clock.now = at("2030-03-02 08:10")
    med = add_med(client, "药物A", "08:00", "20:00")
    record(client, med, "2030-03-02", "08:05")
    set_times(client, med, "08:00", "20:00", every=3)
    record(client, med, "2030-03-01", "09:00")
    clock.now = at("2030-03-02 08:20")
    shown = popup(client, "med.20300302.2000")
    clock.now = at("2030-03-02 20:02")
    assert send(client, shown, "2030-03-02 20:01") == "ok"
    assert [e[1:3] for e in written(db)] == [("2030-03-02", "08:05"), ("2030-03-01", "09:00"), ("2030-03-02", "20:01")]


@pytest.mark.parametrize("again", [True, False])
def test_pressed_on_the_way_to_another_time_zone(client, clock, db, again):
    """Every two days from the 1st. Pressed in Shanghai on the 2nd (asked again) or on the 3rd;
    it arrives from Toronto, where it still was the day before. It keeps the day and the hour
    of the place where it was pressed, as a record made there in the page does."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A")
    set_times(client, med, "08:00", every=2)
    if again:
        clock.now = at("2030-03-02 07:55")
    day = "02" if again else "03"
    shown = popup(client, f"med.203003{day}.0800")
    clock.now = at(f"2030-03-{day} 20:00")
    # the desk may write the moment it was due in any zone
    shown["at"] = at(f"2030-03-{day} 08:00").astimezone(timezone.utc).isoformat()
    assert send(client, shown, f"2030-03-{day} 08:01", headers=TORONTO) == "ok"
    assert [e[1:3] for e in written(db)] == [(f"2030-03-{day}", "08:01")]


@pytest.mark.parametrize("headers", [SHANGHAI, TORONTO])
def test_what_was_taken_before_the_flight(client, clock, db, headers):
    """Pressed in Shanghai a minute after 13:00 was recorded there, and pressed before that. By
    the clock in Toronto, where it arrives, neither was after it."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "13:00")
    shown = popup(client, "med.20300301.0800")
    clock.now = at("2030-03-01 13:10")
    record(client, med, "2030-03-01", "13:05")  # nothing in the morning: 08:00 is over and not asked for
    clock.now = at("2030-03-02 09:00")
    assert send(client, shown, "2030-03-01 13:06", headers=headers) == "ok" and len(written(db)) == 1
    assert send(client, shown, "2030-03-01 08:01", headers=headers, key="k2") == "ok" and len(written(db)) == 2


@pytest.mark.parametrize("due", [None, "13:00", "2031-01-01T00:00:00Z", 5])
def test_a_press_without_a_moment_it_was_due(client, two, db, due):
    a, b, shown = two
    assert send(client, {**shown, "at": due}, "2030-03-01 13:01") == "ok" and [e[0] for e in written(db)] == [a, b]


def test_replaced_settings_do_not_stay_for_ever(client, clock, db):
    a, b = add_med(client, "药物A", "08:00"), add_med(client, "药物B", "08:00")
    set_times(client, b, "22:00", every=2, next="2030-03-02")
    kept = "SELECT item_id, times, remind_every, remind_from FROM replaced_reminders WHERE times != '{}'"
    since = rows(db, "SELECT since FROM item_reminders")[0][0]
    assert rows(db, kept) == [(b, json.dumps({"08:00": since}), 1, None)]
    client.delete(f"/api/items/{b}")
    assert [r[0] for r in rows(db, "SELECT item_id FROM replaced_reminders")] == [a]
    conn = sqlite3.connect(db)
    conn.executemany("INSERT INTO replaced_reminders VALUES ('i_1', '{}', 1, NULL, 0, strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?))",
                     [("-31 days",), ("-29 days",)])
    conn.commit()
    conn.close()
    press(client, "ok", "med.20300301.0800")
    assert [r[0] for r in rows(db, "SELECT item_id FROM replaced_reminders")] == [a, "i_1"]


@pytest.mark.parametrize("pressed, day, time", [
    ("2030-03-01T22:30:00+08:00", "2030-03-01", "22:30"),   # by the clocks in Shanghai
    ("2030-03-01T09:30:00-05:00", "2030-03-01", "09:30"),   # in Toronto already
    ("2030-03-02T09:30:00+13:00", "2030-03-02", "09:30"),   # a day ahead of where it arrives
    ("2030-03-01T14:30:00Z", "2030-03-01", "09:30"),        # does not say where: where it arrives
    ("2030-03-01T14:30:00+00:00", "2030-03-01", "14:30")])  # a place where the clocks show UTC
def test_a_press_keeps_its_own_day_and_hour(client, clock, db, pressed, day, time):
    clock.now = at("2030-03-01 13:00")
    remind_water(client)
    med = add_med(client, "药物A", "22:00")
    shown, ring = popup(client, "med.20300301.2200"), waters(client)[0]
    clock.now = at("2030-03-02 09:00")
    for r, action in ((shown, "taken"), (ring, "drink")):
        answer = press(client, action, r["id"], action, pressed, TORONTO, due=r["at"], rev=r["rev"])
        assert answer.json() == {"result": "ok"}
    assert [e[:3] for e in written(db)] == [(med, day, time), ("water", day, time)]


def test_every_few_days_and_offline(client, clock, db):
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A")
    set_times(client, med, "08:00", "22:00", every=2)
    first, second, night = (popup(client, i) for i in ("med.20300301.2200", "med.20300303.0800", "med.20300303.2200"))
    clock.now = at("2030-03-06 12:00")
    # two popups, both pressed, the first a day late: two doses, although the second was a day early by then
    assert send(client, first, "2030-03-02 09:00") == "ok"
    assert send(client, second, "2030-03-03 08:10", key="k2") == "ok"
    assert send(client, night, "2030-03-03 22:10", key="k3") == "ok"
    assert [e[1:3] for e in written(db)] == [("2030-03-02", "09:00"), ("2030-03-03", "08:10"), ("2030-03-03", "22:10")]


def test_every_few_days_and_an_old_popup_on_another_computer(client, clock, db):
    """Asked for since the 1st, pressed on the 2nd: that was the dose of the 2nd, whatever a
    computer that was offline still rings for."""
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A")
    set_times(client, med, "22:00", every=2)
    first = popup(client, "med.20300301.2200")
    clock.now = at("2030-03-02 08:00")
    second = popup(client, "med.20300302.2200")
    clock.now = at("2030-03-02 09:00")
    assert send(client, first, "2030-03-02 09:00") == "ok"
    clock.now = at("2030-03-02 22:05")
    assert send(client, second, "2030-03-02 22:01", key="k2") == "ok"
    assert [e[1:3] for e in written(db)] == [("2030-03-02", "09:00")]


def test_every_few_days_and_taken_early_on_the_phone(client, clock, db):
    """The old popup is still there on a computer that was offline: pressing it is the same dose."""
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A")
    record(client, med, "2030-03-01", "11:00")
    set_times(client, med, "22:00", every=2)
    shown = popup(client, "med.20300303.2200")
    clock.now = at("2030-03-02 21:00")
    record(client, med, "2030-03-02", "21:00")
    assert send(client, shown, "2030-03-03 22:01") == "ok"
    assert len(written(db)) == 2 and config_item(client, med)["next"] == "2030-03-04"


def test_a_cup_is_as_big_as_when_it_was_pressed(client, clock, db):
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    shown = waters(client)[0]
    client.put("/api/settings", json={"cup_ml": 250})
    assert send(client, shown, "2030-03-01 13:01", action="drink") == "ok"
    client.patch("/api/items/water", json={"default_value": 300})
    clock.now = at("2030-03-01 13:02")
    shown = waters(client)[0]
    client.patch("/api/items/water", json={"default_value": 100})
    assert send(client, shown, "2030-03-01 15:10", action="drink", key="k2") == "ok"
    assert [e[3] for e in written(db)] == [500.0, 300.0]
    client.patch("/api/items/water", json={"hidden": True})
    assert send(client, shown, "2030-03-01 17:10", action="drink", key="k3") == "stale"


def test_which_skip_the_count_goes_from(client, clock, db):
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    # a computer that was offline had both on the screen, and the older one was pressed last
    for n, (reminder, pressed) in enumerate((("water.20300301.0700", "15:05"), ("water.20300301.0500", "15:07"))):
        press(client, "skip", reminder, key=f"k{n}", pressed=f"2030-03-01T{pressed}:00+08:00")
    clock.now = at("2030-03-01 15:10")
    press(client, "skip", "water.20300301.0900", key="ahead", pressed="2030-03-09T17:00:00+08:00")  # a clock that is wrong
    assert waters(client)[0]["at"] == "2030-03-01T17:07:00+08:00"
    # a cup from a popup, put at another time by hand: that time counts, not when the button was pressed
    press(client, "drink", "water.20300301.0800", key="drink", pressed="2030-03-01T15:09:00+08:00")
    cup, = client.get("/api/days/2030-03-01").json()["entries"]
    client.patch(f"/api/entries/{cup['id']}", json={"time": "15:08"})
    assert waters(client)[0]["at"] == "2030-03-01T17:08:00+08:00"


@pytest.mark.parametrize("many, amount, fits", [
    (9, 1, True), (10, 1, False), (6, 2.5, True), (7, 2.5, False), (4, 1000.5, True), (5, 1000.5, False)])
def test_a_popup_with_many_names(client, clock, db, many, amount, fits):
    """One click for all of them only as long as 64 characters can say what it confirmed."""
    clock.now = at("2030-03-01 11:00")
    on_it = [add_med(client, f"药物{k}", "13:00", default_value=amount) for k in range(many)]
    shown = popup(client, "med.20300301.1300")
    assert ("taken" in [a["id"] for a in shown.get("actions", [])]) == fits
    assert len(shown["rev"]) <= 64 and shown.get("actions") != []
    add_med(client, "药物Z", "13:00")
    for item_id in on_it:
        client.patch(f"/api/items/{item_id}", json={"default_value": 7})
    # pressed all the same, on an older popup of that id: it does not say what was on it
    assert send(client, shown, "2030-03-01 13:01") == ("ok" if fits else "stale")
    assert [(e[0], e[3]) for e in written(db)] == [(item_id, amount) for item_id in on_it if fits]
    assert send(client, shown, "2030-03-01 13:02", "ok", key="k2") == "ok"


def test_an_amount_comes_back_exactly():
    for amount in (1, 2.5, 0.1, 1 / 3, 1000, 99999.99, 1e-7):
        med = desk.Med("i_1", "药物A", {}, amount=amount)
        synced, listed = desk.read_rev(desk.make_rev([med], at("2030-03-01 11:00")))
        assert synced == at("2030-03-01 11:00") and listed == {desk.tag("i_1"): pytest.approx(amount, rel=1e-14)}


def test_a_press_reads_only_what_it_needs(client, clock, db, monkeypatch):
    clock.now = at("2029-06-01 08:00")
    daily, second = add_med(client, "药物A", "13:00"), add_med(client, "药物B")
    set_times(client, second, "13:00", every=99)
    remind_water(client)
    conn = sqlite3.connect(db)
    for k in range(400, -1, -1):
        day = (at("2030-03-01 12:00") - timedelta(days=k)).date().isoformat()
        conn.executemany("INSERT INTO entries (date, item_id, value, time) VALUES (?, ?, 1, '13:00')",
                         [(day, item) for item in (daily, second, "water")])
        conn.execute("INSERT INTO reminder_done (item_id, date, time, status) VALUES ('water', ?, '05:00', 'skipped')", (day,))
    conn.commit()
    conn.close()
    clock.now = at("2030-03-01 14:00")
    got = []
    decide = desk.press
    monkeypatch.setattr(desk, "press", lambda act, meds, water, tz: (got.append((meds, water)), decide(act, meds, water, tz))[1])
    for key, reminder, action in (("k1", "med.20300228.1300", "taken"), ("k2", "water.20300228.0500", "drink"),
                                  ("k3", "whatever", "later")):
        press(client, action, reminder, key=key, pressed="2030-03-01T13:38:00+08:00")
    (meds, no_water), (no_meds, water), nothing = got
    assert [len(m.doses) for m in meds] == [102, 102] and no_water is None  # 99 days back is the longest interval
    assert no_meds == [] and len(water.cups) == 3 and len(water.answered) == 3 and len(water.skips) == 1
    assert nothing == ([], None)


@pytest.mark.parametrize("dose", [("2030-03-01", None), ("2030-03-01", "10:00")])
def test_a_second_dose_written_down_since_the_sync(client, clock, db, dose):
    """08:00 was settled before the sync, so the next dose is the one of 13:00: its popup is answered."""
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "13:00", "22:00")
    record(client, med, "2030-03-01", "08:05")
    clock.now = at("2030-03-01 09:00")
    shown, night = (popup(client, i) for i in ("med.20300301.1300", "med.20300301.2200"))
    clock.now = at("2030-03-01 12:50")
    record(client, med, *dose)
    assert list(bodies(client))[0] == "med.20300301.2200"
    clock.now = at("2030-03-01 22:30")
    assert send(client, shown, "2030-03-01 13:01") == "ok" and len(written(db)) == 2
    assert send(client, night, "2030-03-01 22:01", key="k2") == "ok" and len(written(db)) == 3


# ---------------------------------------------------------------- brought back from an export

def test_restored_in_the_evening_in_toronto(client, clock, tmp_path):
    clock.now = at("2030-03-01 20:00", "America/Toronto")  # already the 2nd in UTC
    med = add_med(client, "药物A")
    set_times(client, med, "22:00", every=2, headers=TORONTO)
    assert "med.20300301.2200" in bodies(client, TORONTO)
    c = restored(tmp_path, client.get("/api/export.json").json())
    assert "med.20300301.2200" in bodies(c, TORONTO) and config_item(c, med, TORONTO)["next"] == "2030-03-01"


def test_undoing_a_dose_after_a_restore(client, clock, tmp_path):
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    record(client, med, "2030-02-28", "08:00")
    record(client, "mood_01", "2030-03-09")  # dated later, written earlier: the order of writing is what counts
    set_times(client, med, "22:00", every=3, next="2030-03-01")
    record(client, med, "2030-03-01", "09:00")
    c = restored(tmp_path, client.get("/api/export.json").json())
    for one in (client, c):
        assert config_item(one, med)["next"] == "2030-03-04"
        one.delete(f"/api/entries/{one.get('/api/days/2030-03-01').json()['entries'][0]['id']}")
        assert config_item(one, med)["next"] == "2030-03-01" and "med.20300301.2200" in bodies(one)


@pytest.mark.parametrize("change", ["deleted", "edited"])
def test_restored_where_an_older_record_is_gone(client, clock, change):
    """It comes back behind the dose that was written down after 「下次」 was set. That one still counts."""
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    old = record(client, med, "2030-02-28", "08:00")
    set_times(client, med, "22:00", every=3, next="2030-03-01")
    record(client, med, "2030-03-01", "09:00")
    data = client.get("/api/export.json").json()
    if change == "deleted":
        client.delete(f"/api/entries/{old['id']}")
    else:
        client.patch(f"/api/entries/{old['id']}", json={"time": "08:30"})
    r = client.post("/api/import", json=data, params={"restore": "true"})
    assert r.json()["entries"] == 1 and config_item(client, med)["next"] == "2030-03-04"


def test_a_dose_that_was_written_down_late(client, clock, tmp_path):
    """The export is by date. What counts from 「下次」 on goes by the order of writing."""
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    record(client, med, "2030-02-28", "22:00")
    set_times(client, med, "22:00", every=3, next="2030-03-01")
    record(client, med, "2030-02-20", "22:00")
    c = restored(tmp_path, client.get("/api/export.json").json())
    assert config_item(client, med)["next"] == config_item(c, med)["next"] == "2030-03-01"


def test_a_deleted_record_goes_back_where_it_was(client, clock):
    """Taken in the morning, then set to every two days from that day on, taken again at seven:
    22:00 still rings. So it does when the morning's record was deleted and is brought back."""
    clock.now = at("2030-03-01 10:40")
    med = add_med(client, "药物A", "20:00", "22:00")
    first = record(client, med, "2030-03-01", "10:33")
    set_times(client, med, "20:00", "22:00", every=2, next="2030-03-01")
    clock.now = at("2030-03-01 19:02")
    record(client, med, "2030-03-01", "19:01")
    before, data = bodies(client), client.get("/api/export.json").json()
    assert list(before)[0] == "med.20300301.2200"
    client.delete(f"/api/entries/{first['id']}")
    assert client.post("/api/import", json=data, params={"restore": "true"}).json()["entries"] == 1
    assert bodies(client) == before and client.get("/api/export.json").json()["entries"] == data["entries"]


def test_restored_into_a_server_that_was_used(client, clock, tmp_path):
    """Its own records have some of the ids. The ones from the file stay in their order."""
    c = restored(tmp_path, {**client.get("/api/export.json").json(), "entries": []})
    for k in range(4):
        record(c, "water", "2030-03-02", f"0{k}:00")
    c.delete("/api/entries/2")
    file = [{"id": k, "date": "2030-03-01", "item_id": "water", "value": 500, "time": f"0{k}:00"} for k in (1, 2, 3, 9)]
    assert c.post("/api/import", json={"format": "health-log", "version": 1, "entries": file}).json()["entries"] == 4
    found = {e["id"]: e["time"] for e in c.get("/api/days/2030-03-01").json()["entries"]}
    assert [found[k] for k in sorted(found)] == ["01:00", "02:00", "03:00", "09:00"] and max(found) == 8


def test_restored_where_a_cup_was_changed(client, clock):
    """The old one comes back next to it, with the highest id. That says nothing about the dose
    taken since the backup."""
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    cup = record(client, "water", "2030-03-01")
    record(client, med, "2030-03-01", "07:00")
    set_times(client, med, "22:00", every=2, next="2030-03-01")
    data = client.get("/api/export.json").json()
    clock.now = at("2030-03-01 22:10")
    record(client, med, "2030-03-01", "22:05")
    client.patch(f"/api/entries/{cup['id']}", json={"value": 250})
    assert client.post("/api/import", json=data, params={"restore": "true"}).json()["entries"] == 1
    assert config_item(client, med)["next"] == "2030-03-03"


def test_doses_taken_since_the_backup_count(client, clock, tmp_path):
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    record(client, med, "2030-02-28", "22:00")
    set_times(client, med, "22:00", every=2, next="2030-03-01")
    record(client, med, "2030-03-01", "22:00")
    data = client.get("/api/export.json").json()
    # a new server, used for a night before the backup was brought back: its ids start from 1 again
    empty = {**data, "entries": [], "items": [{**i, "every": 1, "next": None, "next_set": None} for i in data["items"]]}
    clock.now = at("2030-03-04 00:30")
    c = restored(tmp_path, empty)
    record(c, med, "2030-03-04", "00:30")  # that is still the night of the 3rd
    assert c.post("/api/import", json=data, params={"restore": "true"}).json()["entries"] == 2
    assert config_item(c, med)["next"] == "2030-03-05"


def test_an_export_from_0_3_0(client, clock, tmp_path):
    """It only has the next day as it was worked out. What is left of the day it was taken still rings."""
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    set_times(client, med, "09:00", "20:00", every=2)
    record(client, med, "2030-03-01", "09:00")
    data = client.get("/api/export.json").json()
    for i in data["items"]:
        del i["next_set"], i["next_set_after"]
    clock.now = at("2030-03-01 10:00")
    c = restored(tmp_path, data)
    assert list(bodies(c))[:3] == ["med.20300301.2000", "med.20300303.0900", "med.20300303.2000"]
    assert config_item(c, med)["next"] == "2030-03-03"


def test_entries_that_look_the_same_are_all_kept(client, clock, tmp_path, db):
    clock.now = at("2030-03-01 12:00")
    med = add_med(client, "药物A")
    for _ in range(5):
        record(client, "water", "2030-03-01")  # five taps on +1
    for _ in range(2):
        record(client, med, "2030-03-01", "11:00")
    data = client.get("/api/export.json").json()
    c = restored(tmp_path, data)
    assert len(rows(str(tmp_path / "restored.db"), "SELECT id FROM entries")) == 7
    again = c.post("/api/import", json=data).json()
    assert (again["entries"], again["skipped"]) == (0, 7)
    # two of the five are gone here: two come back
    for e in client.get("/api/days/2030-03-01").json()["entries"][-2:]:
        client.delete(f"/api/entries/{e['id']}")
    assert client.post("/api/import", json=data).json()["entries"] == 2 and len(entries(db)) == 7


def test_a_cup_that_comes_back_counts_from_when_it_was_drunk(client, clock, db):
    clock.now = at("2030-03-01 10:00")
    remind_water(client)
    record(client, "water", "2030-03-01")  # a tap: no time, so when it was written down matters
    data = client.get("/api/export.json").json()
    assert waters(client)[0]["at"] == "2030-03-01T12:00:00+08:00"
    client.delete(f"/api/entries/{data['entries'][0]['id']}")
    clock.now = at("2030-03-01 11:30")
    client.post("/api/import", json=data, params={"restore": "true"})
    assert waters(client)[0]["at"] == "2030-03-01T12:00:00+08:00"


def test_the_popup_a_record_answered_comes_back_with_it(client, clock, tmp_path):
    clock.now = at("2030-03-01 11:00")
    remind_water(client)
    med = add_med(client, "药物A", "22:00")
    ring, night = waters(client)[0], popup(client, "med.20300301.2200")
    clock.now = at("2030-03-02 08:00")
    send(client, ring, "2030-03-01 13:01", action="drink", key="k1")
    send(client, night, "2030-03-02 08:00", key="k2")
    record(client, "mood_01", "2030-03-02")
    data = client.get("/api/export.json").json()
    assert [e.get("reminder") for e in data["entries"]] == ["water.20300301.0500", "med.20300301.2200", None]
    assert "reminder" not in client.get("/api/days/2030-03-02").json()["entries"][0]  # only in the file
    path = str(tmp_path / "restored.db")
    c = restored(tmp_path, data)
    tied = "SELECT r.item_id, r.date, r.time, r.status, e.date FROM reminder_done r JOIN entries e ON e.id = r.entry_id"
    assert rows(path, tied) == [("water", "2030-03-01", "05:00", "taken", "2030-03-01"),
                                (med, "2030-03-01", "22:00", "taken", "2030-03-02")]
    # pressed on another computer, or sent once more after the move: still the same cup and the same dose
    assert send(c, ring, "2030-03-01 13:05", action="drink", key="k3") == "ok"
    assert send(c, night, "2030-03-02 08:05", key="k4") == "ok"
    assert len(entries(path)) == 3
    # merged without 还原, what is already here stays as it is
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM reminder_done")
    conn.commit()
    conn.close()
    c.post("/api/import", json=data)
    assert rows(path, tied) == []
    c.post("/api/import", json=data, params={"restore": "true"})
    assert len(rows(path, tied)) == 2


@pytest.mark.parametrize("item, entry", [({"next_set": "3月2日"}, {}), ({"next_set_after": "x"}, {}), ({}, {"reminder": "昨晚的"}),
                                         ({}, {"reminder": "med.20300230.1300"}), ({}, {"created_at": "昨天"}), ({}, {"id": "7"})])
def test_a_file_with_a_mistake_changes_nothing(client, clock, db, item, entry):
    clock.now = at("2030-03-01 08:00")
    med = add_med(client, "药物A")
    set_times(client, med, "22:00", every=2)
    record(client, med, "2030-03-01", "07:00")
    data = client.get("/api/export.json").json()
    data["items"] = [{**i, **item} if i["id"] == med else i for i in data["items"]]
    data["entries"] = [{**data["entries"][0], "time": "07:30", **entry}, data["entries"][0]]
    before = dump(db)
    assert client.post("/api/import", json=data, params={"restore": "true"}).status_code == 422
    assert dump(db) == before


# ---------------------------------------------------------------- the day the interval is set

def test_every_few_days_set_after_the_morning_dose(client, clock):
    """The day it was taken stays a day for it: the evening still rings."""
    assert left(medication("08:00 20:00", "03-10 08:05", every=2, start="03-12", after=1)) == \
        ["03-10 20:00", "03-12 08:00", "03-12 20:00"]
    assert left(medication("08:00 20:00", "03-10 08:05", "03-10 20:05", every=2, start="03-12", after=2)) == \
        ["03-12 08:00", "03-12 20:00"]
    clock.now = at("2030-03-01 07:00")
    med = add_med(client, "药物A", "08:00", "20:00")
    clock.now = at("2030-03-01 10:00")
    record(client, med, "2030-03-01", "08:05")
    assert set_times(client, med, "08:00", "20:00", every=2)["next"] == "2030-03-03"
    assert list(bodies(client))[:2] == ["med.20300301.2000", "med.20300303.0800"]
