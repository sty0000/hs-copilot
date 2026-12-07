from fastapi.testclient import TestClient

from app.knowledge import KnowledgeStore
from app.packs import PackStore, _hazard



def test_gamma_hazard_progresses_and_is_mean_calibrated():
    legendary = [_hazard(20, 40, offset) for offset in (0, 19, 34, 39)]
    epic = [_hazard(5, 10, offset) for offset in (0, 4, 8, 9)]
    assert legendary[0] < legendary[1] < legendary[2] < legendary[3] == 1.0
    assert epic[0] < epic[1] < epic[2] < epic[3] == 1.0
    for mean, hard in ((20, 40), (5, 10)):
        survival, interval = 1.0, 0.0
        for offset in range(hard):
            interval += survival
            survival *= 1 - _hazard(mean, hard, offset)
        assert interval == __import__("pytest").approx(mean, abs=0.01)


def test_pack_defaults_idempotent_first_ten_and_pity_boundaries():
    packs = PackStore(KnowledgeStore().connection)
    assert {item["id"] for item in packs.types()} == {"standard", "golden"}
    assert len(PackStore(packs.connection).types()) == 2
    packs.add_type({"id": "sample", "name": "测试包", "legendary_mean": 20, "legendary_hard": 40, "epic_mean": 5, "epic_hard": 10, "first_10_legendary": True})
    for n in range(1, 10):
        packs.open("sample", [{"rarity": "common"}], f"2026-01-01T00:{n:02d}:00Z")
        assert packs.stats("sample")["packs"][0]["pity"]["normal"] == {"epic": n, "legendary": n}
    risk = packs.stats("sample")["packs"][0]["next_risk"]["normal"]
    assert risk["legendary"] == 1.0  # the tenth pack
    summary = packs.stats("sample")["packs"][0]["probabilities"]["normal"]["legendary"]
    assert summary["pity_limit"] == 10
    assert summary["packs_until_guaranteed"] == 1
    packs.open("sample", [{"rarity": "legendary"}], "2026-01-01T00:10:00Z")
    summary = packs.stats("sample")["packs"][0]["probabilities"]["normal"]["legendary"]
    assert summary["pity_limit"] == 40
    assert summary["packs_until_guaranteed"] == 40
    assert packs.stats("sample")["packs"][0]["pity"]["normal"] == {"epic": 0, "legendary": 0}
    for n in range(1, 41):
        packs.open("sample", [{"rarity": "common"}], f"2026-01-02T00:{n:02d}:00Z")
    pity = packs.stats("sample")["packs"][0]["pity"]["normal"]
    assert pity == {"epic": 10, "legendary": 40}


def test_signature_and_golden_tracks_do_not_reset_normal_pity():
    packs = PackStore(KnowledgeStore().connection)
    packs.add_type({"id": "mixed", "name": "混合包", "golden_pack_policy": "mixed"})
    packs.open("mixed", [{"rarity": "common"}], "2026-01-01T00:00:00Z")
    packs.open("mixed", [{"rarity": "signature"}], "2026-01-01T00:01:00Z")
    packs.open("mixed", [{"rarity": "legendary", "golden": True}], "2026-01-01T00:02:00Z")
    pity = packs.stats("mixed")["packs"][0]["pity"]
    assert pity["normal"] == {"epic": 2, "legendary": 2}
    assert pity["golden"] == {"epic": 0, "legendary": 0}
    assert packs.stats("mixed")["packs"][0]["observed"]["rarities"]["signature"] == 1
    assert packs.open("golden", [{"rarity": "legendary", "golden": True}], "2026-01-01T01:00:00Z")
    try:
        packs.open("golden", [{"rarity": "common"}], "2026-01-01T01:01:00Z")
    except ValueError as exc:
        assert "all_golden" in str(exc)
    else:
        raise AssertionError("all_golden policy must reject a normal pull")


def test_calibration_baseline_survives_chronological_replay_and_delete():
    packs = PackStore(KnowledgeStore().connection)
    common = packs.open("standard", [{"rarity": "common"}], "2026-01-02T00:00:00Z")
    assert packs.stats("standard")["packs"][0]["pity"]["normal"]["legendary"] == 1
    calibration = packs.calibrate("standard", "normal", "legendary", 7)
    assert calibration["baseline"] == 6
    assert packs.delete(common["id"])
    # Removing replay history does not silently erase the user-supplied calibration.
    assert packs.stats("standard")["packs"][0]["pity"]["normal"]["legendary"] == 6


def test_stats_report_future_observed_dust_and_luck():
    packs = PackStore(KnowledgeStore().connection)
    packs.open("standard", [{"rarity": "common"}, {"rarity": "epic"}, {"rarity": "signature"}], "2026-01-01T00:00:00Z")
    stats = packs.stats("standard")["packs"][0]
    assert {"future_probability", "probabilities", "observed", "luck"} <= stats.keys()
    summary = stats["probabilities"]["normal"]["legendary"]
    assert {"next_pack_probability", "prob_within_5", "prob_within_10", "packs_until_guaranteed"} <= summary.keys()
    assert stats["observed"]["dust"] == 105
    assert stats["luck"]["legendary_delta"] == -0.05


def test_pack_rest_routes(monkeypatch, tmp_path):
    from app import main
    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "packs.db")
    with TestClient(main.app) as client:
        assert len(client.get("/api/packs/types").json()["types"]) >= 2
        assert client.post("/api/packs/types", json={"id": "rest", "name": "REST包", "first_10_legendary": True}).status_code == 200
        opened = client.post("/api/packs/open", json={"pack_type_id": "rest", "pulls": [{"rarity": "signature"}], "opened_at": "2026-01-01T00:00:00Z"})
        assert opened.status_code == 200
        opening_id = opened.json()["id"]
        calibration = client.post("/api/packs/calibrate", json={"pack_type_id": "rest", "finish": "normal", "rarity": "epic", "offset": 4})
        assert calibration.status_code == 200
        stats = client.get("/api/packs/stats", params={"pack_type_id": "rest"}).json()["packs"][0]
        assert stats["pity"]["normal"]["epic"] == 4
        assert {"future_probability", "observed", "luck"} <= stats.keys()
        assert client.delete(f"/api/packs/open/{opening_id}").json()["deleted"]
