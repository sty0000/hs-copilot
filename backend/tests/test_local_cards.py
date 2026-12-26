import pytest
from fastapi.testclient import TestClient

from app import main
from app.deck import DeckCodec


URL = "/api/knowledge/cards/import"
HEADERS = {"X-Card-Import": "local"}
CARD = {"id": "ABC", "name": "Amber", "dbfId": 31, "cost": 0}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path))
    with TestClient(main.app) as http:
        yield http


def test_local_cards_import_requires_deliberate_json(client):
    assert client.post(URL, json={"cards": [CARD]}).status_code == 403
    for origin in ("null", "https://example.org"):
        assert client.post(URL, headers={**HEADERS, "Origin": origin}, json={"cards": [CARD]}).status_code == 403
    assert client.post(URL, headers=HEADERS, content="{}").status_code == 415
    assert client.post(URL, headers=HEADERS, json={"path": "cards.json"}).status_code == 422
    assert main.store.resolve_deck_ids([31]) == []


def test_import_recovers_current_deck_without_waiting_for_new_logs(monkeypatch, tmp_path):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "data"))
    code = DeckCodec.encode(list(range(1, 31)), [42])
    (session / "Decks.log").write_text(f"Finding Game With Deck:\n### demo\n# Deck ID: 17\n{code}\n")
    (session / "Power.log").write_bytes(b"GAME_START match_id=deck\nDRAW entity_id=10 card_id=C1\n")
    cards = [{"id": f"C{i}", "name": f"Card {i}", "dbfId": i} for i in range(1, 31)]
    with TestClient(main.app) as http:
        before = http.post("/api/logs/poll").json()["state"]["live_tracker"]["remaining_deck"]
        assert not before["exact"]
        assert http.post(URL, headers=HEADERS, json={"cards": cards[:-1]}).status_code == 200
        assert not http.get("/api/state").json()["live_tracker"]["remaining_deck"]["exact"]
        assert http.post(URL, headers=HEADERS, json={"cards": cards[-1:]}).status_code == 200
        after = http.get("/api/state").json()["live_tracker"]["remaining_deck"]
        assert after["exact"] and after["deck_size"] == len(after["cards"]) == 29
        assert all(c["card_id"] != "C1" and c["next_draw"] == pytest.approx(1 / 29) for c in after["cards"])


def test_local_cards_merge_keeps_mapping_and_version(client):
    result = client.post(URL, headers=HEADERS, json={"cards": [CARD]})
    assert result.json() == {"imported": 1, "patch": "unknown"}
    result = client.post(URL, headers=HEADERS, json={
        "cards": [dict(CARD, name="Azure", patch="old")], "patch": "demo",
    })
    assert result.json() == {"imported": 1, "patch": "demo"}
    assert main.store.resolve_deck_ids([31, 31]) == ["ABC", "ABC"]
    assert main.store.search_cards("Amber") == []
    assert main.store.search_cards("Azure")[0]["patch"] == "demo"
    for conflict in (dict(CARD, id="DEF"), dict(CARD, dbfId=32)):
        assert client.post(URL, headers=HEADERS, json={"cards": [conflict]}).status_code == 422


@pytest.mark.parametrize("bad", [
    None, {}, dict(CARD, id="DEF"), dict(CARD, dbfId=32),
    dict(CARD, id="DEF", dbfId=False), dict(CARD, id="DEF", dbfId=32, attack="x"),
    dict(CARD, id="DEF", dbfId=32, health=2**70),
])
def test_local_cards_invalid_second_row_writes_nothing(client, bad):
    assert client.post(URL, headers=HEADERS, json={"cards": [CARD, bad]}).status_code == 422
    assert main.store.resolve_deck_ids([31]) == []
