import json

import pytest

from app.game import Card, GameState, Route
from app.game.public_threats import explain_threats, public_threats
from app.game.scenario_eval import build_weighted_successors, evaluate_routes_with_cvar
from test_kb_rag_and_overlay import GATED, overlay, state_snapshot, store


@pytest.fixture
def pool(store, tmp_path, monkeypatch):
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path))
    ids = ["A", "B", "CS2_029", "CS2_024", "CS2_093", "CS2_032", "CS1_130"]
    ids.extend(f"OTHER_{i}" for i in range(14))
    store.import_cards([{"id": cid, "dbfId": i, "name": cid, "type": "SPELL"}
                        for i, cid in enumerate(ids, 1)])
    fillers = list(range(8, 19)) * 2
    first = [1, 1, 2, 3, 3, 4, 4, 7] + fillers
    second = [1, 2, 2, 5, 5, 6, 6, 7] + fillers
    store.upsert_archetype("直伤法", {"cards": first})
    path = tmp_path / "threat_decks.json"
    path.write_text(json.dumps([{"name": "控场法", "cards": second}, {"cards": first[::-1]},
                                {"cards": [1] * 29}, {"cards": [1] * 29 + [99999]}]), encoding="utf-8")
    return path


def test_public_evidence_changes_posterior_and_actual_cvar(store, pool):
    a, b = [public_threats(store, (cid,), 25, pool) for cid in ("A", "B")]
    assert "直伤法" in explain_threats(a)[0] and "控场法" in explain_threats(b)[0]
    assert len(a.posterior.probabilities) == 2
    state = GameState(hero_health=4, hero_armor=1)
    route = Route("hold", [], 0)
    scenarios = build_weighted_successors(state, route, None, threat_matrix=a)
    assert sum(w for _, w in scenarios) == pytest.approx(1)
    assert sum(w for s, w in scenarios if not s.hero_health) == pytest.approx(4 * 2 / (3 * 29), abs=1e-6)
    first, second = [evaluate_routes_with_cvar(state, [route], threat_matrix=m)[0] for m in (a, b)]
    assert first.cvar < second.cvar
    assert first.j_risk < second.j_risk
    assert state.hero_armor == 1 and state.hero_health == 4
    state.hero_armor = 10
    assert all(s.hero_health == 4 for s, _ in build_weighted_successors(state, route, None, threat_matrix=a))


def test_remaining_copies_and_insufficient_evidence(store, pool):
    matrix = public_threats(store, ("CS2_029",), 25, pool)
    assert len(matrix.posterior.probabilities) == 1
    assert {e.threat: e.probability for e in matrix.estimates}["face"] == pytest.approx(3 / 29)
    for evidence in [(), ("UNKNOWN",), ("A",) * 3, ("CS2_029", "CS2_093")]:
        assert public_threats(store, evidence, 15, pool) is None
    assert public_threats(store, ("A",), 0, pool) is None
    pool.write_text("invalid", encoding="utf-8")
    assert public_threats(store, ("CS2_093",), 25, pool) is None


def test_gated_uses_only_live_public_plays_and_expires(overlay, pool):
    client, router, adapter, mode = overlay
    adapter.state = GameState(match_id="public", mana=3, hero_health=4, hand=[Card("A", "A", cost=1)])
    snapshot = state_snapshot(adapter, mode)
    snapshot["opponent_played_cards"] = ["A"]
    assert client.post(GATED, json={"state": snapshot}).json()["threat_explanation"] == []
    adapter.apply("PLAY_CARD player=opponent entity_id=8 card_id=B origin=deck")
    live = state_snapshot(adapter, mode)
    response = client.post(GATED, json={"state": live})
    assert response.status_code == 200
    body = response.json()
    lines = body["threat_explanation"]
    assert len(lines) == 2 and "控场法" in lines[0] and "下抽估计" in lines[1]
    assert state_snapshot(adapter, mode)["live_tracker"]["threat_explanation"] == lines
    assert all("控场法" not in prompt for prompt in router.prompts)
    assert client.post(GATED, json={"state": {"mana": 1}}).json()["threat_explanation"] == []
    adapter.apply({"type": "TURN_START", "turn": 2})
    assert state_snapshot(adapter, mode)["live_tracker"]["threat_explanation"] == []
