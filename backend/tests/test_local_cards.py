import pytest
from fastapi.testclient import TestClient

from app import main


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
