import json

from fastapi.testclient import TestClient

from app import main
from app.deck import DeckCodec
from app.knowledge import KnowledgeStore


def test_diagnostics_does_not_expose_log_paths_or_private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path / "unavailable"))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))
    with TestClient(main.app) as client:
        client.post("/api/logs/poll")
        row = client.get("/api/diagnostics").json()
        assert row["version"] == main.app.version
        assert row["logs"]["status"] == "disconnected"
        assert row["catalog"] == {"total": 0, "patch": None, "mixed": False}
        assert row["deck"] == {"received": 0, "expected": None, "exact": False, "complete": False,
                               "mapped": 0, "missing": 0, "ambiguous": 0}
        assert "unavailable" not in json.dumps(row)


def test_mapping_counts_copies_and_invalidates_cached_summary(tmp_path):
    store = KnowledgeStore(tmp_path / "local.db")
    try:
        store.import_cards([{"id": "one", "dbfId": 1}, {"id": "two", "dbfId": 2}], "a")
        keys = [1, 1, 2, 3, 3]
        result = store.catalog_diagnostics(keys, [])
        assert result["catalog"] == {"total": 2, "patch": "a", "mixed": False}
        assert result["mapped"] == 3 and result["missing"] == 2
        store.import_cards([{"id": "other", "dbfId": 1}], "b")
        assert store.catalog_diagnostics(keys, []) == {
            "catalog": {"total": 3, "patch": None, "mixed": True},
            "mapped": 1, "missing": 2, "ambiguous": 2,
        }
        assert store.catalog_diagnostics([], ["one", "one", "missing"])["mapped"] == 2
    finally:
        store.connection.close()


def test_diagnostics_from_unmapped_queue_to_full_catalog(tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "data"))
    code = DeckCodec.encode(list(range(1, 41)), [42])
    (session / "Decks.log").write_text(f"Finding Game With Deck:\n### private\n# Deck ID: 7\n{code}\n")
    (session / "Power.log").write_bytes(b"GAME_START match_id=game\nDRAW entity_id=10 card_id=C1\n")
    with TestClient(main.app) as client:
        state = client.post("/api/logs/poll").json()["state"]
        assert state["live_tracker"]["remaining_deck"]["deck_size"] == 39
        before = client.get("/api/diagnostics").json()
        assert "private" not in json.dumps(before) and code not in json.dumps(before)
        assert before["deck"]["expected"] == before["deck"]["missing"] == 40
        assert not before["deck"]["exact"]
        cards = [{"id": f"C{i}", "name": f"Card {i}", "dbfId": i} for i in range(1, 41)]
        assert client.post("/api/knowledge/cards/import", headers={"X-Card-Import": "local"},
                           json={"cards": cards, "patch": "demo"}).status_code == 200
        after = client.get("/api/diagnostics").json()
        assert after["catalog"]["patch"] == "demo"
        assert after["deck"]["mapped"] == 40 and after["deck"]["exact"]
        # Simulate a delayed next poll without changing the last health flag.
        async def stalled_poll():
            return 0
        monkeypatch.setattr(main.app.state.logs, "poll", stalled_poll)
        main.adapter.log_valid_until = 0.0
        assert not client.get("/api/diagnostics").json()["deck"]["exact"]
        assert not client.get("/api/deck/remaining").json()["exact"]
