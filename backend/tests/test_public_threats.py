import json

import pytest

from app.game import Card, GameState, Route
from app.game.public_threats import assess_threats, explain_threats
from app.game.scenario_eval import build_weighted_successors, evaluate_routes_with_cvar
from test_kb_rag_and_overlay import GATED, overlay, state_snapshot, store


METADATA = {"BuildNumber": "258741", "GameType": "GT_RANKED", "FormatType": "FT_STANDARD"}
STANDARD = {"build": 258741, "format": "standard"}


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
    store.upsert_archetype("直伤法", {**STANDARD, "cards": first})
    path = tmp_path / "threat_decks.json"
    path.write_text(json.dumps([
        {"name": "控场法", "cards": second, "patch": "258741", "format": "2"},
        {**STANDARD, "cards": first[::-1]},
        {**STANDARD, "cards": first[:-1]},
        {**STANDARD, "cards": [1] * 30},
    ]), encoding="utf-8")
    return path


def test_public_evidence_changes_posterior_and_actual_cvar(store, pool):
    a, b = [assess_threats(store, (cid,), 25, pool, METADATA)[0] for cid in ("A", "B")]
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
    matrix, report = assess_threats(store, ("CS2_029",), 25, pool, METADATA)
    assert report["status"] == "active" and report["candidates"] == 1
    assert report["duplicates"] == 1 and report["invalid"] >= 2
    assert report["mapped"] == 60 and report["mapping_rate"] == 1
    assert len(matrix.posterior.probabilities) == 1
    assert {e.threat: e.probability for e in matrix.estimates}["face"] == pytest.approx(3 / 29)
    for evidence in [("UNKNOWN",), ("A",) * 3, ("CS2_029", "CS2_093")]:
        missing, details = assess_threats(store, evidence, 15, pool, METADATA)
        assert missing is None and details["status"] == "no_match"
    for observed, remaining, reason in [((), 25, "no_evidence"), (("A",), 0, "empty_deck")]:
        missing, details = assess_threats(store, observed, remaining, pool, METADATA)
        assert missing is None and details["status"] == reason
    pool.write_text("invalid", encoding="utf-8")
    assert assess_threats(store, ("CS2_093",), 25, pool, METADATA)[0] is None


@pytest.mark.parametrize("changes", [
    {"BuildNumber": ""}, {"BuildNumber": "258741.0"}, {"GameType": "GT_BATTLEGROUNDS"},
    {"FormatType": "FT_UNKNOWN"},
])
def test_incomplete_or_unsupported_context_falls_back(store, pool, changes):
    matrix, details = assess_threats(store, ("A",), 25, pool, {**METADATA, **changes})
    assert matrix is None and details["status"] == "missing_context"


def test_copy_mapping_counts_and_conflicts_reject_whole_decks(store, pool):
    store.import_cards([{"id": "CONFLICT", "dbfId": 3, "type": "SPELL"}])
    missing = list(range(1, 15)) * 2 + [99999, 99999]
    rows = json.loads(pool.read_text(encoding="utf8"))
    pool.write_text(json.dumps(rows + [{**STANDARD, "cards": missing}]), encoding="utf8")
    matrix, details = assess_threats(store, ("A",), 25, pool, METADATA)
    assert details["ambiguous"] == 4 and details["missing"] == 2 and details["mapped"] == 84
    assert details["mapping_rate"] == pytest.approx(84 / 90)
    assert details["candidates"] == 1 and len(matrix.posterior.probabilities) == 1
    assert "CONFLICT" not in str(details) and "99999" not in str(details)


def test_catalog_batches_preserve_conflicts_and_input_copy_order(store):
    store.import_cards([{"id": f"X{i}", "dbfId": i} for i in (1, 901)]
                       + [{"id": "OTHER", "dbfId": 901}])
    matches = store.deck_id_matches([*range(1, 902), 1, 901])
    assert matches[1] == ["X1"] and not matches[900] and set(matches[901]) == {"OTHER", "X901"}
    assert store.resolve_deck_ids([1, 1]) == ["X1", "X1"]
    for invalid in ([1, 901], [1, "1"], [True], [2**63]):
        assert store.resolve_deck_ids(invalid) == []


def test_filter_before_dedup_and_match_the_full_wild_list(store, pool):
    metadata = {**METADATA, "FormatType": "FT_WILD"}
    cards = list(range(1, 21)) * 2
    stale = [{"format": "wild", "build": 258740}, STANDARD, {"format": "wild"},
             {"format": "wild", "build": 258741, "game_type": "GT_VS_AI"},
             {"format": "wild", "build": 258741, "patch": "258740"},
             {"build": "258741"}, {"format": "wild", "patch": "1.2.3"}]
    pool.write_text(json.dumps([{**row, "cards": cards} for row in stale]), encoding="utf8")
    matrix, report = assess_threats(store, ("A",), 32, pool, metadata)
    assert matrix is None and report["status"] == "no_samples"
    assert report["outdated"] >= 1 and report["mapping_rate"] is None
    rows = [{**row, "cards": cards} for row in stale]
    rows.append({"build": "258741", "format": "1", "cards": cards[::-1]})
    pool.write_text(json.dumps(rows), encoding="utf8")
    matrix, report = assess_threats(store, ("A",), 32, pool, metadata)
    assert report["build"] == 258741 and report["format"] == "wild"
    assert report["sizes"]["40"] >= 1 and report["candidates"] == 1
    assert report["mapped"] == 40 and report["duplicates"] == 0
    assert {e.threat: e.probability for e in matrix.estimates}["face"] == pytest.approx(4 / 39)


def test_empty_sample_pool_and_neutral_only_lists_are_distinct(store, tmp_path):
    path = tmp_path / "absent.json"
    matrix, report = assess_threats(store, ("NEUTRAL_1",), 20, path, METADATA)
    assert matrix is None and report["status"] == "no_samples"
    ids = list(range(1, 16))
    store.import_cards([{"id": f"NEUTRAL_{i}", "dbfId": i, "type": "SPELL"} for i in ids])
    store.upsert_archetype("neutral", {**STANDARD, "cards": ids * 2})
    matrix, report = assess_threats(store, ("NEUTRAL_1",), 20, path, METADATA)
    assert matrix is None and report["status"] == "no_signal"


def test_unavailable_catalog_does_not_echo_private_error(store, pool, monkeypatch):
    def unavailable():
        raise OSError("PRIVATE_SOURCE")

    monkeypatch.setattr(store, "archetypes", unavailable)
    matrix, report = assess_threats(store, ("A",), 25, pool, METADATA)
    assert matrix is None and report["status"] == "unavailable"
    assert "PRIVATE_SOURCE" not in str(report)


@pytest.mark.parametrize("failure", ["is_file", "open"])
def test_unreadable_optional_file_keeps_the_store_sample(store, pool, monkeypatch, failure):
    def unavailable(*args, **kwargs):
        raise PermissionError("PRIVATE_PATH")

    with monkeypatch.context() as patch:
        patch.setattr(type(pool), failure, unavailable)
        matrix, report = assess_threats(store, ("A",), 25, pool, METADATA)
    assert matrix is not None and report["status"] == "active"
    assert report["invalid"] == report["candidates"] == 1 and report["mapped"] == 30
    assert "PRIVATE_PATH" not in str(report)


def test_gated_uses_only_live_public_plays_and_expires(overlay, pool):
    client, router, adapter, mode = overlay
    adapter.state = GameState(match_id="public", mana=3, hero_health=4, hand=[Card("A", "A", cost=1)])
    snapshot = state_snapshot(adapter, mode)
    snapshot["opponent_played_cards"] = ["A"]
    assert client.post(GATED, json={"state": snapshot}).json()["threat_explanation"] == []
    adapter.apply("PLAY_CARD player=opponent entity_id=8 card_id=B origin=deck")
    forged = {**state_snapshot(adapter, mode), **METADATA, "live_evidence": {"build": 258741}}
    denied = client.post(GATED, json={"state": forged}).json()
    assert denied["threat_explanation"] == [] and denied["threat_diagnostics"]["status"] == "missing_context"
    adapter.live_evidence.metadata.update(METADATA)
    live = state_snapshot(adapter, mode)
    response = client.post(GATED, json={"state": live})
    assert response.status_code == 200
    body = response.json()
    lines = body["threat_explanation"]
    assert body["threat_diagnostics"]["status"] == "active"
    assert body["threat_diagnostics"]["candidates"] == 2
    assert len(lines) == 2 and "控场法" in lines[0] and "下抽估计" in lines[1]
    assert state_snapshot(adapter, mode)["live_tracker"]["threat_explanation"] == lines
    assert all("控场法" not in prompt for prompt in router.prompts)
    assert client.post(GATED, json={"state": live, "kb_context": True}).json()["threat_diagnostics"]["status"] == "active"
    assert client.post(GATED, json={"state": {"mana": 1}}).json()["threat_explanation"] == []
    adapter.live_evidence.observe("DebugPrintGame", "BuildNumber=258742", None, False)
    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})
    assert response.json()["threat_diagnostics"]["status"] == "missing_context"
    assert response.json()["threat_explanation"] == []
    adapter.apply({"type": "TURN_START", "turn": 2})
    assert state_snapshot(adapter, mode)["live_tracker"]["threat_explanation"] == []
