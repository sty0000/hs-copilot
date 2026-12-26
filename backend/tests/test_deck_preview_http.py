"""Preview never chooses a live deck or feeds the model."""
from fastapi.testclient import TestClient

from app import main
from app.deck import DeckCodec


def test_preview_stays_separate_from_the_active_deck(tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    (session / "Power.log").write_bytes(b"GAME_START match_id=live\n")
    (session / "Decks.log").write_bytes(b"selectedDeckId=5 DeckSize=30\n" + b"CardID=ACTIVE\n" * 30)
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    code = DeckCodec.encode(list(range(1, 41)), [42], "wild")
    with TestClient(main.app) as client:
        client.post("/api/logs/poll").raise_for_status()
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        before = client.get("/api/deck/remaining").json()
        assert before["exact"] and before["deck_size"] == 30
        version = client.get("/api/state").json()["state_revision"]
        for payload in ({}, {"deckstring": 1}, {"deckstring": code, "select": True},
                        {"deckstring": "PRIVATE_NOTE"}, {"deckstring": code + code}):
            bad = client.post("/api/deck/preview", json=payload)
            assert bad.status_code == 422
            assert "PRIVATE_NOTE" not in bad.text and code not in bad.text
        reply = client.post("/api/deck/preview", json={"deckstring": code})
        reply.raise_for_status()
        assert reply.json()["size"] == 40 and reply.json()["format"] == "wild"
        assert reply.json()["missing"] == 40
        assert code not in reply.text
        assert client.get("/api/deck/remaining").json() == before
        live = client.get("/api/state").json()
        assert live["tracker_only"] and live["state_revision"] == version
        assert live["analysis_request_id"] is None and not main.router.inference_enabled
