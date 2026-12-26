"""Offline contracts for the gated Overlay, opt-in local retrieval and arena scoring."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.arena import score_arena_pick
from app.core.contracts import CardCoverage
from app.deck import decode_deckstring
from app.game import Card, GameState, StreamingStateAdapter
from app.knowledge import KnowledgeStore, sync_remote_source
from app.knowledge.sources import JsonDeckKnowledgeSource
from app.llm import LLMRouter
from app.logs import LogModeAdapter
from app.routes_phase3a import add_phase3a_routes, retrieve_kb_context, state_snapshot
from app.training.bilibili_screener import FetchResult, VideoMeta, screening_report


DECK = "AAEBAf0EAA9NccAB/AG7AosDlQO/A6sEtATmBPsElgXsB/MIAAA="
GATED = "/api/llm/analysis/gated"


@pytest.fixture
def store():
    db = KnowledgeStore(":memory:")
    try:
        yield db
    finally:
        db.connection.close()


class OfflineRouter(LLMRouter):
    def __init__(self):
        super().__init__()
        self.prompts = []
        self.reply = '{"choice_id":1,"play_around":false,"reason":"选择第二条"}'

    async def complete(self, request, endpoint):
        self.prompts.append(request.prompt)
        return {"text": self.reply, "status_code": 200, "finish_reason": "stop"}


@pytest.fixture
def overlay(store):
    app, router = FastAPI(), OfflineRouter()
    adapter, mode = StreamingStateAdapter(), LogModeAdapter()
    adapter.apply("TURN_START turn=1 player=me")
    adapter.log_health = "live"
    add_phase3a_routes(app, get_store=lambda: store, adapter=adapter, mode_adapter=mode, router=router)
    with TestClient(app) as client:
        yield client, router, adapter, mode


def test_state_snapshot_live_tracker_exposes_counts_without_opponent_hidden_zones():
    adapter, mode = StreamingStateAdapter(), LogModeAdapter()
    adapter.apply({"type": "PLAY_CARD", "card_id": "OWN_A", "player": "me"})
    adapter.apply({"type": "PLAY_CARD", "card_id": "OWN_A", "player": "me"})
    adapter.apply({"type": "PLAY_CARD", "card_id": "OWN_B", "player": "me"})
    adapter.apply({"type": "PLAY_CARD", "card_id": "OPP_A", "player": "opponent"})
    adapter.apply({"type": "DRAW", "card_id": "OWN_C", "player": "me"})
    adapter.state.deck_size = 17
    mode.state.decks.card_ids = ["OWN_A", "OWN_A", "OWN_B", "OWN_C", "OWN_D"]

    snapshot = state_snapshot(adapter, mode)

    tracker = snapshot["live_tracker"]
    assert tracker["deck_size"] == 17
    assert tracker["own_played_count"] == 3
    assert tracker["own_played_counts"] == {"OWN_A": 2, "OWN_B": 1}
    assert tracker["known_remaining_in_loaded_deck"] == 1
    assert tracker["opponent_played_count"] == 1
    assert tracker["opponent_played_counts"] == {"OPP_A": 1}
    assert tracker["gate3"] == {"status": "not_run", "reranked": False}
    assert "hand" not in tracker and "deck" not in tracker
    assert not any("opponent_hand" in key or "opponent_deck" in key for key in tracker)


def test_state_snapshot_counts_duplicate_known_draws_after_one_copy_is_played():
    adapter, mode = StreamingStateAdapter(), LogModeAdapter()
    mode.state.decks.card_ids = ["A", "A", "B"]
    adapter.apply({"type": "DRAW", "card_id": "A", "player": "me"})
    adapter.apply({"type": "DRAW", "card_id": "A", "player": "me"})
    adapter.apply({"type": "PLAY_CARD", "card_id": "A", "player": "me"})

    assert state_snapshot(adapter, mode)["live_tracker"]["known_remaining_in_loaded_deck"] == 1


def test_gated_prompt_preserves_zero_cost_and_zero_attack_public_card_fields(overlay, store):
    client, router, adapter, mode = overlay
    store.import_cards([
        {"id": "ZERO_SPELL", "name": "零费法术", "text": "抽一张牌", "cost": 0, "type": "SPELL", "attack": 0, "health": 0},
        {"id": "ZERO_ATTACK", "name": "零攻随从", "text": "战吼：发现一张牌", "cost": 2, "type": "MINION", "attack": 0, "health": 3},
    ])
    adapter.state = GameState(
        match_id="zero-fields",
        mana=3,
        hand=[
            Card("ZERO_SPELL", "未知法术", cost=0, is_spell=True, damage=1, effects={"direct_damage"}, coverage=CardCoverage.PARTIAL_PROXY),
            Card("ZERO_ATTACK", "未知随从", cost=2, attack=0, health=3, damage=1, effects={"direct_damage"}, coverage=CardCoverage.PARTIAL_PROXY),
            Card("OTHER", "其他牌", cost=1, coverage=CardCoverage.PARTIAL_PROXY),
        ],
    )

    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})

    assert response.status_code == 200
    assert "零费法术 | 抽一张牌 | 0 | SPELL | 0 | 0" in "\n".join(router.prompts)
    assert "零攻随从 | 战吼：发现一张牌 | 2 | MINION | 0 | 3" in "\n".join(router.prompts)


def test_state_snapshot_exposes_same_game_gated_summary_and_resets_on_new_game(overlay):
    client, _router, adapter, mode = overlay
    adapter.state = GameState(match_id="game-1", mana=3, hand=[Card(f"CARD_{index}", f"牌{index}", cost=1) for index in range(3)])
    before = state_snapshot(adapter, mode)["live_tracker"]
    assert before["candidate_coverage"] is None
    assert before["gate3"] == {"status": "not_run", "reranked": False}

    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})
    assert response.status_code == 200
    tracker = state_snapshot(adapter, mode)["live_tracker"]
    assert tracker["candidate_coverage"] == response.json()["candidate_coverage"]
    assert tracker["gate3"]["status"] == response.json()["gate"]

    adapter.apply({"type": "GAME_START", "match_id": "game-2"})
    reset = state_snapshot(adapter, mode)["live_tracker"]
    assert reset["candidate_coverage"] is None
    assert reset["threat_alerts"] == []
    assert reset["gate3"] == {"status": "not_run", "reranked": False}


def test_late_gate_after_toggle_is_discarded(overlay, monkeypatch):
    client, router, adapter, mode = overlay
    adapter.state = GameState(match_id="playing", mana=3, hand=[
        Card(str(i), "card", cost=1, effects={"direct_damage"}, damage=1) for i in range(3)
    ])

    async def complete(request, endpoint):
        adapter.mode_epoch += 1
        adapter.tracker_only = True
        return {"text": router.reply, "status_code": 200}

    monkeypatch.setattr(router, "complete", complete)
    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})
    assert response.status_code == 409
    assert adapter.last_gated_summary is None


def test_late_gate_does_not_restore_summary_after_new_game_with_same_id(overlay, monkeypatch):
    client, router, adapter, mode = overlay
    adapter.state = GameState(match_id="same", mana=3, hand=[
        Card(str(i), "card", cost=1, effects={"direct_damage"}, damage=1) for i in range(3)
    ])

    async def complete(request, endpoint):
        adapter.apply({"type": "GAME_START", "match_id": "same"})
        return {"text": router.reply, "status_code": 200}

    monkeypatch.setattr(router, "complete", complete)
    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})
    assert response.status_code == 409
    assert adapter.state.hand == [] and adapter.last_gated_summary is None


def test_late_gate_after_mana_change_is_rejected(overlay, monkeypatch):
    client, router, adapter, mode = overlay
    adapter.state = GameState(match_id="same", mana=3, hand=[
        Card(str(i), "card", cost=1, effects={"direct_damage"}, damage=1) for i in range(3)
    ])

    async def complete(request, endpoint):
        adapter.state.mana -= 1
        return {"text": router.reply, "status_code": 200}

    monkeypatch.setattr(router, "complete", complete)
    response = client.post(GATED, json={"state": state_snapshot(adapter, mode)})
    assert response.status_code == 409 and adapter.last_gated_summary is None


def test_only_explicit_sync_imports_verified_tier1_decks_and_arena_scores(tmp_path, store):
    decks, tiers = tmp_path / "report.json", tmp_path / "arena.json"
    source = JsonDeckKnowledgeSource(decks, tiers)
    report = screening_report(FetchResult((
        VideoMeta("BV1", 12, "UP", "传说复盘", DECK),
        VideoMeta("BV2", 12, "UP", "精彩集锦", DECK),
        VideoMeta("BV3", 15, "UP", "酒馆战棋", DECK),
    )))
    decks.write_text(json.dumps(report), encoding="utf8")
    tiers.write_text(json.dumps({"scores": [{"card_id": "CS2_001", "score": 4.0}]}), encoding="utf8")
    archetype, = source.fetch_archetypes("live").values()
    assert archetype["bvid"] == "BV1"
    assert archetype["cards"] == decode_deckstring(DECK).cards
    assert not store.archetypes() and not store.arena_tier_scores()
    assert sync_remote_source(store, source, "live") == {"archetypes": 1, "arena_scores": 1}
    assert store.arena_tier_scores() == [{"card_id": "CS2_001", "score": 4, "patch": "live"}]
    # Public card IDs and a deckstring's numeric DBF IDs must match via the local cards table.
    store.import_cards([{"id": "CS2_001", "dbfId": archetype["cards"][0]}])
    assert "传说复盘" in retrieve_kb_context(store, GameState(played_cards=["CS2_001"]))[0]


def test_candidate_report_rechecks_claimed_decks_before_any_write(tmp_path, store):
    path = tmp_path / "report.json"
    source = JsonDeckKnowledgeSource(decks_path=path)
    rows = [
        {"tier": "tier1_teaching", "verified_deckstrings": [DECK, DECK]},
        {"tier": "tier2_highlight", "verified_deckstrings": ["broken"]},
    ]
    report = {"candidates": [{"representative_videos": rows}]}
    path.write_text(json.dumps(report), encoding="utf8")
    assert len(source.fetch_archetypes("test")) == 1
    rows[0]["verified_deckstrings"].append(DECK[:-8])
    path.write_text(json.dumps(report), encoding="utf8")
    before = store.connection.total_changes
    with pytest.raises(ValueError, match="invalid Tier 1"):
        sync_remote_source(store, source, "test")
    assert store.connection.total_changes == before


@pytest.mark.parametrize("bad", [False, None, "bad", float("inf"), float("nan")])
def test_invalid_arena_json_does_not_partially_import(tmp_path, store, bad):
    path = tmp_path / "arena.json"
    path.write_text(json.dumps({"GOOD": 0.5, "BAD": bad}), encoding="utf8")
    with pytest.raises(ValueError, match="finite"):
        sync_remote_source(store, JsonDeckKnowledgeSource(arena_path=path), "test")
    assert not store.arena_tier_scores()


def test_tiers_keyed_by_id_not_display_name_with_base_fallback(overlay, store):
    client, *_ = overlay
    cards = [{"id": key, "name": "同名牌", "cost": 1, "attack": 2, "health": 3} for key in ("A", "B", "C")]
    store.set_arena_tier_score("A", -1.25)
    store.set_arena_tier_score("B", 2.5)
    base, = score_arena_pick([Card("C", "同名牌", cost=1, attack=2, health=3)], [])
    picks = client.post("/api/arena/score", json={"cards": cards}).json()["picks"]
    assert [pick["card_id"] for pick in picks] == ["B", "C", "A"]
    assert [pick["score"] for pick in picks] == pytest.approx([base.score + 2.5, base.score, base.score - 1.25])
    assert "知识库牌级分 +2.50" in picks[0]["reasons"]
    assert picks[1]["reasons"] == base.reasons
    assert "知识库牌级分 -1.25" in picks[2]["reasons"]
    assert client.post("/api/arena/score", json={"cards": ["BAD"]}).status_code == 422


def test_retrieval_read_only_top_three_no_hidden_zones_or_resolved_overrides(store):
    store.upsert_archetype("控制法", {"signature": ["FIRE", "WALL"], "answers": ["铺场"]})
    store.add_override(card_ids=["FIRE"], text="已修复", status="resolved")
    store.add_override(card_ids=["FIRE"], text="主动解场")
    store.add_note("防守", "冰墙" + "长" * 400)
    store.add_note("防守", "冰墙备选")
    store.add_override(card_ids=["HIDDEN"], text="泄露")
    state = GameState(
        opponent_board=[Card("WALL", "冰墙")], played_cards=["FIRE"],
        hand=[Card("HIDDEN", "手牌")], deck=[Card("HIDDEN", "牌库")],
    )
    store.connection.execute("PRAGMA query_only = ON")
    hints = retrieve_kb_context(store, state)
    assert len(hints) == 3 and all(len(hint) <= 160 for hint in hints)
    assert hints[0].startswith("[套牌] 控制法")
    assert "主动解场" in hints[1]
    assert hints[2].startswith("[笔记]")
    assert "泄露" not in str(hints) and "已修复" not in str(hints)
    assert retrieve_kb_context(store, GameState(deck=state.deck)) == ()


def test_overlay_live_snapshot_opt_in_context_preserves_cvar_and_validates_choice(overlay, store):
    client, router, adapter, mode = overlay
    adapter.state = GameState(
        mana=3, played_cards=["FIRE"],
        hand=[Card(key, key, cost=1, effects={"direct_damage"}, damage=1) for key in ("a", "b", "c")],
    )
    snapshot = state_snapshot(adapter, mode)
    store.add_override(card_ids=["FIRE"], text="对局提示")
    default = client.post(GATED, json={"state": snapshot}).json()
    body = client.post(GATED, json={"state": snapshot, "kb_context": True}).json()
    assert body["gate"] == "gate3" and body["risk_anchor_source"] == "cvar"
    assert body["chosen_line_id"] == 1 and body["chosen_actions"] == body["routes"][1]["actions"]
    assert "对局提示" not in router.prompts[0] and "对局提示" in router.prompts[1]
    assert default["routes"] == body["routes"]
    assert body["routes"][1]["risk"]["risk_anchor_source"] == "cvar"
    router.reply = '{"choice_id":999,"play_around":false,"reason":"不可用路线"}'
    fallback = client.post(GATED, json={"state": snapshot, "kb_context": True}).json()
    assert fallback["gate"] == "fallback" and fallback["fallback_reason"] == "invalid_schema"
    assert fallback["chosen_line_id"] in range(len(body["routes"]))
    assert client.post(GATED, json={"kb_context": ["注入"]}).status_code == 422
    adapter.state.hand.pop()
    assert client.post(GATED, json={"state": snapshot}).status_code == 409


def test_gate1_gate2_never_read_kb_hints_or_call_llm(overlay, store):
    client, router, adapter, mode = overlay
    adapter.state = GameState(
        mana=1, opponent_health=2, hand=[Card("bolt", "直伤", cost=1, damage=2, effects={"direct_damage"})],
        played_cards=["OLD"],
    )
    statements = []
    store.connection.set_trace_callback(statements.append)
    for expected in ("gate1", "gate2"):
        payload = {"state": state_snapshot(adapter, mode), "kb_context": True}
        assert client.post(GATED, json=payload).json()["gate"] == expected
        adapter.state.mana = 0
    assert not router.prompts
    assert not any(name in sql for name in ("meta_archetypes", "rule_overrides", "notes_fts") for sql in statements)


def test_unavailable_optional_kb_keeps_gate3_candidates(overlay, store):
    client, router, *_ = overlay
    store.connection.execute("DROP TABLE notes_fts")
    state = {
        "mana": 3, "played_cards": ["FIRE"],
        "hand": [
            {"id": key, "name": key, "cost": 1, "damage": 1, "effects": ["direct_damage"]}
            for key in ("a", "b", "c")
        ],
    }
    result = client.post(GATED, json={"state": state, "kb_context": True})
    assert result.status_code == 200 and result.json()["gate"] == "gate3"
    assert "kb_context" not in router.prompts[0] and "solver_anchors" in router.prompts[0]
