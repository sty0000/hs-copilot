"""A hand-picked reference belongs to one match and never certifies odds."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import main
from test_deck_preview import make_code
from test_live_logs import entity, local_action, power, record
from test_mulligan_tracking import offer, send
from test_tracker_roundtrip import draw


URL = "/api/tracker/reference"
LOCAL = {"X-Local-Reference": "local"}


def code(size=30):
    return make_code([(i, 1) for i in range(1, size + 1)], sideboard=[(41, 1, 1)])


def read(client):
    result = client.get(URL, headers=LOCAL)
    result.raise_for_status()
    assert result.headers["cache-control"] == "no-store"
    assert "PRIVATE" not in result.text
    return result.json()


def change(snapshot, deckstring):
    return {"service_id": snapshot["service_id"], "state_revision": snapshot["state_revision"],
            "deckstring": deckstring}


def select(client, deckstring):
    response = client.post(URL, headers=LOCAL, json=change(read(client), deckstring))
    response.raise_for_status()
    assert "PRIVATE" not in response.text and (not deckstring or deckstring not in response.text)
    return response.json()


def append(client, path, *lines):
    with path.open("ab") as stream:
        stream.write("".join(lines).encode())
    client.post("/api/logs/poll").raise_for_status()


@pytest.fixture
def match(power, tmp_path, monkeypatch, request):
    mode = getattr(request, "param", 30)
    size = mode if isinstance(mode, int) else 30
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "data"))
    opening = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=MULLIGAN_STATE value=INPUT"), record("    tag=CURRENT_PLAYER value=1"),
    ]
    for i in range(size):
        opening.extend(entity(6 + i, "", CONTROLLER=2, ZONE="DECK"))
        opening.extend(entity(60 + i, "PRIVATE", CONTROLLER=1, ZONE="DECK"))
    power.write_bytes("".join([
        *opening, *draw(6), *draw(7), *draw(8), *offer(5, 3, (6, 7, 8)), send(5),
        *([] if mode == "mulligan" else [
            record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"),
            record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"), *local_action(),
        ]),
    ]).encode())
    auto = ["C0", "C1", "C2", *(f"AUTO{i}" for i in range(3, size))]
    if mode != "no_list":
        power.with_name("Decks.log").write_text(
            f"selectedDeckId=demo DeckSize={size}\n" + "".join(f"CardID={cid}\n" for cid in auto),
            encoding="utf-8",
        )
    with TestClient(main.app) as client:
        client.post("/api/logs/poll").raise_for_status()
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        cards = [{"dbfId": i + 1, "id": f"C{i}", "name": f"Face{i}", "cost": i % 10} for i in range(41)]
        cards[10].update(type="LOCATION", text="PRIVATE")
        cards[11].update(type="PRIVATE_RAW")
        client.post("/api/knowledge/cards/import", headers={"X-Card-Import": "local"},
                    json={"cards": cards}).raise_for_status()
        yield client


@pytest.mark.parametrize("match", [30, 40], indirect=True)
def test_match_reference_counts_only_main_cards_and_restores_auto(match, power):
    auto = match.get("/api/deck/remaining").json()
    assert auto["exact"] and all(row["card_id"].startswith("AUTO") for row in auto["cards"])
    assert auto["depleted"] == ["C0", "C1", "C2"]
    assert match.get("/api/state").json()["live_tracker"]["faces"]["C0"] == {"name": "Face0", "cost": 0}
    size = auto["deck_size"] + 3
    before = read(match)
    assert before["eligible"] and not before["active"]
    selected = select(match, code(size))
    assert selected["active"] and selected["state_revision"] > before["state_revision"]
    assert {row["card_id"]: row["remaining"] for row in selected["cards"]} == {
        f"C{i}": 1 for i in range(3, size)
    }
    assert all("next_draw" not in row and "within_draws" not in row for row in selected["cards"])
    rows = {row["card_id"]: row for row in selected["cards"]}
    assert rows["C10"] == {"card_id": "C10", "name": "Face10", "cost": 0, "remaining": 1, "card_type": "LOCATION"}
    assert "card_type" not in rows["C11"] and "card_type" not in rows["C12"]
    assert read(match)["cards"] == selected["cards"]
    state = match.get("/api/state").json()
    assert state["live_tracker"]["manual_reference"] is True
    assert state["tracker_only"] and state["analysis_request_id"] is None
    assert not main.router.inference_enabled
    for public in (state["live_tracker"]["remaining_deck"], match.get("/api/deck/remaining").json()):
        assert not public["exact"] and public["cards"] == [] and public["deck_size"] == size - 3
        assert public["depleted"] == []
    assert all(token not in json.dumps(state) for token in ("PRIVATE", "Face10", '"C10"', code(size)))
    assert select(match, None)["active"] is False
    assert match.get("/api/deck/remaining").json() == auto
    previous = select(match, code(size))
    append(match, power, *draw(9))
    tracker = match.get("/api/state").json()["live_tracker"]
    assert tracker["recent_draws"] == [{"seq": 1, "card_id": "C3"}]
    assert tracker["faces"] == {"C3": {"name": "Face3", "cost": 3}}
    assert sum(row["remaining"] for row in read(match)["cards"]) == size - 4
    assert match.post(URL, headers=LOCAL, json=change(previous, None)).status_code == 409
    assert read(match)["active"]


@pytest.mark.parametrize("match", ["no_list"], indirect=True)
def test_missing_logged_list_and_late_mapping_conflict(match, monkeypatch):
    assert not match.get("/api/deck/remaining").json()["exact"]
    assert len(select(match, code())["cards"]) == 27
    assert match.get("/api/diagnostics").json()["deck"]["manual_reference"]
    # The interactive importer rejects duplicate DBFs. Simulate a legacy
    # catalog that can no longer resolve a unique card for the same number.
    monkeypatch.setattr(main.store, "resolve_deck_ids", lambda ids: [])
    paused = read(match)
    assert not paused["cards"] and not paused["eligible"] and "冲突" in paused["reason"]
    assert not select(match, None)["active"]
    assert not match.get("/api/deck/remaining").json()["cards"]


@pytest.mark.parametrize("match", ["mulligan"], indirect=True)
def test_mulligan_counts_alone_do_not_allow_a_reference(match):
    assert match.get("/api/state").json()["live_tracker"]["zone_counts"]["own_deck"] == 27
    before = read(match)
    assert not before["eligible"] and not before["cards"]
    assert match.post(URL, headers=LOCAL, json=change(before, code())).status_code == 409


def test_invalid_reference_never_replaces_the_current_one(match):
    current = select(match, code())
    valid = change(current, code())
    for headers in ({}, {**LOCAL, "Origin": "null"}, {**LOCAL, "Origin": "https://example.org"}):
        assert match.get(URL, headers=headers).status_code == 403
        assert match.post(URL, headers=headers, json=change(current, None)).status_code == 403
    for patch in ({"service_id": "0" * 32}, {"state_revision": True}, {"deckstring": "PRIVATE"},
                  {"extra": "PRIVATE"}, {"deckstring": code(40)},
                  {"deckstring": make_code([(i, 1) for i in range(2, 32)])},
                  {"deckstring": make_code([(i, 1) for i in range(1, 30)] + [(999, 1)])}):
        response = match.post(URL, headers=LOCAL, json={**valid, **patch})
        assert 400 <= response.status_code < 500
        assert "PRIVATE" not in response.text and code() not in response.text
    assert read(match) == current


def test_recheck_faces_and_withhold_a_reference_contradicted_by_the_next_draw(match, power):
    # C0-C2 fit the opening. This candidate has C30 instead of C3.
    previous = select(match, make_code([(i, 1) for i in range(1, 32) if i != 4]))
    match.post("/api/knowledge/cards/import", headers={"X-Card-Import": "local"},
               json={"cards": [{"dbfId": 11, "id": "C10", "name": "New face", "cost": 2}]}).raise_for_status()
    refreshed = read(match)
    assert refreshed["state_revision"] > previous["state_revision"]
    assert any(row["name"] == "New face" for row in refreshed["cards"])
    append(match, power, *draw(9))
    conflict = read(match)
    assert conflict["active"] and conflict["reason"] and not conflict["cards"]
    assert not match.get("/api/deck/remaining").json()["exact"]
    assert sum(row["remaining"] for row in select(match, code())["cards"]) == 26


@pytest.mark.parametrize("boundary", ["mode", "game", "end", "stale", "reset", "spectator"])
def test_reference_is_not_reused_outside_its_live_context(match, power, boundary):
    previous = select(match, code())
    if boundary == "mode":
        match.post("/api/tracker/mode", json={"enabled": False}).raise_for_status()
    elif boundary == "game":
        append(match, power, record("CREATE_GAME"))
    elif boundary == "reset":
        append(match, power, record("RESET_GAME"))
    elif boundary == "spectator":
        append(match, power, "D 01:02:03.0000000 ================== Start Spectator Game\n")
    elif boundary == "end":
        append(match, power, record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE"))
    else:
        main.app.state.logs.last_event_at = time.time() - 120
        main.adapter.log_valid_until = time.time() - 90
    current = read(match)
    assert not current["eligible"] and not current["cards"] and current["reason"]
    if boundary != "stale":
        assert not current["active"]
    for stamp in (previous, current):
        response = match.post(URL, headers=LOCAL, json=change(stamp, code()))
        assert 400 <= response.status_code < 500
