import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.game import StreamingStateAdapter
from app.llm import LLMRouter
from app.logs import LogModeAdapter
from app.packs import DEFAULT_PACK_TYPES, PackStore
from app.routes_phase3a import add_phase3a_routes


@pytest.fixture
def pack_api():
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        app = FastAPI()
        add_phase3a_routes(
            app, get_store=lambda: SimpleNamespace(connection=db),
            adapter=StreamingStateAdapter(), mode_adapter=LogModeAdapter(), router=LLMRouter(),
        )
        with TestClient(app) as client:
            yield db, client


@pytest.mark.parametrize("schema", ["empty", "current", "legacy"])
def test_repeated_pack_polling_keeps_connection_and_transaction_untouched(pack_api, schema):
    db, client = pack_api
    if schema != "empty":
        writer = PackStore(db)
        writer.add_type({"id": "standard", "name": "自定义", "legendary_mean": 15})
        writer.open("standard", [{"rarity": "rare"}])
        if schema == "legacy":
            db.execute("ALTER TABLE pack_pity_offsets DROP COLUMN baseline")
    db.row_factory = None
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("CREATE TABLE caller(value INTEGER)")
    db.execute("INSERT INTO caller VALUES(1)")
    db.execute("PRAGMA query_only=ON")
    statements = []
    db.set_trace_callback(statements.append)
    for _ in range(2):
        types = client.get("/api/packs/types").json()["types"]
        assert [item["id"] for item in types] == ["golden", "standard"]
        stats = client.get("/api/packs/stats").json()
        assert stats["openings"] == []
        assert [item["id"] for item in stats["packs"]] == ["golden", "standard"]
        single = client.get("/api/packs/stats?pack_type_id=standard").json()
        assert single["packs"] == [stats["packs"][1]]
        pack = single["packs"][0]
        if schema == "empty":
            assert types == sorted(DEFAULT_PACK_TYPES, key=lambda item: item["id"])
            assert pack["openings"] == pack["observed"]["pulls"] == 0
            assert single["openings"] == []
        else:
            assert types[1]["name"] == pack["name"] == "自定义"
            assert pack["legendary_mean"] == 15
            assert pack["pity"]["normal"]["epic"] == pack["openings"] == 1
            assert single["openings"][0]["pulls"] == [{"rarity": "rare"}]
        assert client.get("/api/packs/stats?pack_type_id=unknown").status_code == 404
    db.set_trace_callback(None)
    assert statements and all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    assert db.in_transaction and db.row_factory is None
    assert db.execute("PRAGMA foreign_keys").fetchone() == (0,)
    assert db.execute("PRAGMA query_only").fetchone() == (1,)
    db.rollback()
    assert db.execute("SELECT * FROM caller").fetchall() == []


def test_incompatible_pack_schema_is_not_reported_as_empty(pack_api):
    db, client = pack_api
    db.execute("CREATE TABLE pack_types(id TEXT, name TEXT)")
    db.execute("PRAGMA query_only=ON")
    assert client.get("/api/packs/types").status_code == 503
    assert client.get("/api/packs/stats").status_code == 503
