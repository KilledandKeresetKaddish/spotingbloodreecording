"""The small window 「吃药喝水」 of 小修桌面. B6, B15 and B18 are the numbers in the spec's
checklist. All names and dates are made up."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from test_desk import (
    SHANGHAI, TORONTO, add_med, at, bodies, client, clock, config_item, create_app, db, dump, entries, get_feed, page,
    press, record, remind_water, rows, set_times, site, until, waters,
)
from test_late_and_restored import popup, restored, send, written


def today(client, headers=SHANGHAI):
    r = client.get("/api/desk/today", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def med(client, item_id):
    return next(m for m in today(client)["meds"] if m["id"] == item_id)


def pending(client, item_id):
    return [p["id"] for p in med(client, item_id)["pending"]]


def skip(client, item_id, reminder, status=200):
    """「不吃」. Returns what takes this very one back."""
    which = {"item_id": item_id, "reminder": reminder}
    r = client.post("/api/desk/skip", json=which, headers=SHANGHAI)
    assert r.status_code == status, r.text
    return {**which, "op": r.json().get("op")}


def take_back(client, skipped, status=200):
    r = client.delete("/api/desk/skip", params=skipped, headers=SHANGHAI)
    assert r.status_code == status, r.text


def take(client, item_id, reminder, day, hhmm, **headers):
    """「吃了」 on a row that says which time it is about."""
    return client.post("/api/entries", headers={**SHANGHAI, **headers},
                       json={"date": day, "item_id": item_id, "time": hhmm, "reminder": reminder})


# ---------------------------------------------------------------- what the window shows

def test_today(client, clock):
    clock.now = at("2030-02-28 08:00")
    a, b = add_med(client, "药物A", "22:00", "13:00"), add_med(client, "药物B")
    set_times(client, b, "09:00", every=2)
    c, d = add_med(client, "药物C"), add_med(client, "药物D", "12:00")
    client.patch(f"/api/items/{d}", json={"hidden": True})
    record(client, b, "2030-02-28", "09:05")
    clock.now = at("2030-03-01 13:20")
    for hhmm in ("12:50", None, "08:10"):
        record(client, c, "2030-03-01", hhmm)
    for amount in (None, 250):
        record(client, "water", "2030-03-01", value=amount)

    r = client.get("/api/desk/today", headers=SHANGHAI)
    assert r.headers["content-type"] == "application/json" and r.headers["cache-control"] == "no-store"
    assert r.json() == {
        "date": "2030-03-01",
        "meds": [
            {"id": a, "name": "药物A", "count": 0, "last": None, "next": None, "pending": [
                {"id": "med.20300228.2200", "date": "2030-02-28", "time": "22:00"},
                {"id": "med.20300301.1300", "date": "2030-03-01", "time": "13:00"}]},
            {"id": b, "name": "药物B", "count": 0, "last": None, "next": "2030-03-02", "pending": []},
            {"id": c, "name": "药物C", "count": 3, "last": "12:50", "next": None, "pending": []},
        ],
        "water": {"id": "water", "count": 2, "total": 750, "goal": None},
    }
    client.put("/api/settings", json={"water_goal": 6})
    assert today(client)["water"]["goal"] == 6
    client.patch("/api/items/water", json={"hidden": True})
    client.patch("/api/categories/meds", json={"hidden": True})
    assert today(client) == {"date": "2030-03-01", "meds": [], "water": None}


def test_today_is_the_callers_day(client, clock):
    clock.now = datetime(2030, 3, 1, 20, 0, tzinfo=timezone.utc)  # already the 2nd in Shanghai
    record(client, "water", "2030-03-01")
    assert (today(client)["date"], today(client)["water"]["count"]) == ("2030-03-02", 0)
    assert (today(client, TORONTO)["date"], today(client, TORONTO)["water"]["count"]) == ("2030-03-01", 1)
    for headers in ({}, {"X-Tz": "Mars/Base"}):
        for method, path in (("GET", "/api/desk/today"), ("POST", "/api/desk/skip")):
            r = client.request(method, path, headers=headers, json={"item_id": "x", "reminder": "med.20300301.1300"})
            assert r.status_code == 400 and r.json() == {"detail": "tz"}


def test_what_is_asked_for_leaves_after_a_day(client, clock):
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A", "13:00")
    for now, there in (("2030-03-01 12:59", []), ("2030-03-01 13:00", ["med.20300301.1300"]),
                       ("2030-03-02 12:59", ["med.20300301.1300"]), ("2030-03-02 13:01", ["med.20300302.1300"])):
        clock.now = at(now)
        assert pending(client, a) == there
        assert (get_feed(client)["badge"] or {"count": 0})["count"] == len(there)  # the home page says the same


def test_the_window_changes_nothing_by_looking(client, clock, db):  # B6
    clock.now = at("2030-03-01 08:00")
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B")
    set_times(client, b, "13:00", every=3)
    clock.now = at("2030-03-01 13:20")
    before = dump(db)
    today(client)
    today(client, TORONTO)
    assert dump(db) == before


def test_the_desk_is_told_about_the_window(client, clock):
    window, = get_feed(client)["windows"]
    assert client.get(window["path"]).status_code == 200
    assert client.get("/desk/today.js").headers["cache-control"] == "no-cache"  # page and script stay together


# ---------------------------------------------------------------- 「吃了」 answers the time on its row

def test_last_nights_dose_ticked_in_the_morning(client, clock, db):
    """Like last night's popup pressed in the morning: tonight still rings."""
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A", "22:00")
    clock.now = at("2030-03-02 09:00")
    assert pending(client, a) == ["med.20300301.2200"]
    entry = take(client, a, "med.20300301.2200", "2030-03-02", "09:00")
    assert entry.status_code == 200 and written(db) == [(a, "2030-03-02", "09:00", 1.0)]
    assert med(client, a) == {"id": a, "name": "药物A", "count": 1, "last": "09:00", "next": None, "pending": []}
    assert list(bodies(client))[0] == "med.20300302.2200"
    # 撤销: it waits again
    client.delete(f"/api/entries/{entry.json()['id']}")
    assert pending(client, a) == ["med.20300301.2200"]
    # without a time on the row it is a dose of today, as on the record page
    record(client, a, "2030-03-02", "09:00")
    assert list(bodies(client))[0] == "med.20300303.2200"


def test_ticking_one_of_two_leaves_the_popup_alone(client, clock, db):
    """「挑着记」 answered the popup, and the rest is ticked one by one: it must not ring at every tick."""
    clock.now = at("2030-03-01 08:00")
    a, b, c = (add_med(client, name, "13:00") for name in ("药物A", "药物B", "药物C"))
    clock.now = at("2030-03-01 13:05")
    shown = popup(client, "med.20300301.1300")
    assert send(client, shown, "2030-03-01 13:04", action="pick") == "ok"
    take(client, a, "med.20300301.1300", "2030-03-01", "13:05")
    skip(client, b, "med.20300301.1300")
    # what is left comes as another popup, once, and not now: see test_ask_again.py
    left = popup(client, "med.20300301.1300.2")
    assert left["body"] == "药物C" and left["at"] == "2030-03-01T13:34:30+08:00"
    # and 「都吃了」 on the same popup on another computer: only what is left
    assert send(client, shown, "2030-03-01 13:06", key="k2") == "ok"
    assert [e[0] for e in written(db)] == [a, c]


def test_a_time_that_was_answered_meanwhile(client, clock, db):
    clock.now = at("2030-03-01 08:00")
    a, b = add_med(client, "药物A", "13:00"), add_med(client, "药物B")
    clock.now = at("2030-03-01 13:05")
    record(client, a, "2030-03-01", "13:02")  # on the phone; the window still says 待吃
    rid = {"X-Rid": "12345678"}
    r = take(client, a, "med.20300301.1300", "2030-03-01", "13:05", **rid)
    assert r.status_code == 409 and r.json()["detail"] == "这一次已经记过了"
    assert len(entries(db)) == 1 and rows(db, "SELECT * FROM desk_keys") == []
    # two clicks that were one: the same X-Rid gets the same record
    clock.now = at("2030-03-02 13:05")
    first, second = (take(client, a, "med.20300302.1300", "2030-03-02", "13:05", **rid) for _ in range(2))
    assert first.json() == second.json() and len(entries(db)) == 2
    # and things that make no sense
    before = dump(db)
    for item_id, reminder, status in ((a, "昨晚的", 422), (a, "med.20300302.1400", 404), (b, "med.20300302.1300", 404),
                                      ("water", "water.20300302.0500", 404), (a, "water.20300302.1300", 404)):
        assert take(client, item_id, reminder, "2030-03-02", "13:05").status_code == status, reminder
        r = client.post("/api/desk/skip", json={"item_id": item_id, "reminder": reminder}, headers=SHANGHAI)
        assert r.status_code == status, reminder
    assert dump(db) == before


def test_every_few_days_ticked_a_day_late(client, clock):
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A")
    set_times(client, a, "22:00", every=2)
    clock.now = at("2030-03-02 09:00")
    take(client, a, "med.20300301.2200", "2030-03-02", "09:00")
    assert med(client, a)["next"] == "2030-03-04"  # counted from the day it was really taken


# ---------------------------------------------------------------- 「不吃」

def test_skip_one_time(client, clock, db):  # B15
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A", "09:00", "22:00")
    clock.now = at("2030-03-01 10:00")
    skipped = skip(client, a, "med.20300301.0900")
    assert pending(client, a) == [] and list(bodies(client))[0] == "med.20300301.2200"
    assert entries(db) == [] and get_feed(client)["badge"] is None
    skip(client, a, "med.20300301.0900", status=409)  # twice is once
    assert len(rows(db, "SELECT * FROM reminder_done")) == 1
    for _ in range(2):  # the answer to the first can get lost
        take_back(client, skipped)
        assert pending(client, a) == ["med.20300301.0900"]
    # one that was taken is not turned into a 「不吃」, and taking a 「不吃」 back does not touch it
    take(client, a, "med.20300301.0900", "2030-03-01", "10:01")
    before = dump(db)
    skip(client, a, "med.20300301.0900", status=409)
    take_back(client, skipped, status=409)
    assert dump(db) == before


def test_only_the_own_skip_is_taken_back(client, clock):
    """Skipped here, taken back on the other computer and skipped there again: that one stays."""
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A", "09:00")
    clock.now = at("2030-03-01 10:00")
    here = skip(client, a, "med.20300301.0900")
    take_back(client, here)
    clock.now += timedelta(seconds=3)
    there = skip(client, a, "med.20300301.0900")
    take_back(client, here, status=409)
    assert pending(client, a) == []
    take_back(client, there)
    assert pending(client, a) == ["med.20300301.0900"]


def test_skip_does_not_move_a_record_to_another_time(client, clock, db):
    """The window was a minute old: the morning's dose had just been recorded on the phone."""
    clock.now = at("2030-03-01 07:00")
    a = add_med(client, "药物A", "08:00", "22:00")
    clock.now = at("2030-03-01 10:00")
    record(client, a, "2030-03-01", "08:05")
    skip(client, a, "med.20300301.0800", status=409)
    assert rows(db, "SELECT * FROM reminder_done") == [] and "med.20300301.2200" in bodies(client)


def test_skip_every_few_days(client, clock):  # B15
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A")
    set_times(client, a, "09:00", "22:00", every=2)
    clock.now = at("2030-03-01 10:00")
    skipped = skip(client, a, "med.20300301.0900")
    # counted like the day it was taken: what is left of that day still rings, then two days later
    assert med(client, a)["next"] == "2030-03-03"
    assert [i for i in bodies(client)][:3] == ["med.20300301.2200", "med.20300303.0900", "med.20300303.2200"]
    take_back(client, skipped)
    assert med(client, a)["next"] == "2030-03-01"
    # not taken yesterday, and today's 「不吃」 is about yesterday: not asked again tonight
    clock.now = at("2030-03-02 08:00")
    assert pending(client, a) == ["med.20300301.0900", "med.20300301.2200"]
    assert med(client, a)["next"] == "2030-03-02"  # asked every day until it is taken, so today
    skip(client, a, "med.20300301.0900")
    assert med(client, a)["next"] == "2030-03-03"
    # but the day that is set by hand is that day, whatever was skipped
    clock.now = at("2030-03-03 10:00")
    skip(client, a, "med.20300303.0900")
    assert med(client, a)["next"] == "2030-03-05"
    set_times(client, a, "09:00", "22:00", next="2030-03-03")
    assert med(client, a)["next"] == "2030-03-03" and pending(client, a) == ["med.20300303.0900"]
    skip(client, a, "med.20300303.0900")
    set_times(client, a, "09:00", "22:00", next="2030-03-04")  # later than the skipped one: that one stays skipped
    assert med(client, a)["next"] == "2030-03-04" and pending(client, a) == []
    set_times(client, a, "09:00", "22:00", every=1)  # and still is when it becomes a daily one
    assert "med.20300303.0900" not in pending(client, a)


def test_a_late_press_and_a_skip_of_another_day(client, clock, db):
    """Taken on the 1st, pressed offline. Then 「不吃」 on the 2nd in another window, for the 2nd."""
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A")
    set_times(client, a, "22:00", every=2)
    shown = popup(client, "med.20300301.2200")
    clock.now = at("2030-03-02 22:30")
    skip(client, a, "med.20300302.2200")
    assert send(client, shown, "2030-03-01 22:05") == "ok"
    assert written(db) == [(a, "2030-03-01", "22:05", 1.0)]


def test_a_late_press_and_a_skip_of_the_same_day(client, clock, db):
    """「不吃」 at 08:00, so the next dose is the one of 13:00, also for a popup that was synced before."""
    clock.now = at("2030-03-01 07:00")
    a = add_med(client, "药物A", "08:00", "13:00")
    clock.now = at("2030-03-01 09:00")
    shown = popup(client, "med.20300301.1300")
    skip(client, a, "med.20300301.0800")
    clock.now = at("2030-03-01 10:00")
    record(client, a, "2030-03-01", "10:00")
    assert "med.20300301.1300" not in bodies(client)
    assert send(client, shown, "2030-03-01 13:01") == "ok" and len(written(db)) == 1


def test_a_skip_survives_a_restore(client, clock, tmp_path):
    clock.now = at("2030-03-01 08:00")
    remind_water(client)
    daily, second = add_med(client, "药物A", "09:00"), add_med(client, "药物B")
    set_times(client, second, "09:00", "22:00", every=2)
    clock.now = at("2030-03-01 10:05")
    press(client, "skip", waters(client)[0]["id"], pressed="2030-03-01T10:05:00+08:00")
    skip(client, daily, "med.20300301.0900")
    skip(client, second, "med.20300301.0900")
    data = client.get("/api/export.json").json()
    assert {i["id"]: i["skipped"] for i in data["items"] if i["skipped"]} == {
        daily: ["med.20300301.0900"], second: ["med.20300301.0900"]}  # water starts its count again
    c = restored(tmp_path, data)
    assert med(c, second) == med(client, second) and med(c, second)["next"] == "2030-03-03"
    assert "med.20300301.2200" in bodies(c)
    bad = {**data, "items": [{**i, "skipped": ["昨晚的"]} if i["id"] == second else i for i in data["items"]]}
    assert c.post("/api/import", json=bad, params={"restore": "true"}).status_code == 422


# ---------------------------------------------------------------- the page itself (needs playwright and Chrome)

FAKE_DESK = """window.told = []; window.__xiuDesk = {
  spec: 1, role: 'mini', refresh() { told.push('refresh'); return Promise.reject(new Error('busy')); },
  close() { told.push('close'); }, full(path) { told.push(path); } };"""


@pytest.fixture
def now(clock):
    clock.now = datetime.now(timezone.utc)  # the browser has the real one
    return clock.now.astimezone(ZoneInfo("Asia/Shanghai"))


@pytest.fixture
def window(page, client, clock, now):
    """The small window as the desk opens it, with 药物A due an hour ago."""
    clock.now -= timedelta(days=2)
    hhmm = f"{now - timedelta(hours=1):%H:%M}"
    page.med = add_med(client, "药物A", hhmm)
    clock.now = now.astimezone(timezone.utc)
    page.due = ("" if (now - timedelta(hours=1)).date() == now.date() else "昨天 ") + hhmm
    page.problems = []
    page.on("pageerror", lambda e: page.problems.append(str(e)))
    page.set_viewport_size({"width": 320, "height": 440})
    page.add_init_script(FAKE_DESK)
    page.goto("/desk/today.html?desk_t=1")
    page.get_by_text(f"{page.due} 待吃").wait_for()
    yield page
    assert page.problems == []


def row(page, name="药物A"):
    return page.locator("#meds li", has_text=name)


def told(page):
    return page.evaluate("told.splice(0)")


def test_the_window_records_and_takes_back(window, client, db):  # B18
    row(window).get_by_role("button", name="药物A：吃了").click()
    row(window).get_by_text("今天 1 次").wait_for()
    window.get_by_text("已记 · 药物A").wait_for()
    assert [e[0] for e in entries(db)] == [window.med] and pending(client, window.med) == []
    assert rows(db, "SELECT time, status FROM reminder_done") == [(window.due[-5:], "taken")]  # it said which time
    assert window.locator("#more").is_hidden() and told(window) == ["refresh"]
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("撤销了").wait_for()
    row(window).get_by_text(f"{window.due} 待吃").wait_for()
    assert entries(db) == [] and window.locator("#undo").is_hidden() and told(window) == ["refresh"]

    row(window).get_by_role("button", name="药物A：吃了").click()  # after all: a new record
    row(window).get_by_text("今天 1 次").wait_for()
    assert [e[0] for e in entries(db)] == [window.med]
    client.request("DELETE", f"/api/items/{window.med}", params={"with_entries": "true"})

    for n in (1, 2):
        window.get_by_role("button", name="喝水 +1").click()
        window.get_by_text(f"今天 {n} 杯 · {n * 500} ml").wait_for()
        window.wait_for_function("() => !document.querySelector('#drink').disabled")
    assert [(e[0], e[2] is not None) for e in entries(db)] == [("water", True)] * 2
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("今天 1 杯 · 500 ml").wait_for()  # only the last one


def test_the_window_skips(window, client, db):
    row(window).get_by_role("button", name="药物A：不吃").click()
    window.get_by_text(f"{window.due} 这次不吃").wait_for()
    row(window).get_by_text("今天还没记").wait_for()
    assert entries(db) == [] and pending(client, window.med) == [] and told(window) == ["refresh"]
    window.get_by_role("button", name="撤销").click()
    row(window).get_by_text(f"{window.due} 待吃").wait_for()


def test_two_times_that_wait_go_one_by_one(window, client, clock, now, db):
    hhmm = [f"{now - timedelta(hours=h):%H:%M}" for h in (3, 2)]
    shown = [("" if (now - timedelta(hours=h)).date() == now.date() else "昨天 ") + t for h, t in zip((3, 2), hhmm)]
    clock.now -= timedelta(days=2)
    b = add_med(client, "药物B", *hhmm)
    clock.now += timedelta(days=2)
    window.evaluate("window.dispatchEvent(new Event('focus'))")
    row(window, "药物B").get_by_text(f"{shown[0]} 待吃 · 共 2 次").wait_for()
    row(window, "药物B").get_by_role("button", name="不吃").click()
    window.get_by_text(f"{shown[0]} 这次不吃").wait_for()
    row(window, "药物B").get_by_text(f"{shown[1]} 待吃").wait_for()
    row(window, "药物B").get_by_role("button", name="吃了").click()
    row(window, "药物B").get_by_text("今天 1 次").wait_for()
    assert rows(db, "SELECT time, status FROM reminder_done WHERE item_id = ? ORDER BY at, status", b) == [
        (hhmm[0], "skipped"), (hhmm[1], "taken")]


@pytest.mark.parametrize("reached", [True, False])
def test_an_answer_that_got_lost(window, db, reached):  # B18
    sent = []

    def lose(route):
        sent.append(route.request.headers["x-rid"])
        if reached:
            route.fetch()
        route.abort()

    window.route("**/api/entries", lose, times=1)
    window.on("request", lambda r: sent.append(r.headers["x-rid"]) if r.url.endswith("/api/entries") and len(sent) else None)
    drink = window.get_by_role("button", name="喝水 +1")
    drink.click()
    window.get_by_text("没连上，再点一次").wait_for()
    assert told(window) == [] and window.locator("#undo").is_hidden()
    drink.click()
    window.get_by_text("今天 1 杯").wait_for()
    assert len(entries(db)) == 1 and len(set(sent)) == 1 and len(sent) >= 2
    # the page shows it now, so one more click is one more cup
    window.wait_for_function("() => !document.querySelector('#drink').disabled")
    drink.click()
    window.get_by_text("今天 2 杯").wait_for()
    assert len(entries(db)) == 2 and len(set(sent)) == 2


def test_a_lost_answer_that_the_page_found_out_about(window, db):
    """It was recorded, and the page has shown it since: the next click is one more cup."""
    window.route("**/api/entries", lambda route: (route.fetch(), route.abort()), times=1)
    window.get_by_role("button", name="喝水 +1").click()
    window.get_by_text("没连上，再点一次").wait_for()
    window.evaluate("window.dispatchEvent(new Event('focus'))")
    window.get_by_text("今天 1 杯").wait_for()
    window.get_by_role("button", name="喝水 +1").click()
    window.get_by_text("今天 2 杯").wait_for()
    assert len(entries(db)) == 2


def lose_the_answer(window, button):
    """One click that reaches the server while its answer does not come back."""
    window.route("**/api/entries", lambda route: (route.fetch(), route.abort()), times=1)
    button.click()
    window.get_by_text("没连上，再点一次").wait_for()


def look_again(window):
    window.evaluate("window.dispatchEvent(new Event('focus'))")


def test_once_more_is_the_same_word_for_word(window, clock, db):
    sent = []
    window.on("request", lambda r: r.method == "POST" and sent.append((r.headers["x-rid"], r.post_data)))
    window.clock.install()
    drink = window.get_by_role("button", name="喝水 +1")
    lose_the_answer(window, drink)
    window.clock.fast_forward(90_000)  # by now the clock shows another minute
    drink.click()
    window.get_by_text("已记 · 喝水 +1").wait_for()
    assert len(sent) == 2 and sent[0] == sent[1] and len(entries(db)) == 1


@pytest.mark.parametrize("offline", [True, False])
def test_a_lost_answer_and_the_next_day(window, clock, now, db, offline):
    """Yesterday's click was recorded and its answer got lost. Today's click is a cup of today,
    whether or not the page was refreshed in between, and its undo leaves yesterday's alone."""
    window.clock.install()
    drink = window.get_by_role("button", name="喝水 +1")
    lose_the_answer(window, drink)
    yesterday = entries(db)
    assert len(yesterday) == 1
    clock.now += timedelta(days=1)
    if not offline:
        look_again(window)
        window.wait_for_function("() => document.querySelector('#say').textContent === ''")
        window.get_by_text("今天还没喝").wait_for()
    window.clock.set_system_time(clock.now)
    drink.click()
    window.get_by_text("今天 1 杯").wait_for()
    assert [e[1] for e in entries(db)] == [f"{now:%Y-%m-%d}", f"{now + timedelta(days=1):%Y-%m-%d}"]
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("今天还没喝").wait_for()
    assert entries(db) == yesterday


def test_a_click_that_may_still_arrive(window, db):
    """Looked again and nothing is there. The first one can still be on its way: the next click
    is that one again."""
    sent = []
    window.on("request", lambda r: r.method == "POST" and sent.append((r.headers["x-rid"], r.post_data)))
    window.route("**/api/entries", lambda route: route.abort(), times=1)
    drink = window.get_by_role("button", name="喝水 +1")
    drink.click()
    window.get_by_text("没连上，再点一次").wait_for()
    window.route("**/api/desk/today", lambda route: route.abort(), times=1)
    for event in ("requestfailed", "requestfinished"):  # whether or not looking again works
        with window.expect_event(event, lambda r: r.url.endswith("/api/desk/today")):
            look_again(window)
        window.wait_for_timeout(100)
        assert window.locator("#say").text_content() == "没连上，再点一次"
    drink.click()
    window.get_by_text("今天 1 杯").wait_for()
    assert len(sent) == 2 and sent[0] == sent[1] and len(entries(db)) == 1


def test_a_lost_answer_and_deleted_before_the_page_saw_it(window, client, db):
    drink = window.get_by_role("button", name="喝水 +1")
    lose_the_answer(window, drink)
    client.delete(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}")
    drink.click()  # the same click: that cup was deleted
    window.get_by_text("这一条已经撤销了").wait_for()
    window.wait_for_function("() => !document.querySelector('#drink').disabled")
    assert entries(db) == []
    drink.click()  # and this is a new one
    window.get_by_text("今天 1 杯").wait_for()
    assert len(entries(db)) == 1


def test_a_lost_answer_and_the_same_number_again(window, client, db):
    """Seen on the page and then deleted elsewhere: the row looks as it did, the click is a new one."""
    drink = window.get_by_role("button", name="喝水 +1")
    lose_the_answer(window, drink)
    look_again(window)
    window.get_by_text("今天 1 杯").wait_for()
    assert window.locator("#say").text_content() == ""  # 「再点一次」 would be one more now
    client.delete(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}")
    look_again(window)
    window.get_by_text("今天还没喝").wait_for()
    drink.click()
    window.get_by_text("今天 1 杯").wait_for()
    assert len(entries(db)) == 1


def test_a_lost_skip(window, client):
    window.route("**/api/desk/skip", lambda route: (route.fetch(), route.abort()), times=1)
    row(window).get_by_role("button", name="不吃").click()
    window.get_by_text("没连上，再点一次").wait_for()
    look_again(window)
    row(window).get_by_text("今天还没记").wait_for()
    assert window.locator("#say").text_content() == "" and pending(client, window.med) == []


def test_skipped_on_the_other_computer(window, client):
    """This window still shows it. Nothing is done here, so there is nothing to take back here."""
    slot, = pending(client, window.med)
    skip(client, window.med, slot)
    row(window).get_by_role("button", name="不吃").click()
    window.get_by_text("这一次已经处理过了").wait_for()
    row(window).get_by_text("今天还没记").wait_for()
    assert window.locator("#undo").is_hidden() and pending(client, window.med) == []


@pytest.mark.parametrize("undone", [False, True])
def test_done_but_the_page_does_not_refresh(window, client, db, undone):
    """The numbers are old then, and the page says so until they are not. It looks again by
    itself and never sends the click a second time."""
    posts = []
    window.on("request", lambda r: r.method != "GET" and posts.append(r.method))
    window.clock.install()
    said = "已记 · 喝水 +1"
    if undone:
        window.get_by_role("button", name="喝水 +1").click()
        window.get_by_text("今天 1 杯").wait_for()
        said = "撤销了"
    window.route("**/api/desk/today", lambda route: route.abort())
    window.get_by_role("button", name="撤销" if undone else "喝水 +1").click()
    window.get_by_text(f"{said}，数字还没刷新。没连上").wait_for()
    assert len(entries(db)) == (0 if undone else 1)
    assert window.locator("#undo").is_visible() == (not undone)
    if not undone:  # the undo is gone after 8 seconds, the old number is not
        with window.expect_event("requestfailed"):
            window.clock.fast_forward(5000)
        window.wait_for_timeout(100)
        window.clock.fast_forward(3500)
        window.locator("#undo").wait_for(state="hidden")
        assert window.locator("#say").text_content().startswith("数字还没刷新。没连上")
        window.unroute_all()
        look_again(window)
        window.get_by_text("今天 1 杯").wait_for()
        assert window.locator("#say").text_content() == ""
        window.route("**/api/desk/today", lambda route: route.abort())  # later on the number is right
        look_again(window)
        window.locator("#say", has_text="没连上").wait_for()
        assert window.locator("#say").text_content() == "没连上，过一分钟自己再试"
    else:
        window.unroute_all()
        window.clock.fast_forward(5000)
        window.get_by_text("今天还没喝").wait_for()
        assert window.locator("#say").text_content() == said
    assert posts == ["POST", "DELETE"][:2 if undone else 1]


@pytest.mark.parametrize("answer, text", [
    ({"status": 401}, "通行证过期了。关掉小窗再打开，会带你重新过门"),
    ({"status": 302, "headers": {"location": "/login"}}, "通行证过期了。关掉小窗再打开，会带你重新过门"),
    ({"status": 200, "content_type": "text/html", "body": "<p>login"}, "服务器没有好好回答（200），再点一次"),
    ({"status": 503}, "服务器没有好好回答（503），再点一次"), ({"status": 429}, "服务器没有好好回答（429），再点一次"),
    ({"status": 410, "json": {"detail": "x"}}, "这一条已经撤销了"), ({"status": 409, "json": {"detail": "这一次已经记过了"}}, "这一次已经记过了"),
    ({"status": 403, "body": "no"}, "没记上（403）")])
def test_what_the_window_says_when_it_did_not_work(window, db, answer, text):
    window.route("**/api/entries", lambda route: route.fulfill(**answer))
    row(window).get_by_role("button", name="药物A：吃了").click()
    window.locator("#say", has_text=text).wait_for()
    assert window.locator("#say").text_content() == text and entries(db) == [] and told(window) == []
    window.wait_for_function("() => !document.querySelector('#meds .do').disabled")  # and it can be tried again


def test_the_window_follows_what_happens_elsewhere(window, client, now):
    record(client, window.med, now.date().isoformat(), f"{now:%H:%M}")
    window.evaluate("window.dispatchEvent(new Event('focus'))")
    row(window).get_by_text(f"今天 1 次 · {now:%H:%M}").wait_for()
    # recorded twice from here on: 再记
    row(window).get_by_role("button", name="药物A：再记").click()
    row(window).get_by_text("今天 2 次").wait_for()
    # gone while it was on the screen: said so, and the page is right again
    client.delete(f"/api/items/{window.med}", params={"with_entries": "true"})
    row(window).get_by_role("button", name="药物A：再记").click()
    window.locator("#say", has_text="没有这个项目").wait_for()
    window.get_by_text("还没有药。在完整页面的设置里添加").wait_for()


def test_taking_back_what_is_already_gone(window, client, db):
    row(window).get_by_role("button", name="药物A：吃了").click()
    window.get_by_text("已记 · 药物A").wait_for()
    client.delete(f"/api/entries/{client.get('/api/days/' + entries(db)[0][1]).json()['entries'][0]['id']}")
    window.route("**/api/entries/*", lambda route: route.abort(), times=1)
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("没连上，再点一次").wait_for()  # and it is still there to be clicked
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("撤销了").wait_for()


def test_leaving_the_window(window):
    window.get_by_text("完整记录").click()
    window.keyboard.press("Escape")
    assert told(window) == ["/#/day", "close"]
    assert window.locator("[data-desk-drag]").evaluate_all("els => els.map((e) => e.tagName)") == ["HEADER"]
    assert window.locator("header [data-desk-close]").is_visible()
    assert not window.locator("[data-desk-pin]").is_visible()  # a desk from before 0.2.4
    window.evaluate("document.documentElement.dataset.deskPinned = 'true'")
    assert window.locator("header [data-desk-pin]").is_visible()
    assert window.evaluate("[localStorage.length, sessionStorage.length, document.cookie]") == [0, 0, ""]


def test_the_strength_only_fades_what_is_behind_the_words(window):
    seen = """() => { const of = (s) => getComputedStyle(document.querySelector(s));
      return [of('.card').backgroundColor, of('.name').color, of('body').backgroundColor, of('.name').opacity]; }"""
    window.evaluate("document.documentElement.style.setProperty('--desk-alpha', '0.1')")
    ground, words, body, opacity = window.evaluate(seen)
    assert ground == "rgba(12, 11, 16, 0.09)" and words == "rgb(232, 194, 203)" and opacity == "1"
    assert body == "rgba(0, 0, 0, 0)"  # nothing behind the card


def test_the_window_fits(page, client, clock, now):
    """In a plain browser: solid, 320 × 440, only the list scrolls, however much there is in it."""
    client.put("/api/settings", json={"water_goal": 12})
    for k in range(9):
        add_med(client, f"药物{k}" + "很长" * 12)
    due = f"{now + timedelta(minutes=1):%H:%M}"
    last = add_med(client, "药物Z", due)
    clock.now += timedelta(minutes=2)
    for _ in range(12):
        record(client, "water", now.date().isoformat(), value=1250)
    page.set_viewport_size({"width": 320, "height": 440})
    page.goto("/desk/today.html")
    page.get_by_text("今天 12 / 12 杯 · 15000 ml").wait_for()
    assert not page.locator("[data-desk-close]").is_visible() and page.locator("html.solid").count() == 1
    fits = """() => { const c = document.querySelector('.card'), r = c.getBoundingClientRect(), d = document.documentElement;
      const out = [...c.querySelectorAll('header *, .water *, footer *, .name, .when, .do, .not')].filter((e) => {
        const b = e.getBoundingClientRect(); return b.width && (b.left < 9 || b.right > 304.5
          || e.matches('.name') && b.right > e.closest('.text').getBoundingClientRect().right + .5); });
      return [d.scrollWidth, d.scrollHeight, r.width, r.height, c.scrollHeight, out.length]; }"""
    assert page.evaluate(fits) == [320, 440, 320, 440, 440, 0]
    if (now + timedelta(minutes=1)).date() == now.date():
        assert page.locator("#meds li", has_text="药物Z").evaluate(  # what waits is in view when it opens
            "e => e.getBoundingClientRect().bottom <= document.querySelector('#meds').getBoundingClientRect().bottom + 1")
    assert client.get("/api/health").json()["version"] and last
    page.set_viewport_size({"width": 1000, "height": 700})
    assert page.evaluate(fits)[2:4] == [320, 440]


def test_the_window_when_the_server_is_away(page, client, clock, now):
    page.set_viewport_size({"width": 320, "height": 440})
    page.route("**/api/desk/today", lambda route: route.abort())
    page.goto("/desk/today.html")
    page.locator("#say", has_text="没连上，过一分钟自己再试").wait_for()
    assert page.locator("#meds").inner_text() == "还没载入" and page.locator("#drink").is_disabled()
    page.unroute_all()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.get_by_text("今天还没喝").wait_for()
    assert page.locator("#say").text_content() == "" and page.locator("#drink").is_enabled()


def test_a_click_is_not_lost_when_nothing_changed(window):
    """Asked again in the background: the button under the mouse must stay the same one."""
    window.evaluate("window.before = document.querySelector('#meds .do')")
    with window.expect_response("**/api/desk/today"):
        window.evaluate("window.dispatchEvent(new Event('focus'))")
    window.wait_for_timeout(100)
    assert window.evaluate("document.querySelector('#meds .do') === window.before")
