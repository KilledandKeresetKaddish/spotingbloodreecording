"""Healthy #8 · 独立回归用例，针对 17cd1d0。

把本文件放在 tests/test_desk.py 旁边，在仓库根目录用原测试环境执行
python -m pytest -q tests/test_healthy_pr8_review.py
只用临时 SQLite 和模拟时钟。预期原版 1 通过、5 失败。
前四个场景允许旧操作被明确拒绝，也允许只按原内容记账。
最后两例检查 JSON 恢复后未来仍应出现的提醒，不要求导出内部状态表。
"""
import pytest
from fastapi.testclient import TestClient

from test_desk import (
    add_med, at, bodies, client, clock, create_app, db, entries,
    get_feed, press, record, set_times,
)


@pytest.mark.parametrize("change", ["none", "unhide", "correct", "amount"])
def test_delayed_press_stays_with_what_the_user_confirmed(client, clock, db, change):
    clock.now = at("2030-02-20 12:00")
    a = add_med(client, "A", "13:00", default_value=1)
    if change in ("unhide", "correct"):
        b = add_med(client, "B", "13:00")
        if change == "unhide":
            assert client.patch(f"/api/items/{b}", json={"hidden": True}).status_code == 200
        else:
            clock.now = at("2030-02-20 12:45")
            old = record(client, b, "2030-02-20", "12:45")

    clock.now = at("2030-02-20 13:00")
    popup = get_feed(client)["reminders"][0]
    assert popup["body"] == "A"
    # 桌面在 13:01 离线按下。另一端在服务器收到它之前做了修改。
    clock.now = at("2030-02-20 13:02")
    if change == "unhide":
        assert client.patch(f"/api/items/{b}", json={"hidden": False}).status_code == 200
    elif change == "correct":
        assert client.delete(f"/api/entries/{old['id']}").status_code == 200
    elif change == "amount":
        assert client.patch(f"/api/items/{a}", json={"default_value": 2}).status_code == 200

    clock.now = at("2030-02-20 13:03")
    result = press(client, "taken", popup["id"], pressed="2030-02-20T13:01:00+08:00",
                   due=popup["at"], rev=popup.get("rev")).json()["result"]
    written = [row[:4] for row in entries(db)]
    if change != "none" and result in ("stale", "refused"):
        assert written == []
    else:
        assert result == "ok"
        assert written == [(a, "2030-02-20", "13:01", 1.0)]


@pytest.mark.parametrize("scenario", ["interval", "next_morning"])
def test_json_restore_keeps_tonights_pending_reminder(client, clock, tmp_path, scenario):
    clock.now = at("2030-02-20 08:00")
    if scenario == "interval":
        a = add_med(client, "A")
        set_times(client, a, "09:00", "20:00", every=2)
        clock.now = at("2030-02-20 09:00")
        record(client, a, "2030-02-20", "09:00")
        clock.now = at("2030-02-20 10:00")
        expected = "med.20300220.2000"
    else:
        add_med(client, "A", "22:00")
        clock.now = at("2030-02-21 07:30")
        popup = get_feed(client)["reminders"][0]
        assert popup["id"] == "med.20300220.2200"
        response = press(client, "taken", popup["id"], pressed="2030-02-21T07:30:00+08:00",
                         due=popup["at"], rev=popup.get("rev"))
        assert response.json()["result"] == "ok"
        clock.now = at("2030-02-21 09:30")
        expected = "med.20300221.2200"

    assert expected in bodies(client)
    data = client.get("/api/export.json").json()
    with TestClient(create_app(str(tmp_path / "restored.db"))) as restored:
        r = restored.post("/api/import", json=data, params={"restore": "true"})
        assert r.status_code == 200 and r.json()["entries"] == 1
        assert expected in bodies(restored)
