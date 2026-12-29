"""Two pages open on the same day. What the other one wrote stays, and what was typed here is
not lost. From the review of 0.4.1 (its H16 and H17). All names and dates are made up."""

import re
import sqlite3

import pytest

from app import db as store
from test_desk import add_med, at, client, clock, db, dump, entries, page, record, rows, site
from test_exact_undo import exported, put_back, wait_for

DAY = "2030-03-02"


@pytest.fixture
def day(page, client, clock):
    """Opens that day's page. The other page is the client."""
    clock.now = at(f"{DAY} 09:00")
    client.put("/api/settings", json={"onboarded": 1})

    def show():
        page.goto(f"/#/day/{DAY}")
        page.locator("#n-weight").wait_for()
        return page
    return show


def there(client, item_id, **what):
    """The other page writes, over whatever is there."""
    return record(client, item_id, DAY, **what)


def stored(db, item_id="weight", column="value"):
    return [v for v, in rows(db, f"SELECT {column} FROM entries WHERE item_id = ?", item_id)]


def type_in(page, field, text):
    page.locator(field).fill(text)
    page.locator(field).blur()


def undo(page):
    page.locator("#toast button").click()
    page.locator("#toast").wait_for(state="hidden")


def item(client, kind):
    """The id and the name of an item of that kind."""
    if kind == "medication":
        return add_med(client, "药物A"), "药物A"
    return next((i["id"], i["name"]) for c in client.get("/api/config").json()["categories"] for i in c["items"]
                if i["kind"] == kind)


# ---------------------------------------------------------------- the server

SINGLE = {"toggle": ({}, {"text": "别处"}), "level": ({"value": 1}, {"value": 3}), "number": ({"value": 53}, {"value": 58}),
          "text": ({"text": "这里"}, {"text": "别处"})}


@pytest.mark.parametrize("kind", SINGLE)
def test_a_day_that_was_empty_must_still_be(client, db, kind):
    here, elsewhere = SINGLE[kind]
    item_id, _ = item(client, kind)
    body = {"date": DAY, "item_id": item_id, **here}
    there(client, item_id, **elsewhere)
    before = dump(db)
    r = client.post("/api/entries", json={**body, "empty": True})
    assert (r.status_code, r.json()) == (409, {"detail": "这一天已经在别处记过了，没有动它"}) and dump(db) == before
    assert client.post("/api/entries", json=body).status_code == 200  # who does not ask writes over it, as ever
    client.delete(f"/api/entries/{rows(db, 'SELECT id FROM entries')[0][0]}")
    assert client.post("/api/entries", json={**body, "empty": True}).json()["edits"] == 0


def test_empty_is_about_items_with_one_entry_a_day(client, db):
    for _ in range(2):
        assert client.post("/api/entries", json={"date": DAY, "item_id": "water", "empty": True}).status_code == 200
    assert len(entries(db)) == 2


def test_the_day_says_how_often_each_was_changed(client):
    there(client, "weight", value=51)
    there(client, "weight", value=52)
    there(client, "water")
    said = client.get(f"/api/days/{DAY}").json()["entries"]
    assert {e["item_id"]: e["edits"] for e in said} == {"weight": 1, "water": 0}


@pytest.mark.parametrize("what", ["new", "over", "change", "put back", "same click"])
def test_the_answer_is_of_this_write_and_not_of_the_next_one(client, db, monkeypatch, what):
    """Another page writes right after the commit. Its count in this answer would let this page's
    undo take that away."""
    rid = {"X-Rid": "a-click-0001"}
    first = None if what == "new" else client.post(
        "/api/entries", json={"date": DAY, "item_id": "weight", "value": 51}, headers=rid).json()
    if what == "put back":
        client.delete(f"/api/entries/{first['id']}")

    class Racing(sqlite3.Connection):
        def commit(self):
            wrote = self.in_transaction
            super().commit()
            if wrote:
                other = sqlite3.connect(db)
                other.execute("UPDATE entries SET value = 99, edits = edits + 1")
                other.commit()
                other.close()

    real = sqlite3.connect
    monkeypatch.setattr(store.sqlite3, "connect", lambda *a, **k: real(*a, **{"factory": Racing, **k}) if a[0] == db and "factory" not in k and k else real(*a, **k))
    calls = {
        "new": lambda: client.post("/api/entries", json={"date": DAY, "item_id": "weight", "value": 53, "empty": True}),
        "over": lambda: client.post("/api/entries", json={"date": DAY, "item_id": "weight", "value": 53}),
        "change": lambda: client.patch(f"/api/entries/{first['id']}", json={"value": 53}),
        "put back": lambda: client.post(f"/api/entries/{first['id']}/restore"),
        "same click": lambda: client.post("/api/entries", json={"date": DAY, "item_id": "weight"}, headers=rid),
    }
    answer = calls[what]().json()
    assert stored(db) == [99.0]  # the other page did write
    assert (answer["value"], answer["edits"]) == {"new": (53, 0), "over": (53, 1), "change": (53, 1),
                                                  "put back": (51, 0), "same click": (51, 0)}[what]


# ---------------------------------------------------------------- a restore and what is left from before it

@pytest.mark.parametrize("item_id", ["water", "weight"])
def test_a_restore_ends_every_undo_from_before_it(client, db, item_id):
    made = there(client, item_id, value=250)
    path = f"/api/entries/{made['id']}"
    changed = client.patch(path, json={"value": 330}).json()
    backup, seen = exported(client), {made["edits"], changed["edits"]}
    before = rows(db, "SELECT id, date, item_id, value, choice, text, time, source, created_at FROM entries")
    for _ in range(3):
        assert client.delete(path).status_code == 200
        assert client.post("/api/import", params={"restore": "true"}, json=backup).status_code == 200
        assert rows(db, "SELECT id, date, item_id, value, choice, text, time, source, created_at FROM entries") == before
        for old in seen:
            assert client.delete(path, params={"seen": old}).status_code == 409
            assert client.patch(path, json={"value": 1}, params={"seen": old}).status_code == 409
        now, = [e["edits"] for e in client.get(f"/api/days/{DAY}").json()["entries"]]
        assert now not in seen and 2 ** 40 <= now < 2 ** 53 - 2 ** 40  # exact in the page, with room to count on
        seen.add(now)
        assert "edits" not in str(exported(client))
    after = client.patch(path, json={"value": 400}, params={"seen": now}).json()  # who sees it as it is can go on
    assert after["edits"] == now + 1 and client.delete(path, params={"seen": now + 1}).status_code == 200
    assert put_back(client, made["id"]) == after


def test_what_an_import_leaves_alone_keeps_its_count(client, db):
    there(client, "weight", value=51)
    cup = there(client, "water")
    client.post("/api/import", params={"restore": "true"}, json=exported(client))
    assert rows(db, "SELECT edits FROM entries") == [(0,), (0,)]
    assert client.delete(f"/api/entries/{cup['id']}", params={"seen": 0}).status_code == 200


# ---------------------------------------------------------------- a number

@pytest.mark.parametrize("first", [None, 51])
@pytest.mark.parametrize("typed", ["53", ""])
def test_a_number_from_the_other_page_stays(day, client, db, first, typed):
    if first:
        there(client, "weight", value=first)
    page = day()
    there(client, "weight", value=58)
    if not first and not typed:
        type_in(page, "#n-weight", "5")
        page.locator(".clash", has_text="58").wait_for()
        page.get_by_role("button", name="用别处的").click()
        page.wait_for_function("() => document.querySelector('#n-weight').value === '58'")
        assert stored(db) == [58.0]
        return
    type_in(page, "#n-weight", typed)
    page.get_by_text("体重没有存：别处已经记成 58kg").wait_for()
    page.locator(".clash", has_text="别处已经记成 58kg，这里的还没存").wait_for()
    assert page.locator("#toast button").is_hidden()
    assert stored(db) == [58.0] and page.locator("#n-weight").input_value() == typed
    # it stays in the field when the day is drawn anew, and typing on does not send it
    page.get_by_role("button", name="+1 杯").click()
    page.get_by_text("1 杯 · ").wait_for()
    assert page.locator("#n-weight").input_value() == typed
    type_in(page, "#n-weight", "54")
    page.wait_for_timeout(200)
    assert stored(db) == [58.0]
    type_in(page, "#n-weight", typed)
    # she says so: now it is written, and the undo goes back to what the other page had
    page.get_by_role("button", name="用这里的").click()
    wait_for(page, lambda: stored(db) == ([float(typed)] if typed else []))
    page.locator(".clash").first.wait_for(state="hidden")
    page.locator("#toast button").wait_for()
    undo(page)
    wait_for(page, lambda: stored(db) == [58.0])


def test_the_number_of_the_other_page_is_taken(day, client, db):
    page = day()
    there(client, "weight", value=58)
    type_in(page, "#n-weight", "53")
    page.get_by_role("button", name="用别处的").click()
    page.wait_for_function("() => document.querySelector('#n-weight').value === '58'")
    assert page.locator(".clash:visible").count() == 0 and stored(db) == [58.0]
    type_in(page, "#n-weight", "59")  # and the page goes on from there
    page.get_by_text("已记录 · 体重 59kg").wait_for()
    assert stored(db) == [59.0]


def test_both_pages_wrote_the_same_number(day, client, db):
    page = day()
    there(client, "weight", value=53)
    with page.expect_response(re.compile("/api/days/")):
        type_in(page, "#n-weight", "53.0")
    page.wait_for_timeout(100)
    assert page.locator(".clash:visible").count() == 0 and stored(db) == [53.0]


@pytest.mark.parametrize("again", [False, True])
def test_a_number_deleted_on_the_other_page(day, client, db, again):
    first = there(client, "weight", value=51)
    page = day()
    client.delete(f"/api/entries/{first['id']}")
    if again:
        there(client, "weight", value=58)
    type_in(page, "#n-weight", "53")
    page.locator(".clash", has_text="别处已经记成 58kg" if again else "别处已经删掉了").wait_for()
    assert stored(db) == ([58.0] if again else [])
    page.get_by_role("button", name="用这里的").click()
    wait_for(page, lambda: stored(db) == [53.0])
    undo(page)
    wait_for(page, lambda: stored(db) == ([58.0] if again else []))


def test_a_third_write_after_she_has_chosen(day, client, db):
    page = day()
    there(client, "weight", value=58)
    type_in(page, "#n-weight", "53")
    page.locator(".clash", has_text="58kg").wait_for()
    there(client, "weight", value=60)
    page.get_by_role("button", name="用这里的").click()
    page.locator(".clash", has_text="60kg").wait_for()
    assert stored(db) == [60.0]


def test_what_is_there_cannot_be_asked_for(day, client, db):
    """Refused, and then the line is down: nothing is lost and nothing is claimed."""
    page = day()
    there(client, "weight", value=58)
    page.route("**/api/days/**", lambda route: route.abort())
    type_in(page, "#n-weight", "53")
    page.locator(".clash", has_text="别处已经改过了，这里的还没存").wait_for()
    page.unroute_all()
    page.get_by_role("button", name="用这里的").click()
    page.locator(".clash", has_text="别处已经记成 58kg").wait_for()
    assert stored(db) == [58.0] and page.locator("#n-weight").input_value() == "53"


def test_saves_that_waited_do_not_go_over_it(day, client, db):
    """52 and 53 were typed before she could see that 51 was refused."""
    page = day()
    held = []
    page.route("**/api/entries", lambda route: held.append(route), times=1)
    type_in(page, "#n-weight", "51")
    wait_for(page, lambda: held)
    there(client, "weight", value=58)
    for kg in ("52", "53"):
        type_in(page, "#n-weight", kg)
    held[0].continue_()
    page.locator(".clash", has_text="58kg").wait_for()
    page.wait_for_timeout(300)
    assert stored(db) == [58.0] and page.locator("#n-weight").input_value() == "53"


# ---------------------------------------------------------------- the note

@pytest.mark.parametrize("redrawn", [True, False])
@pytest.mark.parametrize("first", [None, "早上写的"])
def test_a_note_from_the_other_page_stays(day, client, db, first, redrawn):
    if first:
        there(client, "note", text=first)
    page = day()
    there(client, "note", text="手机上写的")
    note = page.locator("#t-note")
    type_in(page, "#t-note", "电脑上写的")
    page.locator(".clash", has_text="别处已经记成 「手机上写的」，这里的还没存").wait_for()
    note.press_sequentially("，还有")  # it saves by itself while she types: not now
    page.wait_for_timeout(1200)
    assert stored(db, "note", "text") == ["手机上写的"]
    if redrawn:
        page.get_by_role("button", name="+1 杯").click()
        page.get_by_text("1 杯 · ").wait_for()
    assert "电脑上写的" in note.input_value() and "，还有" in note.input_value()
    mine = note.input_value()
    page.get_by_role("button", name="用这里的").click()
    page.get_by_text("已保存").wait_for()
    assert stored(db, "note", "text") == [mine]
    type_in(page, "#t-note", "再改")
    wait_for(page, lambda: stored(db, "note", "text") == ["再改"])


@pytest.mark.parametrize("typed", ["", "电脑上写的"])
def test_the_note_of_the_other_page_is_taken(day, client, db, typed):
    there(client, "note", text="早上写的")
    page = day()
    there(client, "note", text="手机上写的")
    type_in(page, "#t-note", typed)
    page.locator(".clash", has_text="手机上写的").wait_for()
    page.get_by_role("button", name="用别处的").click()
    page.wait_for_function("() => document.querySelector('#t-note').value === '手机上写的'")
    assert stored(db, "note", "text") == ["手机上写的"]


def test_the_same_note_twice(day, client, db):
    page = day()
    there(client, "note", text="一样的")
    type_in(page, "#t-note", "一样的")
    page.get_by_text("已保存").wait_for()
    assert page.locator(".clash:visible").count() == 0 and stored(db, "note", "text") == ["一样的"]


# ---------------------------------------------------------------- chips

def test_a_chip_that_the_other_page_turned_on(day, client, db):
    item_id, name = item(client, "toggle")
    page = day()
    there(client, item_id, text="别处写的备注")
    page.locator("button.chip", has_text=name).first.click()
    page.get_by_text("这一天已经在别处记过了，没有动它").wait_for()
    page.locator("button.chip[aria-pressed=true]", has_text="别处写的备注").wait_for()  # and shows it now
    assert stored(db, item_id, "text") == ["别处写的备注"]


def test_a_chip_that_the_other_page_wrote_on(day, client, db):
    item_id, name = item(client, "toggle")
    there(client, item_id)
    page = day()
    there(client, item_id, text="别处写的备注")
    page.locator("button.chip", has_text=name).first.click()  # off
    page.get_by_text("这一条后来改过了，没有动它").wait_for()
    assert stored(db, item_id, "text") == ["别处写的备注"]


@pytest.mark.parametrize("first", [None, 1])
def test_a_level_from_the_other_page_stays(day, client, db, first):
    item_id, name = item(client, "level")
    if first:
        there(client, item_id, value=first)
    page = day()
    there(client, item_id, value=3)
    block = page.locator(".block", has=page.locator(".name", has_text=name)).first
    block.locator("button.chip").nth(1).click()
    page.get_by_text("没有动它").wait_for()
    block.locator("button.chip[aria-pressed=true]").nth(0).wait_for()
    page.wait_for_function("() => [...document.querySelectorAll('.chip[aria-pressed=true]')].some((c) => c.textContent.endsWith(' 3'))")
    assert stored(db, item_id) == [3.0]


def test_two_quick_taps_are_not_two_pages(day, client, db):
    """The second is tapped before the first has answered. It is the one that counts, and its undo
    goes back to the first."""
    item_id, name = item(client, "level")
    page = day()
    held = []
    page.route("**/api/entries", lambda route: held.append(route), times=1)
    chips = page.locator(".block", has=page.locator(".name", has_text=name)).first.locator("button.chip")
    chips.nth(0).click()
    wait_for(page, lambda: held)
    chips.nth(1).click()
    page.wait_for_timeout(200)
    held[0].continue_()
    wait_for(page, lambda: stored(db, item_id) == [2.0])
    page.locator("#toast", has_text="中 2").wait_for()
    undo(page)
    wait_for(page, lambda: stored(db, item_id) == [1.0])


def test_what_this_page_wrote_is_forgotten_when_the_day_is_drawn_anew(day, client, db):
    """Written here, changed there, seen here: the next tap is for what is seen."""
    page = day()
    type_in(page, "#n-weight", "51")
    page.get_by_text("已记录 · 体重 51kg").wait_for()
    there(client, "weight", value=58)
    page.get_by_role("button", name="+1 杯").click()
    page.wait_for_function("() => document.querySelector('#n-weight').value === '58'")
    type_in(page, "#n-weight", "59")
    page.get_by_text("已记录 · 体重 59kg").wait_for()
    assert stored(db) == [59.0]


def test_a_tap_right_after_an_undo(day, client, db):
    """The day has not been drawn anew yet and still shows what was just taken back."""
    item_id, name = item(client, "level")
    page = day()
    chips = page.locator(".block", has=page.locator(".name", has_text=name)).first.locator("button.chip")
    chips.nth(0).click()
    page.locator(".chip[aria-pressed=true]").first.wait_for()
    held = []
    page.route("**/api/days/**", lambda route: held.append(route), times=1)
    page.locator("#toast button").click()
    wait_for(page, lambda: held and stored(db, item_id) == [])
    chips.nth(1).click()
    wait_for(page, lambda: stored(db, item_id) == [2.0])
    held[0].continue_()
    page.locator("#toast", has_text="中 2").wait_for()


@pytest.mark.parametrize("kind", ["medication", "count"])
def test_a_dose_or_a_cup_that_the_other_page_changed(day, client, db, kind):
    item_id, name = item(client, kind)
    mine = there(client, item_id, value=1, time="08:00")
    page = day()
    client.patch(f"/api/entries/{mine['id']}", json={"value": 2.5})
    if kind == "medication":
        page.locator("button.chip", has_text=name).first.click()  # off
        page.get_by_text("这一条后来改过了，没有动它").wait_for()
    else:
        page.locator(".measure", has_text=name).locator(".link-btn").first.click()
        page.get_by_role("button", name="删除这条").click()
        page.locator("dialog .error", has_text="别处已经记成 08:00 · 2.5").wait_for()
    assert stored(db, item_id) == [2.5]


# ---------------------------------------------------------------- the sheets

def open_level(page, name):
    chip = page.locator(".block", has=page.locator(".name", has_text=name)).first.locator("button.chip").first
    chip.click(button="right")
    page.locator("#sheet-level").wait_for()


@pytest.mark.parametrize("first", [None, 1])
def test_a_sheet_keeps_what_is_filled_in(day, client, db, first):
    item_id, name = item(client, "level")
    if first:
        there(client, item_id, value=first)
    page = day()
    open_level(page, name)
    there(client, item_id, value=3, text="别处")
    page.locator("#sheet-level").fill("2.5")
    page.locator("#sheet-note").fill("这里的备注")
    page.get_by_role("button", name="完成").click()
    page.locator("dialog .error", has_text="别处已经记成 3 · 「别处」，这里的还没存。再按一次就按这里的来").wait_for()
    assert stored(db, item_id) == [3.0]
    assert (page.locator("#sheet-level").input_value(), page.locator("#sheet-note").input_value()) == ("2.5", "这里的备注")
    page.get_by_role("button", name="完成").click()  # she has read it
    wait_for(page, lambda: stored(db, item_id) == [2.5])
    page.locator("#toast button").wait_for()
    undo(page)
    wait_for(page, lambda: rows(db, "SELECT value, text FROM entries") == [(3.0, "别处")])


def test_a_sheet_that_is_closed_after_a_clash_shows_the_day_as_it_is(day, client, db):
    item_id, name = item(client, "toggle")
    page = day()
    page.locator("button.chip", has_text=name).first.click(button="right")
    page.locator("#sheet-note").fill("这里的")
    there(client, item_id, text="别处的")
    page.get_by_role("button", name="完成").click()
    page.locator("dialog .error", has_text="别处的").wait_for()
    page.keyboard.press("Escape")
    page.locator("button.chip[aria-pressed=true]", has_text="别处的").wait_for()
    assert stored(db, item_id, "text") == ["别处的"]


def test_a_dose_that_the_other_page_deleted(day, client, db):
    med, name = item(client, "medication")
    mine = there(client, med, value=1, time="08:00")
    page = day()
    page.locator(".entry-line", has_text=name).click()
    client.delete(f"/api/entries/{mine['id']}")
    page.locator("#sheet-amount").fill("2")
    page.get_by_role("button", name="完成").click()
    page.locator("dialog .error", has_text="别处已经删掉了，这里的还没存").wait_for()
    assert entries(db) == []
    page.get_by_role("button", name="完成").click()
    wait_for(page, lambda: stored(db, med) == [2.0])


def test_a_result_that_the_other_page_changed(day, client, db):
    item_id, name = item(client, "result")
    options = next(i["options"] for c in client.get("/api/config").json()["categories"] for i in c["items"] if i["id"] == item_id)
    mine = there(client, item_id, choice=options[0], time="08:00", text="备注")
    page = day()
    page.locator(".entry-line", has_text="备注").click()
    client.patch(f"/api/entries/{mine['id']}", json={"text": "改过的"})
    page.locator("#sheet-note").fill("我的")
    page.get_by_role("button", name="完成").click()
    page.locator("dialog .error", has_text="「改过的」").wait_for()
    assert stored(db, item_id, "text") == ["改过的"]
    page.get_by_role("button", name="完成").click()
    wait_for(page, lambda: stored(db, item_id, "text") == ["我的"])


# ---------------------------------------------------------------- the switch

def test_the_switch_that_the_other_page_turned_on(day, client, db):
    """Nothing is done here then, so there is no undo that would turn it off."""
    page = day()
    client.put(f"/api/days/{DAY}/period", json={"on": True})
    before = entries(db)
    page.get_by_role("switch").click()
    page.locator(".switch[aria-checked=true]").wait_for()
    assert page.locator("#toast button").is_hidden() and entries(db) == before != []
    page.get_by_role("switch").click()  # turned off here: that can be taken back
    page.locator(".switch[aria-checked=false]").wait_for()
    assert page.locator("#toast button").is_visible() and entries(db) == []
