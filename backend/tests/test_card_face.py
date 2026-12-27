"""Exact catalog lookup does not depend on any live game or model."""
import pytest
from fastapi.testclient import TestClient

from app import main


URL = "/api/knowledge/card-face"


@pytest.fixture
def client(tmp_path, monkeypatch):
    logs = tmp_path / "Logs"
    logs.mkdir()
    monkeypatch.setenv("HS_LOGS_DIR", str(logs))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "data"))
    with TestClient(main.app) as session:
        session.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        session.post("/api/knowledge/cards/import", headers={"X-Card-Import": "local"}, json={"cards": [
            {"id": "CARD_A", "dbfId": 1, "name": "同名", "text": "<b>战吼：</b>抽一张牌。",
             "type": "MINION", "cost": 0, "attack": 0, "health": 2, "notes": "PRIVATE_NOTE",
             "artist": "PRIVATE_ARTIST", "mechanics": ["PRIVATE_EXTRA"]},
            {"id": "CARD_B", "dbfId": 2, "name": "同名", "type": "SPELL"},
            {"id": "CARD_C", "dbfId": 3, "name": "武器", "type": "WEAPON",
             "cost": 1, "attack": 2, "durability": 3},
        ]}).raise_for_status()
        yield session


def test_exact_face_preserves_printed_zero_and_limits_response_fields(client):
    before = client.get("/api/state").json()
    writes = main.store.connection.total_changes
    response = client.post(URL, json={"card_id": "CARD_A"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "card_id": "CARD_A", "name": "同名", "text": "<b>战吼：</b>抽一张牌。", "card_type": "MINION",
        "cost": 0, "attack": 0, "health": 2, "durability": None,
    }
    assert client.post(URL, json={"card_id": "CARD_B"}).json() == {
        "card_id": "CARD_B", "name": "同名", "text": "", "card_type": "SPELL",
        "cost": None, "attack": None, "health": None, "durability": None,
    }
    weapon = client.post(URL, json={"card_id": "CARD_C"}).json()
    assert weapon["durability"] == 3 and weapon["health"] is None
    assert main.store.connection.total_changes == writes
    after = client.get("/api/state").json()
    assert after["state_revision"] == before["state_revision"]
    assert after["tracker_only"] and not main.router.inference_enabled
    assert after["analysis_request_id"] is None and not after["live_tracker"]["faces"]


def test_live_labels_and_inspection_agree_on_zero_and_unknown(client):
    ids = ["CARD_A", "CARD_B", "CARD_C"]
    main.mode_adapter.state.decks.card_ids = ids
    main.adapter.sync_deck_size(ids)
    labels = client.get("/api/state").json()["live_tracker"]["faces"]
    assert labels == {
        "CARD_A": {"name": "同名", "cost": 0, "card_type": "MINION"},
        "CARD_B": {"name": "同名", "cost": None, "card_type": "SPELL"},
        "CARD_C": {"name": "武器", "cost": 1, "card_type": "WEAPON"},
    }
    for key in ids:
        face = client.post(URL, json={"card_id": key}).json()
        assert labels[key] == {k: face[k] for k in ("name", "cost", "card_type")}


def test_tracker_labels_only_include_supported_public_types(client, monkeypatch):
    types = ["HERO", "LOCATION", "HERO_POWER", "PRIVATE_RAW", "ENCHANTMENT", ""]
    cards = [{"id": f"F{i}", "name": "示例", "type": kind, "cost": 0, "text": "PRIVATE"}
             for i, kind in enumerate(types)]
    main.store.import_cards(cards)
    ids = [card["id"] for card in cards]
    main.mode_adapter.state.decks.card_ids = ids
    main.adapter.sync_deck_size(ids)
    expected = {cid: {"name": "示例", "cost": 0} for cid in ids}
    for cid, kind in zip(ids, types[:3]):
        expected[cid]["card_type"] = kind
    assert main.store.get_card_labels(ids) == expected
    assert client.get("/api/state").json()["live_tracker"]["faces"] == expected
    # The snapshot must still project its own fields if a lookup returns extra data.
    monkeypatch.setattr(main.store, "get_card_labels", lambda _: {
        "F0": {"name": "示例", "cost": 0, "card_type": "PRIVATE", "notes": "PRIVATE"},
        "EXTRA": {"name": "PRIVATE", "cost": 0, "card_type": "SPELL"},
    })
    assert client.get("/api/state").json()["live_tracker"]["faces"] == {"F0": {"name": "示例", "cost": 0}}


def test_legacy_face_never_treats_placeholder_zero_as_verified(client):
    for raw in (None, "{", "[]", '{"id":"OTHER","attack":99,"durability":8}'):
        main.store.connection.execute("UPDATE cards SET source_data=? WHERE card_id='CARD_A'", (raw,))
        face = client.post(URL, json={"card_id": "CARD_A"}).json()
        assert face["health"] == 2
        assert face["cost"] is face["attack"] is face["durability"] is None
        assert main.store.get_card_labels(["CARD_A"])["CARD_A"]["cost"] is None


def test_lookup_is_exact_and_errors_do_not_echo_input(client):
    for key in ("CARD_", "card_a", "同名", "PRIVATE_%", "PRIVATE_' OR 1=1 --"):
        response = client.post(URL, json={"card_id": key})
        assert response.status_code == 404 and "PRIVATE" not in response.text
        assert response.headers["cache-control"] == "no-store"
    for payload in ({}, [], {"card_id": 1}, {"card_id": ["PRIVATE"]}, {"card_id": "CARD_A", "notes": "PRIVATE"},
                    {"card_id": ""}, {"card_id": " PRIVATE"}, {"card_id": "PRIVATE "},
                    {"card_id": "PRI\x00VATE"}, {"card_id": "PRI\nVATE"}, {"card_id": "A" * 129}):
        result = client.post(URL, json=payload)
        assert result.status_code == 422 and result.headers["cache-control"] == "no-store"
        assert set(result.json()) == {"detail"} and "PRIVATE" not in result.text
    for body in (b'{"card_id":"PRIVATE"', b'{"card_id":"PRIVATE","card_id":"CARD_A"}',
                 b'{"card_id":"PRIVATE\xff"}', b" " * 2049):
        result = client.post(URL, content=body, headers={"Content-Type": "application/json"})
        assert result.status_code == 422 and "PRIVATE" not in result.text
    assert client.post(URL, content='{"card_id":"CARD_A"}').status_code == 422
    assert client.post(URL + "?card_id=CARD_A", json={"card_id": "CARD_A"}).status_code == 422
