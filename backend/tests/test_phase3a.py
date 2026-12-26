from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.deck import build_deck
from app.game.engine import Action, Card, GameState, StreamingStateAdapter, anti_lethal, apply_action, card_from_json, hand_probability, plan_routes
from app.knowledge import KnowledgeStore
from app.llm import ContextAssembler, LLMEndpoint, LLMRouter, analyze_with_dag, review_game_over
from app.logs import ArenaLogParser, DecksLogParser, LogModeAdapter


def test_simplified_replay_and_single_space_parser_update_game_state():
    adapter = StreamingStateAdapter()
    adapter.apply("DAMAGE player=me amount=3")
    adapter.apply("TURN_START turn=4")
    adapter.apply({"type": "PLAY_CARD", "card_id": "CS2_001"})
    assert adapter.state.hero_health == 27
    assert (adapter.state.turn, adapter.state.mana) == (4, 4)
    assert adapter.state.played_cards == ["CS2_001"]


def test_card_simulation_respects_taunt_and_prioritizes_lethal():
    cards = [card_from_json({"id": "charge", "name": "冲锋", "cost": 2, "attack": 5, "health": 2, "text": "冲锋"})]
    state = GameState(mana=2, opponent_health=5, hand=cards)
    routes = plan_routes(state)
    assert routes[0].label == "极限斩杀"
    assert routes[0].lethal_probability == 1.0
    assert "Charge" in cards[0].tags
    blocked = GameState(mana=2, opponent_health=5, board=[Card("attacker", "攻击者", attack=5)], opponent_board=[Card("taunt", "墙", tags={"Taunt"})], hand=[Card("bolt", "直伤", cost=2, effects={"direct_damage"}, damage=5)])
    routes = plan_routes(blocked)
    assert any(route.lethal_probability == 1 for route in routes)
    assert all(action.target != "enemy_hero" for route in routes for action in route.actions if action.kind == "attack")


def test_arena_and_deck_log_parsers_detect_modes_redraft_and_legendary():
    decks = DecksLogParser()
    assert decks.parse('{"event":"active_deck","deckId":"ranked-1","name":"天梯套牌","cards":["A"]}').ranked_deck_id == "ranked-1"
    arena = ArenaLogParser()
    arena.parse('{"mode":"The Underground","event":"draft_start","legendary_pack":true}')
    arena.parse("Redraft available after loss")
    assert arena.state.mode == "underground"
    assert arena.state.first_pick_legendary_pack
    assert arena.state.redraft_available
    assert arena.state.draft_status == "redraft"
    arena.parse('{"mode":"The Arena","event":"match_result","result":"loss","losses":2}')
    assert arena.state.mode == "arena"
    assert arena.state.losses == 2
    modes = LogModeAdapter()
    modes.apply("Decks.log", 'selectedDeckId=ranked-1')
    assert modes.state.mode == "ranked"
    modes.apply("Arena.log", "The Arena draft_start")
    assert modes.state.mode == "arena"


def test_power_log_hslog_parser_accepts_valid_lines_and_handles_new_game():
    adapter = StreamingStateAdapter()
    lines = [
        "D 00:00:00.000 GameState.DebugPrintPower() - CREATE_GAME",
        "D 00:00:00.001 GameState.DebugPrintPower() - GameEntity EntityID=1",
        "D 00:00:00.002 GameState.DebugPrintPower() - Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]",
        "D 00:00:00.003 GameState.DebugPrintPower() - Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=2]",
        "D 00:00:00.004 GameState.DebugPrintPower() - FULL_ENTITY - Creating ID=4 CardID=HERO_08",
    ]
    for line in lines:
        adapter.apply(line)
    assert adapter._hslog_parser is not None
    assert adapter._hslog_parser.games
    assert adapter.match_id == "1"
    adapter.apply("DAMAGE player=opponent amount=4")
    assert adapter.state.opponent_health == 26


def test_knowledge_defaults_overrides_card_search_and_weight_rollback():
    store = KnowledgeStore()
    store.seed_defaults()
    store.import_cards([{"id": "CARD_1", "name": "烈焰清场", "text": "对所有敌方随从造成伤害", "cost": 4, "dbfId": 12, "cardClass": "MAGE"}])
    assert store.search_cards("烈焰清场")[0]["card_id"] == "CARD_1"
    assert len(store.active_overrides(["A", "B"], "战吼后死亡清算")) >= 2
    override_id = store.add_override(title="速记", text="待核实机制", card_ids=["A", "B"], keywords=["测试关键词"], patch="31.0")
    assert store.active_overrides(["A", "B"])[-1]["id"] == override_id
    assert store.resolve_override(override_id)
    assert all(item["id"] != override_id for item in store.active_overrides(["A", "B"]))
    version = store.tune_strategy_weights("节奏", {"face_damage": 1.1})
    store.add_match("win-1", result="win")
    learned = store.learn_strategy_weights("快攻", {"face_damage": 1.5, "safety": 0.25, "board": 0.8, "resource": 0.1})
    assert store.strategy_weights("节奏")["face_damage"] == 1.1
    assert store.strategy_weights("节奏", version)["face_damage"] == 1.1
    assert store.strategy_weights("快攻", learned)
    assert store.restore_strategy_weights("节奏", version)
    assert store.archetypes()
    assert store.arena_tier_scores()


def test_deck_builder_uses_dbf_ids_and_substitutes_missing_collection_cards():
    cards = [{"dbf_id": index + 100, "name": f"卡牌{index}", "cost": index % 8, "attack": 3, "health": 3, "rarity": "COMMON", "collectible": True} for index in range(40)]
    result = build_deck(cards, 7, collection=[card["dbf_id"] for card in cards[1:]])
    assert len(result.deck.cards) == 30
    assert len(result.deck.heroes) == 1
    assert result.deckstring
    assert result.substitutions


def test_context_assembler_and_four_dag_modes_are_cpu_safe():
    store = KnowledgeStore()
    store.seed_defaults()
    state = GameState(hand=[Card("A", "测试牌", 1, 2, 2)])
    context = ContextAssembler(store).assemble(state, deck_ids=["A"], notes="战吼")
    assert context["numeric_results"]["outs_probability"] >= 0
    assert context["overrides"]
    router = LLMRouter()
    router.register(LLMEndpoint("llama-local", "mock://local", "local", supports_thinking=True))
    results = [asyncio.run(analyze_with_dag(mode, context, router)) for mode in range(4)]
    assert [result["mode"] for result in results] == [0, 1, 2, 3]
    assert all("numeric_results" in result["context"] for result in results)


def test_post_game_review_records_personal_note_and_suspected_bug():
    store = KnowledgeStore()
    state = GameState(match_id="m1", played_cards=["A", "B"])
    result = asyncio.run(review_game_over(store, state, 0.95, "loss"))
    assert result["suspected_bug_id"] is not None
    assert store.match_history()[0]["match_id"] == "m1"
    assert store.search_notes("复盘")


def test_hand_probability_and_anti_lethal_emit_specific_risk():
    assert hand_probability(2, 30, 3) == pytest.approx(0.1931, abs=0.001)
    risk = anti_lethal(GameState(hero_health=8, opponent_board=[Card("X", "对手随从", attack=6)]))
    assert risk["level"] == "red"
    assert risk["lethal_combinations"]


def test_aoe_reduces_surviving_minion_health_and_single_removal_is_targeted():
    state = GameState(mana=2, hand=[Card("aoe", "清场", cost=2, effects={"aoe"}, damage=2)], opponent_board=[Card("small", "小怪", health=2), Card("large", "大怪", attack=3, health=5)])
    after_aoe = apply_action(state, Action("play", "aoe"))
    assert [(card.card_id, card.health) for card in after_aoe.opponent_board] == [("large", 3)]
    removal_state = GameState(mana=1, hand=[Card("kill", "刺杀", cost=1, effects={"single_removal"})], opponent_board=[Card("first", "甲", health=4), Card("second", "乙", health=4)])
    after_removal = apply_action(removal_state, Action("play", "kill", "first"))
    assert [card.card_id for card in after_removal.opponent_board] == ["second"]


def test_llama_local_registration_enables_explicit_disabled_thinking(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "llama-registration.db")
    async def fake_start():
        return {"running": True, "base_url": "http://127.0.0.1:8080"}

    monkeypatch.setattr(main.llama_manager, "start", fake_start)
    with TestClient(main.app) as client:
        response = client.post("/api/llm/llama/start")
        assert response.status_code == 200
        assert main.router.endpoints["llama-local"].supports_thinking is True


def test_rest_routes_expose_knowledge_and_deck_controls(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "api.db")
    with TestClient(main.app) as client:
        assert client.get("/api/knowledge/archetypes").status_code == 200
        created = client.post("/api/knowledge/overrides", json={"title": "UI速记", "text": "测试机制", "card_ids": ["A", "B"]})
        assert created.status_code == 200
        override_id = created.json()["id"]
        assert client.post(f"/api/knowledge/overrides/{override_id}/resolve").json()["resolved"]
        assert client.get("/api/knowledge/cards", params={"q": "速记"}).status_code == 200
        valid = client.post("/api/deck/validate", json={"cards": [1] * 2 + [2] * 2 + list(range(3, 29)), "heroes": [7]})
        assert valid.json()["valid"]
        state = client.get("/api/state").json()
        assert {"hand", "board", "opponent_board", "completed_steps", "played_cards"} <= state.keys()
        routes = [(route.path, tuple(sorted(route.methods or ()))) for route in main.app.routes if hasattr(route, "methods")]
        assert sum(path == "/api/state" and "GET" in methods for path, methods in routes) == 1
        assert client.get("/api/arena/tiers").status_code == 200
        assert client.get("/api/arena/fuzzy", params={"q": "测试"}).status_code == 200
        assert client.post("/api/arena/identify", json={"image": {}}).status_code == 422
        assert client.get("/api/mode/status").status_code == 200


def test_match_history_and_strategy_weight_routes(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "strategy.db")
    with TestClient(main.app) as client:
        tuned = client.post("/api/strategy/weights/节奏/tune", json={"weights": {"safety": 1.2}}).json()
        for field in ("deck_size", "opponent_deck_size"):
            assert client.post("/api/matches/m1/review", json={"state": {field: None}}).status_code == 422
        assert client.post("/api/matches/m1/review", json={"result": "win"}).status_code == 200
        assert client.get("/api/matches").json()["matches"][0]["match_id"] == "m1"
        assert client.get("/api/strategy/weights").json()["weights"]["节奏"]["safety"] == 1.2
        assert client.get("/api/strategy/weights", params={"strategy": "节奏"}).json()["weights"]["safety"] == 1.2
        learned = client.post("/api/strategy/weights/快攻/learn", json={"base": {"face_damage": 1.0, "safety": 1.0}})
        assert learned.status_code == 200
        restored = client.post(f"/api/strategy/weights/节奏/restore/{tuned['version']}")
        assert restored.status_code == 200
        assert client.get("/api/strategy/weights/节奏").status_code == 404


def test_deck_builder_filters_hero_and_cross_class_cards(monkeypatch, tmp_path):
    from app import main

    database = tmp_path / "deck-filter.db"
    seed = KnowledgeStore(database)
    seed.import_cards([
        {"id": "HERO_01", "name": "战士英雄", "dbfId": 7, "cardClass": "WARRIOR", "type": "HERO", "collectible": True},
        {"id": "MAGE_CARD", "name": "法师牌", "dbfId": 101, "cardClass": "MAGE", "type": "SPELL", "collectible": True},
        {"id": "HERO_SKIN", "name": "英雄皮肤", "dbfId": 102, "cardClass": "WARRIOR", "type": "HERO", "collectible": True},
        *[{"id": f"W{index}", "name": f"战士牌{index}", "dbfId": 200 + index, "cardClass": "WARRIOR", "type": "MINION", "collectible": True, "attack": 2, "health": 2} for index in range(15)],
        *[{"id": f"N{index}", "name": f"中立牌{index}", "dbfId": 300 + index, "cardClass": "NEUTRAL", "type": "MINION", "collectible": True, "attack": 2, "health": 2} for index in range(15)],
    ])
    seed.connection.close()
    monkeypatch.setattr(main, "DATABASE_PATH", database)
    with TestClient(main.app) as client:
        response = client.post("/api/deck/build", json={"hero_id": 7})
        assert response.status_code == 200
        cards = set(response.json()["cards"])
        assert 101 not in cards and 102 not in cards
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "analysis.db")
    with TestClient(main.app) as client:
        response = client.post("/api/llm/analysis/mode", json={"mode": 0, "state": {"turn": 3, "mana": 3}})
        assert response.status_code == 200
        assert response.json()["mode"] == 0
        assert "numeric_results" in response.json()["context"]
