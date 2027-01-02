"""Undo and restore put back exactly what was there, and saves arrive in the order they were
made. From the review of 0.4.0 (its H7 to H15). All names and dates are made up."""

import re
import sqlite3
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db as store
from test_desk import (
    SHANGHAI, add_med, at, client, clock, create_app, db, dump, entries, get_feed, old_database, page, record,
    remind_water, rows, set_times, site,
)
from test_late_and_restored import popup, restored, send
from test_window import look_again, lose_the_answer, med, now, pending, row, skip, take, take_back, window


def exported(client):
    data = client.get("/api/export.json").json()
    return {k: v for k, v in data.items() if k != "exported_at"}


def everything(client, db, edits=True):
    """What is recorded and all that is worked out from it. edits=False: across a restore,
    which gives what it puts in a new count."""
    columns = "*" if edits else "id, date, item_id, value, choice, text, time, source, created_at"
    return (exported(client), get_feed(client)["reminders"], client.get("/api/desk/today", headers=SHANGHAI).json(),
            rows(db, f"SELECT {columns} FROM entries ORDER BY id"), rows(db, "SELECT * FROM reminder_done ORDER BY date, time"))


def delete(client, entry_id, status=200, **params):
    r = client.delete(f"/api/entries/{entry_id}", params=params)
    assert r.status_code == status, r.text
    return r.json()


def put_back(client, entry_id, status=200):
    r = client.post(f"/api/entries/{entry_id}/restore")
    assert r.status_code == status, r.text
    return r.json()


# ---------------------------------------------------------------- the undo of a delete

@pytest.fixture
def last_night(client, clock):
    """药物A at 22:00. Last night's is ticked this morning in the small window: tonight's still rings."""
    clock.now = at("2030-03-01 08:00")
    client.put("/api/settings", json={"onboarded": 1})
    a = add_med(client, "药物A", "22:00")
    clock.now = at("2030-03-02 09:00")
    dose = take(client, a, "med.20300301.2200", "2030-03-02", "09:00").json()
    assert pending(client, a) == [] and "med.20300302.2200" in [r["id"] for r in get_feed(client)["reminders"]]
    return a, dose


def test_a_deleted_dose_comes_back_as_it_was(client, clock, db, last_night):
    a, dose = last_night
    record(client, "water", "2030-03-02")  # something written after it
    before = everything(client, db)
    delete(client, dose["id"])
    assert pending(client, a) == ["med.20300301.2200"]
    assert put_back(client, dose["id"]) == dose
    assert everything(client, db) == before and rows(db, "SELECT COUNT(*) FROM deleted_entries") == [(0,)]
    assert put_back(client, dose["id"]) == dose  # the answer to the first one got lost
    assert everything(client, db) == before
    clock.now = at("2030-03-02 22:01")
    assert pending(client, a) == ["med.20300302.2200"]


def test_a_dose_that_comes_back_does_not_move_the_next_day(client, clock, db):
    clock.now = at("2030-03-01 12:00")
    a = add_med(client)
    dose = record(client, a, "2030-03-01", "11:00")
    set_times(client, a, "22:00", every=3, next="2030-03-02")  # said after that dose: it does not count on from it
    before = everything(client, db)
    delete(client, dose["id"])
    record(client, "water", "2030-03-01")
    put_back(client, dose["id"])
    assert med(client, a)["next"] == "2030-03-02"
    delete(client, rows(db, "SELECT MAX(id) FROM entries")[0][0])
    assert everything(client, db) == before


def weigh(client, kg):
    return record(client, "weight", "2030-03-02", value=kg)


CAME_BETWEEN = {
    "ticked again": (lambda c, a: take(c, a, "med.20300301.2200", "2030-03-02", "09:05"), 409, "这一次后来又处理过了，没有恢复"),
    "不吃": (lambda c, a: skip(c, a, "med.20300301.2200"), 409, "这一次后来又处理过了，没有恢复"),
    "a new next day": (lambda c, a: set_times(c, a, "22:00", every=2, next="2030-03-04"), 409, "提醒的设置后来改过，没有恢复，请重新记"),
    "the medication deleted": (lambda c, a: c.delete(f"/api/items/{a}", params={"with_entries": "true"}), 410, "这一条撤销不了了，请重新记"),
}


@pytest.mark.parametrize("what", CAME_BETWEEN)
def test_what_came_between_stays(client, clock, db, last_night, what):
    a, dose = last_night
    change, status, words = CAME_BETWEEN[what]
    delete(client, dose["id"])
    change(client, a)
    before = dump(db)
    assert put_back(client, dose["id"], status) == {"detail": words}
    assert dump(db) == before


def test_one_weight_a_day(client, clock, db):
    clock.now = at("2030-03-02 09:00")
    first = weigh(client, 51)
    delete(client, first["id"])
    weigh(client, 53)
    assert put_back(client, first["id"], 409) == {"detail": "这一天后来又记了新的，没有恢复"}
    assert [e[3] for e in entries(db)] == [53.0]


def test_a_deleted_entry_is_kept_for_ten_minutes(client, clock, db, last_night):
    a, dose = last_night
    delete(client, dose["id"])
    assert "deleted" not in str(exported(client)) and exported(client)["entries"] == []
    clock.now += timedelta(minutes=9)
    put_back(client, dose["id"])
    delete(client, dose["id"])
    clock.now += timedelta(minutes=11)
    assert put_back(client, dose["id"], 410) == {"detail": "这一条撤销不了了，请重新记"}
    assert rows(db, "SELECT COUNT(*) FROM deleted_entries") == [(1,)]
    record(client, "water", "2030-03-02")  # gone with the next thing that is written
    assert rows(db, "SELECT COUNT(*) FROM deleted_entries") == [(0,)]


def toast_undo(page):
    page.locator("#toast button").click()
    page.locator("#toast").wait_for(state="hidden")


def test_the_full_page_takes_a_dose_off_and_puts_it_back(page, client, clock, db, last_night):
    a, dose = last_night
    before = everything(client, db)
    page.goto("/#/day/2030-03-02")
    chip = page.locator("button.chip", has_text="药物A")
    chip.click()
    page.get_by_text("已取消 · 药物A").wait_for()
    assert entries(db) == []
    toast_undo(page)
    page.locator("button.chip[aria-pressed=true]", has_text="药物A").wait_for()
    assert everything(client, db) == before


def test_the_full_page_clears_a_number_and_puts_it_back(page, client, clock, db):
    clock.now = at("2030-03-02 09:00")
    client.put("/api/settings", json={"onboarded": 1})
    weigh(client, 51)
    before = everything(client, db)
    page.goto("/#/day/2030-03-02")
    field = page.locator("#n-weight")
    field.fill("")
    field.blur()
    page.get_by_text("已清除 · 体重").wait_for()
    assert entries(db) == []
    toast_undo(page)
    page.wait_for_function("() => document.querySelector('#n-weight').value === '51'")
    assert everything(client, db) == before


# ---------------------------------------------------------------- an undo and a change made elsewhere

def test_an_undo_leaves_what_was_changed_since(client, clock, db):
    clock.now = at("2030-03-02 09:00")
    cup = record(client, "water", "2030-03-02")
    assert cup["edits"] == 0
    changed = client.patch(f"/api/entries/{cup['id']}", json={"value": 330}).json()
    assert changed["edits"] == 1
    assert delete(client, cup["id"], 409, seen=0) == {"detail": "这一条后来改过了，没有动它"}
    r = client.patch(f"/api/entries/{cup['id']}", json={"value": 500}, params={"seen": 0})
    assert (r.status_code, r.json()) == (409, {"detail": "这一条后来改过了，没有动它"})
    assert [e[3] for e in entries(db)] == [330.0]
    assert client.patch(f"/api/entries/{cup['id']}", json={"value": 500}, params={"seen": 1}).json()["edits"] == 2
    assert delete(client, cup["id"], seen=2)["value"] == 500 and entries(db) == []
    # one a day: written over counts as a change
    assert (weigh(client, 51)["edits"], weigh(client, 53)["edits"]) == (0, 1)
    assert "edits" not in str(exported(client))


def test_the_windows_undo_leaves_a_dose_that_was_changed(window, client, db):
    row(window).get_by_role("button", name="吃了").click()
    window.get_by_role("button", name="撤销").wait_for()
    dose_id = rows(db, "SELECT id FROM entries")[0][0]
    client.patch(f"/api/entries/{dose_id}", json={"value": 2.5, "text": "半片不够"})
    window.get_by_role("button", name="撤销").click()
    window.get_by_text("这一条后来改过了，没有动它").wait_for()
    window.locator("#undo").wait_for(state="hidden")
    assert [(e[3], e[5]) for e in entries(db)] == [(2.5, "半片不够")] and pending(client, window.med) == []


def test_the_window_offers_no_undo_for_a_dose_that_was_changed_meanwhile(window, client, db):
    """Recorded, the answer lost, changed on the phone, clicked again: it is that record."""
    button = row(window).get_by_role("button", name="吃了")
    lose_the_answer(window, button)
    client.patch(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}", json={"value": 2.5})
    button.click()
    window.get_by_text("已记 · 药物A").wait_for()
    row(window).get_by_text("今天 1 次").wait_for()
    assert window.locator("#undo").is_hidden() and [e[3] for e in entries(db)] == [2.5]


def test_the_full_pages_undo_leaves_a_cup_that_was_changed(page, client, clock, db):
    clock.now = at("2030-03-02 09:00")
    client.put("/api/settings", json={"onboarded": 1})
    page.goto("/#/day/2030-03-02")
    page.get_by_role("button", name="+1 杯").click()
    page.locator("#toast button").wait_for()
    client.patch(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}", json={"value": 330})
    page.locator("#toast button").click()
    page.get_by_text("这一条后来改过了，没有动它").wait_for()
    assert [e[3] for e in entries(db)] == [330.0]


def test_the_full_pages_undo_leaves_a_weight_that_was_changed_again(page, client, clock, db):
    clock.now = at("2030-03-02 09:00")
    client.put("/api/settings", json={"onboarded": 1})
    first = weigh(client, 51)
    page.goto("/#/day/2030-03-02")
    page.locator("#n-weight").fill("53")
    page.locator("#n-weight").blur()
    page.locator("#toast button").wait_for()
    client.patch(f"/api/entries/{first['id']}", json={"value": 60})
    page.locator("#toast button").click()
    page.get_by_text("这一条后来改过了，没有动它").wait_for()
    assert [e[3] for e in entries(db)] == [60.0]


# ---------------------------------------------------------------- 「不吃」

@pytest.mark.parametrize("apart", [timedelta(0), timedelta(milliseconds=250), timedelta(seconds=3)])
def test_two_skips_at_the_same_moment_are_two(client, clock, apart):
    """Taken back here, the answer lost; skipped again on the other computer; taken back once more here."""
    clock.now = at("2030-03-01 08:00")
    a = add_med(client, "药物A", "09:00")
    clock.now = at("2030-03-01 10:00")
    here = skip(client, a, "med.20300301.0900")
    take_back(client, here)
    clock.now += apart
    there = skip(client, a, "med.20300301.0900")
    assert here != there
    take_back(client, here, status=409)
    assert pending(client, a) == []
    take_back(client, there)
    assert pending(client, a) == ["med.20300301.0900"]


# ---------------------------------------------------------------- putting an export back

def one_to_one(db):
    """No entry answers two reminders."""
    return rows(db, "SELECT entry_id FROM reminder_done WHERE entry_id IS NOT NULL GROUP BY entry_id HAVING COUNT(*) > 1") == []


@pytest.fixture
def twice_at_once(client, clock):
    """The morning and the noon dose, both ticked at 13:05 and looking the same. Tonight's waits."""
    clock.now = at("2030-03-01 07:00")
    a = add_med(client, "药物A", "08:00", "13:00", "22:00")
    clock.now = at("2030-03-01 13:05")
    for slot in ("med.20300301.0800", "med.20300301.1300"):
        take(client, a, slot, "2030-03-01", "13:05")
        clock.now += timedelta(seconds=10)
    return a, exported(client)


@pytest.mark.parametrize("gone", [(), (0,), (1,), (0, 1)])
def test_two_doses_that_look_the_same_go_back_to_their_own_reminders(client, clock, db, twice_at_once, gone):
    a, backup = twice_at_once
    before = everything(client, db, edits=False)
    for n in gone:
        delete(client, backup["entries"][n]["id"])
    for _ in range(2):  # and putting it back twice is putting it back once
        r = client.post("/api/import", params={"restore": "true"}, json=backup)
        assert r.status_code == 200 and r.json()["unlinked"] == 0, r.text
        assert one_to_one(db) and everything(client, db, edits=False) == before


def test_two_doses_that_look_the_same_in_another_database(client, clock, db, twice_at_once, tmp_path):
    a, backup = twice_at_once
    other = restored(tmp_path, backup)
    path = str(tmp_path / "restored.db")
    theirs = exported(other)
    assert len(theirs["database"]) == 16 and theirs["database"] != backup["database"]
    assert theirs == {**backup, "database": theirs["database"]} and one_to_one(path)
    other.post("/api/entries", json={"date": "2030-03-01", "item_id": a, "time": "13:05"})  # a third, of its own
    other.delete(f"/api/entries/{backup['entries'][0]['id']}")
    assert other.post("/api/import", params={"restore": "true"}, json=backup).json()["entries"] == 0
    links = rows(path, "SELECT time, entry_id FROM reminder_done ORDER BY time")
    assert [t for t, _ in links] == ["08:00", "13:00"] and one_to_one(path)
    assert len(rows(path, "SELECT id FROM entries")) == 2  # the third stands for the one that was deleted


@pytest.mark.parametrize("gone", [0, 1])
@pytest.mark.parametrize("hours", [(10, 11), (10, 10)])
def test_cups_keep_the_moment_they_were_written(client, clock, db, gone, hours):
    clock.now = at("2030-03-01 08:00")
    remind_water(client)
    for hour in hours:
        clock.now = at(f"2030-03-01 {hour}:00")
        record(client, "water", "2030-03-01")
    before, backup = everything(client, db, edits=False), exported(client)
    delete(client, backup["entries"][gone]["id"])
    assert client.post("/api/import", params={"restore": "true"}, json=backup).status_code == 200
    assert everything(client, db, edits=False) == before


def test_a_file_whose_ids_run_the_other_way(client, clock, db, twice_at_once):
    """As another database can number them. The moment they were written says which is which."""
    a, backup = twice_at_once
    for table in ("reminder_done", "deleted_entries"):  # here they are two plain doses
        sqlite3.connect(db).execute(f"DELETE FROM {table}").connection.commit()
    first, second = backup["entries"]
    first["id"], second["id"] = 12, 11
    r = client.post("/api/import", params={"restore": "true"}, json=backup)
    assert (r.json()["entries"], r.json()["unlinked"]) == (0, 0)
    assert rows(db, "SELECT time, entry_id FROM reminder_done ORDER BY time") == [("08:00", 1), ("13:00", 2)]


def test_two_written_in_the_same_second_in_a_file_with_other_ids(client, clock, db):
    clock.now = at("2030-03-01 07:00")
    a = add_med(client, "药物A", "08:00", "13:00")
    clock.now = at("2030-03-01 13:05")
    for slot in ("med.20300301.0800", "med.20300301.1300"):
        take(client, a, slot, "2030-03-01", "13:05")
    backup, before = exported(client), everything(client, db)
    first, second = backup["entries"]
    first["id"], second["id"] = 12, 11
    r = client.post("/api/import", params={"restore": "true"}, json=backup)
    assert (r.json()["entries"], r.json()["unlinked"]) == (0, 0) and everything(client, db)[1:] == before[1:]


def test_a_file_that_only_knows_which_reminder_each_one_answered(client, clock, db, twice_at_once):
    """Written at other moments as far as the file knows, and in the other order."""
    a, backup = twice_at_once
    first, second = backup["entries"]
    first["id"], second["id"] = 12, 11
    first["created_at"], second["created_at"] = "2030-02-01T00:00:00Z", "2030-02-02T00:00:00Z"
    before = everything(client, db)
    r = client.post("/api/import", params={"restore": "true"}, json=backup)
    assert (r.json()["entries"], r.json()["unlinked"]) == (0, 0) and everything(client, db) == before


def test_an_entry_answers_one_reminder(client, clock, db, twice_at_once):
    """The file has the morning dose answering 22:00. Here it answers 08:00, and goes on doing so."""
    a, backup = twice_at_once
    backup["entries"][0]["reminder"] = "med.20300301.2200"
    before = everything(client, db)
    r = client.post("/api/import", params={"restore": "true"}, json=backup)
    assert (r.json()["entries"], r.json()["unlinked"]) == (0, 1) and everything(client, db) == before


@pytest.mark.parametrize("says, own_id", [("this database", True), ("another database", False), ("nothing, like 0.4.0", True)])
def test_an_id_means_an_entry_only_where_it_was_given_out(client, clock, db, says, own_id):
    """A cup recorded with an X-Rid and deleted; then a file with another entry under its id."""
    clock.now = at("2030-03-02 09:00")
    rid = {"X-Rid": "a-click-0001"}
    cup = client.post("/api/entries", json={"date": "2030-03-02", "item_id": "water"}, headers=rid).json()
    backup = exported(client)
    delete(client, cup["id"])
    weight = {**backup["entries"][0], "item_id": "weight", "value": 51, "created_at": "2030-02-01T00:00:00Z"}
    file = {**backup, "entries": [weight], "database": {"this database": backup["database"], "another database": "0123456789abcdef"}.get(says)}
    if file["database"] is None:
        del file["database"]
    assert client.post("/api/import", json=file).json()["entries"] == 1
    assert (rows(db, "SELECT id FROM entries") == [(cup["id"],)]) == own_id
    again = client.post("/api/entries", json={"date": "2030-03-02", "item_id": "water"}, headers=rid)
    if not own_id:  # the cup is still the cup: gone for its click, and its undo brings it back
        assert again.status_code == 410 and put_back(client, cup["id"])["item_id"] == "water"
        assert [e[0] for e in entries(db)] == ["water", "weight"]


def test_a_reminder_that_has_another_answer_here_keeps_it(client, clock, db, twice_at_once):
    a, backup = twice_at_once
    delete(client, backup["entries"][0]["id"])
    skip(client, a, "med.20300301.0800")
    r = client.post("/api/import", params={"restore": "true"}, json=backup)
    assert r.json()["entries"] == 1 and r.json()["unlinked"] == 1
    assert rows(db, "SELECT time, status FROM reminder_done ORDER BY time") == [("08:00", "skipped"), ("13:00", "taken")]
    assert one_to_one(db) and len(entries(db)) == 2


# ---------------------------------------------------------------- the window: a click and what the row shows

@pytest.mark.parametrize("which", ["water", "med"])
def test_a_click_is_a_new_one_once_the_row_has_changed(window, client, db, which):
    """Recorded, and the page shows it before the click hears that its answer is lost."""
    button = window.locator("#drink" if which == "water" else "#meds .do")
    shows = "今天 1 杯" if which == "water" else "今天 1 次"
    sent = []
    window.on("request", lambda r: r.method == "POST" and sent.append(r.headers.get("x-rid")))

    def lost(route):
        route.fetch()
        look_again(window)
        window.get_by_text(shows).wait_for()
        route.abort()
    window.route("**/api/entries", lost, times=1)
    button.click()
    window.get_by_text("没连上。上面的数字是新的，没记上再点").wait_for()
    window.wait_for_function("b => !b.disabled", arg=button.element_handle())
    assert button.inner_text() == ("喝水 +1" if which == "water" else "再记")
    look_again(window)  # these words are about the look of a moment ago: they go with the next one
    window.wait_for_function("() => document.querySelector('#say').textContent === ''")
    button.click()
    window.get_by_text("今天 2 ").wait_for()
    assert sent[0] != sent[1] and len(entries(db)) == 2
    window.get_by_role("button", name="撤销").click()
    window.get_by_text(shows).wait_for()
    assert len(entries(db)) == 1


def test_a_row_that_shows_the_old_number_again_has_still_changed(window, client, db):
    """One cup, then none again, all before the click hears that its answer is lost: the next
    click is a cup of its own and not the deleted one once more."""
    sent = []
    window.on("request", lambda r: r.method == "POST" and sent.append(r.headers.get("x-rid")))

    def lost(route):
        route.fetch()
        look_again(window)
        window.get_by_text("今天 1 杯").wait_for()
        client.delete(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}")
        look_again(window)
        window.get_by_text("今天还没喝").wait_for()
        route.abort()
    window.route("**/api/entries", lost, times=1)
    drink = window.get_by_role("button", name="喝水 +1")
    drink.click()
    window.get_by_text("没连上。上面的数字是新的，没记上再点").wait_for()
    window.wait_for_function("() => !document.querySelector('#drink').disabled")
    drink.click()
    window.get_by_text("今天 1 杯").wait_for()
    assert sent[0] != sent[1] and len(entries(db)) == 1


# ---------------------------------------------------------------- the full page: saves in the order they were typed

def wait_for(page, check):
    """Like until, while the browser's requests go on being handled here."""
    for _ in range(200):
        if check():
            return
        page.wait_for_timeout(25)
    raise AssertionError("it did not happen")


@pytest.mark.parametrize("field, first, second", [
    ("#t-note", "草稿", "定稿"), ("#n-weight", "51", "53"), ("#t-note", "草稿", ""), ("#n-weight", "51", "")])
@pytest.mark.parametrize("held", ["on its way there", "on its way back"])
def test_what_was_typed_last_is_what_stays(page, client, db, field, first, second, held):
    client.put("/api/settings", json={"onboarded": 1})
    page.goto("/#/day/2030-03-01")
    box = page.locator(field)
    box.wait_for()
    waiting, sent = [], []
    page.on("request", lambda r: r.method != "GET" and sent.append(r.method))
    page.route("**/api/entries", lambda route: waiting.append((route, held == "on its way back" and route.fetch())), times=1)
    item = "note" if field == "#t-note" else "weight"
    saved = lambda: [str(v) for v, in rows(db, "SELECT COALESCE(text, CAST(value AS INTEGER)) FROM entries"
                                               " WHERE item_id = ?", item)]
    box.fill(first)
    box.blur()
    wait_for(page, lambda: waiting)
    box.fill(second)
    box.blur()
    page.wait_for_timeout(300)
    assert sent == ["POST"]  # the second one waits for the first
    route, answer = waiting[0]
    route.fulfill(response=answer) if answer else route.continue_()
    wait_for(page, lambda: len(sent) == 2 and saved() == ([second] if second else []))
    assert sent == ["POST", "PATCH" if second else "DELETE"]
    if field == "#t-note":
        page.get_by_text("已保存").wait_for()
    page.reload()
    page.locator(field).wait_for()
    assert page.locator(field).input_value() == second


def test_three_numbers_in_a_row_are_three_saves_and_the_undo_is_of_the_last(page, client, clock, db):
    clock.now = at("2030-03-02 09:00")
    client.put("/api/settings", json={"onboarded": 1})
    weigh(client, 50)
    page.goto("/#/day/2030-03-02")
    box = page.locator("#n-weight")
    box.wait_for()
    waiting, sent = [], []
    page.on("request", lambda r: r.method == "PATCH" and sent.append(r.post_data_json["value"]))
    page.route("**/api/entries/*", lambda route: waiting.append(route), times=1)
    for kg in ("51", "52", "53"):
        box.fill(kg)
        box.blur()
        wait_for(page, lambda: waiting)
    waiting[0].continue_()
    wait_for(page, lambda: sent == [51, 52, 53] and [e[3] for e in entries(db)] == [53.0])
    page.get_by_text("已记录 · 体重 53kg").wait_for()
    page.locator("#toast button").click()
    wait_for(page, lambda: [e[3] for e in entries(db)] == [52.0])


def test_the_page_waits_for_a_note_before_it_is_drawn_again(page, client, db):
    """Typed and not saved yet, then a tap elsewhere that draws the day anew: the note is in it."""
    client.put("/api/settings", json={"onboarded": 1})
    page.goto("/#/day/2030-03-01")
    page.locator("#t-note").wait_for()
    slow = lambda route: (page.wait_for_timeout(400), route.continue_())
    page.route("**/api/entries", lambda route: slow(route) if "note" in route.request.post_data else route.continue_())
    page.locator("#t-note").fill("先写一句")
    page.get_by_role("button", name="+1 杯").click()
    page.get_by_text("1 杯 · ").wait_for()
    assert page.locator("#t-note").input_value() == "先写一句"
    assert rows(db, "SELECT text FROM entries WHERE item_id = 'note'") == [("先写一句",)]


def test_only_the_newest_save_says_saved(page, client, db):
    client.put("/api/settings", json={"onboarded": 1})
    page.goto("/#/day/2030-03-01")
    note, status = page.locator("#t-note"), page.locator(".block-head .hint[aria-live]")
    note.wait_for()
    waiting = []
    page.route(re.compile("/api/entries"), lambda route: waiting.append(route))
    for n, text in enumerate(("草稿", "定稿"), 1):
        note.fill(text)
        note.blur()
    wait_for(page, lambda: waiting)
    waiting.pop().continue_()
    wait_for(page, lambda: waiting)  # the first is saved, the second on its way
    page.wait_for_timeout(100)
    assert status.inner_text() == "" and rows(db, "SELECT text FROM entries") == [("草稿",)]
    waiting.pop().continue_()
    page.get_by_text("已保存").wait_for()
    assert rows(db, "SELECT text FROM entries") == [("定稿",)]


# ---------------------------------------------------------------- popups with names that do not fit

@pytest.mark.parametrize("many, fits", [(5, True), (6, False)])
def test_no_one_click_for_names_that_the_popup_does_not_show(client, clock, db, many, fits):
    """22 characters a name: five fit into the 120 of the text, six do not. Their amounts fit either way."""
    clock.now = at("2030-03-01 08:00")
    on_it = [add_med(client, f"药物{k}" + "长" * 19, "13:00") for k in range(many)]
    shown = popup(client, "med.20300301.1300")
    assert (" 等 6 样" in shown["body"]) != fits and len(shown["body"]) <= 120
    assert [a["id"] for a in shown["actions"]] == (["taken", "pick"] if fits else ["pick"])
    assert send(client, shown, "2030-03-01 13:01") == ("ok" if fits else "stale")  # pressed all the same
    assert [e[0] for e in entries(db)] == (on_it if fits else [])
    assert send(client, shown, "2030-03-01 13:02", "pick", key="k2") == "ok"


# ---------------------------------------------------------------- upgrades that stop halfway

def structure(path):
    conn = sqlite3.connect(path)
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        made = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE name IN"
                                              " ('replaced_reminders', 'idx_reminder_done_skipped', 'deleted_entries')")}
        columns = {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in ("entries", "reminder_done", "replaced_reminders")}
        return version, made, "edits" in columns["entries"], "op" in columns["reminder_done"], columns["replaced_reminders"]
    finally:
        conn.close()


WHOLE = (6, {"replaced_reminders", "idx_reminder_done_skipped", "deleted_entries"}, True, True)
A_CUP = "INSERT INTO entries (date, item_id, value) VALUES ('2030-03-01', 'water', 500)"


def works(path):
    """Starts, twice, and everything that the newest version writes can be written."""
    for _ in range(2):
        with TestClient(create_app(path)) as c:
            assert c.get("/api/health").json() == {"ok": True, "schema": 6, "version": "0.4.3"}
            a = add_med(c, "药物A")
            set_times(c, a, "13:00")
            set_times(c, a, "13:00", "22:00")
            cup = record(c, "water", "2030-03-01")
            delete(c, cup["id"])
            put_back(c, cup["id"])
            c.delete(f"/api/items/{a}")
    assert structure(path)[:4] == WHOLE and (500.0,) in rows(path, "SELECT value FROM entries")


@pytest.mark.parametrize("version, stop_at", [
    (4, (sqlite3.SQLITE_CREATE_INDEX, "idx_reminder_done_skipped")),  # the second step of 005
    (5, (sqlite3.SQLITE_ALTER_TABLE, "main")),                        # the second step of 006
])
def test_an_upgrade_that_stops_halfway_leaves_nothing(clock, tmp_path, monkeypatch, version, stop_at):
    path = str(tmp_path / "old.db")
    old_database(path, version, monkeypatch, tmp_path, A_CUP)
    before = structure(path)
    conn = store.connect(path)
    conn.set_authorizer(lambda op, name, *_: sqlite3.SQLITE_DENY if (op, name) == stop_at else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        store.migrate(conn)
    conn.close()
    assert structure(path) == before
    works(path)


def test_an_upgrade_that_0_4_0_left_halfway(clock, tmp_path, monkeypatch):
    """0.4.0 wrote a migration's number after its last step: stopped in between, the table of
    005 is there and the database still says 4."""
    path = str(tmp_path / "old.db")
    old_database(path, 4, monkeypatch, tmp_path, A_CUP,
                 "CREATE TABLE replaced_reminders (item_id TEXT NOT NULL, times TEXT NOT NULL, remind_every INTEGER NOT NULL,"
                 " remind_from TEXT, remind_after INTEGER NOT NULL, until TEXT NOT NULL)")
    works(path)


@pytest.mark.parametrize("branch", ["c2b9058", "d420995"])
def test_a_database_that_ran_a_branch_before_its_release(clock, tmp_path, monkeypatch, branch):
    """Both said 5. One only had the index; the other a table without remind_from."""
    path = str(tmp_path / "old.db")
    old_database(
        path, 4, monkeypatch, tmp_path, A_CUP,
        *(["CREATE TABLE replaced_reminders (item_id TEXT NOT NULL, times TEXT NOT NULL, remind_every INTEGER NOT NULL,"
           " remind_after INTEGER NOT NULL, until TEXT NOT NULL)",
           "INSERT INTO replaced_reminders VALUES ('i_a', '{}', 2, 0, '2030-03-01T00:00:00Z')"] if branch == "d420995" else []),
        "CREATE INDEX idx_reminder_done_skipped ON reminder_done(item_id, at) WHERE status = 'skipped'",
        "INSERT INTO schema_version VALUES (5)")
    works(path)
    assert set(structure(path)[4]) == {"item_id", "times", "remind_every", "remind_from", "remind_after", "until"}
    assert rows(path, "SELECT * FROM replaced_reminders WHERE item_id = 'i_a'") == []  # it does not say from when


@pytest.mark.parametrize("table", ["deleted_entries", "origin"])
def test_health_says_when_something_is_missing(client, db, table):
    conn = sqlite3.connect(db)
    conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    said = client.get("/api/health").json()
    assert (said["ok"], said["schema"]) == (False, 6) and table in said["detail"]
