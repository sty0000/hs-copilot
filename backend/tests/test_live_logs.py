"""Synthetic GameState lines only. Never inspect installed game sessions."""
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import main
from app.deck import DeckCodec
from app.game import StreamingStateAdapter
from app.knowledge import KnowledgeStore
from app.game.replay_diff import parse_powerlog
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs, STALE_AFTER_SECONDS
from app.routes_phase3a import state_snapshot


def record(body, method="DebugPrintPower"):
    return f"D 01:02:03.0000000 GameState.{method}() - {body}\n"


def entity(eid, cid, **tags):
    return [record(f"FULL_ENTITY - Creating ID={eid} CardID={cid}"),
            *(record(f"    tag={tag} value={value}") for tag, value in tags.items())]


def opening():
    return [record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=3"),
            record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
            record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
            record("    tag=RESOURCES value=5"), record("    tag=RESOURCES_USED value=2"),
            *entity(4, "ENEMY_HIDDEN", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
            *entity(5, "SECRET_DECK", ZONE="DECK", CONTROLLER=1),
            *entity(6, "OWN", ZONE="HAND", CARDTYPE="MINION", CONTROLLER=2, COST=0, ATK=0, HEALTH=4)]


def local_action():
    return [record("id=1", "DebugPrintOptions"), record("option 1 type=POWER mainEntity=6", "DebugPrintOptions")]


def test_real_hslog_stream_projects_only_confirmed_public_entities():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    for line in opening():
        adapter.apply(line)
    assert adapter.state.hand == []  # First controller does not establish our identity.
    for line in local_action():
        adapter.apply(line)
    own, = adapter.state.hand
    assert (own.card_id, own.cost, own.attack, own.health) == ("OWN", 0, 0, 4)
    assert (adapter.state.turn, adapter.state.mana) == (3, 3)
    for line in entity(7, "WALL", ZONE="PLAY", ATK=3, CONTROLLER=1, CARDTYPE="MINION", HEALTH=6, TAUNT=1):
        adapter.apply(line)
    wall, = adapter.state.opponent_board
    assert (wall.attack, wall.health, wall.taunt) == (3, 6, True)
    adapter.apply(record("TAG_CHANGE Entity=7 tag=DAMAGE value=2"))
    adapter.apply(record("TAG_CHANGE Entity=7 tag=ATK value=9").replace("GameState.", "PowerTaskList."))
    assert (wall.attack, wall.health) == (3, 4)
    public = json.dumps(state_snapshot(adapter, modes))
    assert "ENEMY_HIDDEN" not in public and "SECRET_DECK" not in public
    assert not adapter.parse_error


def test_visible_instances_follow_confirmed_positions_and_control_only():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(),
                 *entity(7, "SAME", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION",
                         HEALTH=3, EXHAUSTED=1, ZONE_POSITION=2),
                 *entity(8, "SAME", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION", HEALTH=1)]:
        adapter.apply(line)
    board = adapter.state.opponent_board
    assert not any(card.position_known for card in board)
    adapter.apply(record("TAG_CHANGE Entity=8 tag=ZONE_POSITION value=2"))
    assert not any(card.position_known for card in board)
    adapter.apply(record("TAG_CHANGE Entity=8 tag=ZONE_POSITION value=1"))
    assert all(card.position_known for card in board)
    assert [(c.instance_id, c.health, c.can_attack) for c in board] == [("8", 1, True), ("7", 3, False)]
    adapter.apply(record("TAG_CHANGE Entity=8 tag=CONTROLLER value=2"))
    assert [c.instance_id for c in board] == ["7"]
    assert not board[0].position_known
    assert [c.instance_id for c in adapter.state.board] == ["8"]
    assert not adapter.state.board[0].position_known
    adapter.apply(record("TAG_CHANGE Entity=8 tag=ZONE value=HAND"))
    assert not adapter.state.board
    assert [c.instance_id for c in adapter.state.hand] == ["6", "8"]
    adapter.apply(record("TAG_CHANGE Entity=6 tag=ZONE_POSITION value=2"))
    adapter.apply(record("TAG_CHANGE Entity=8 tag=ZONE_POSITION value=1"))
    assert [c.instance_id for c in adapter.state.hand] == ["8", "6"]
    adapter.apply(record("TAG_CHANGE Entity=8 tag=CONTROLLER value=1"))
    assert [c.instance_id for c in adapter.state.hand] == ["6"]
    assert adapter.instances.cards[8].card_id is None
    assert not adapter.parse_error


def test_compact_same_name_instances_follow_the_selected_copy_back_to_hand():
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW entity_id=10 card_id=A cost=3 card_type=MINION")
    adapter.apply("DRAW entity_id=11 card_id=A cost=1 card_type=MINION")
    assert [(c.instance_id, c.cost) for c in adapter.state.hand] == [("10", 3), ("11", 1)]
    adapter.apply("PLAY_CARD entity_id=11 card_id=A")
    assert [c.instance_id for c in adapter.state.hand] == ["10"]
    assert [c.instance_id for c in adapter.state.board] == ["11"]
    adapter.apply("BOUNCE entity_id=11 card_id=A cost=0")
    assert not adapter.state.board
    assert [(c.instance_id, c.cost) for c in adapter.state.hand] == [("10", 3), ("11", 0)]
    adapter.apply("PLAY_CARD entity_id=11 card_id=A player=opponent card_type=MINION")
    assert [c.instance_id for c in adapter.state.opponent_board] == ["11"]
    adapter.apply("BOUNCE entity_id=11 player=opponent card_id=PRIVATE")
    assert not adapter.state.opponent_board
    assert [c.instance_id for c in adapter.state.hand] == ["10"]
    assert "PRIVATE" not in str(adapter.events)


@pytest.mark.parametrize("move_first", [False, True])
def test_control_change_does_not_reveal_a_cached_hidden_card(move_first):
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action()]:
        adapter.apply(line)
    if move_first:
        adapter.apply(record("TAG_CHANGE Entity=4 tag=ZONE value=PLAY"))
    adapter.apply(record("TAG_CHANGE Entity=4 tag=CONTROLLER value=2"))
    assert [c.instance_id for c in adapter.state.hand] == ["6"]
    assert "ENEMY_HIDDEN" not in json.dumps(state_snapshot(adapter, LogModeAdapter()))
    adapter.apply(record("SHOW_ENTITY - Updating Entity=4 CardID=REVEALED"))
    assert [(c.instance_id, c.card_id) for c in adapter.state.hand + adapter.state.board] == [
        ("6", "OWN"), ("4", "REVEALED"),
    ]


def test_compact_play_without_identity_cannot_pick_between_different_costs():
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW entity_id=10 card_id=A cost=3")
    adapter.apply("DRAW entity_id=11 card_id=A cost=1")
    adapter.apply("PLAY_CARD card_id=A")
    assert adapter.parse_error and adapter.action_player == "unknown"
    assert [c.instance_id for c in adapter.state.hand] == ["10", "11"]


def test_unobserved_generated_play_does_not_consume_same_name_deck_copy():
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW entity_id=10 card_id=A")
    adapter.apply("PLAY_CARD card_id=A generated=1 card_type=MINION")
    assert [c.instance_id for c in adapter.state.hand] == ["10"]
    assert adapter.instances.cards[10].zone == "HAND"
    assert adapter.state.board[0].instance_id != "10"


def test_legacy_offline_hand_rejects_non_equivalent_copies():
    from app.game import Card

    adapter = StreamingStateAdapter()
    adapter.state.hand = [Card("A", "A", cost=1), Card("A", "A", cost=2)]
    adapter.apply("PLAY_CARD card_id=A")
    assert adapter.parse_error and not adapter.state.own_played_cards
    assert [c.cost for c in adapter.state.hand] == [1, 2]


def test_compact_position_requires_explicit_consistent_evidence():
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW entity_id=10 card_id=A zone_position=2")
    assert not adapter.state.hand[0].position_known
    adapter.apply("DRAW entity_id=11 card_id=A zone_position=1")
    assert [c.instance_id for c in adapter.state.hand] == ["11", "10"]
    assert all(c.position_known for c in adapter.state.hand)
    adapter.apply("PLAY_CARD entity_id=11 card_id=A card_type=MINION")
    assert not adapter.state.board[0].position_known
    adapter.apply("BOUNCE entity_id=11 card_id=A")
    assert all(not c.position_known for c in adapter.state.hand)


def test_hidden_hand_age_survives_late_perspective_confirmation():
    adapter = StreamingStateAdapter()
    for line in [*opening(), record("TAG_CHANGE Entity=1 tag=TURN value=5"), *local_action()]:
        adapter.apply(line)
    assert adapter.counters.snapshot(adapter)["held_cards"] == [{"turns": 2, "source": "unknown"}]


def test_disabled_hero_power_never_binds_or_invalidates_the_player():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *entity(12, "POWER", CONTROLLER=1, CARDTYPE="HERO_POWER", ZONE="PLAY"),
                 record("id=1", "DebugPrintOptions")]:
        adapter.apply(line)
    disabled = record("option 1 type=POWER mainEntity=12 error=REQ_YOUR_TURN errorParam=", "DebugPrintOptions")
    adapter.apply(disabled)
    assert adapter.awaiting_player and not adapter.state.hand
    adapter.apply(record("option 2 type=POWER mainEntity=6 error=NONE errorParam=", "DebugPrintOptions"))
    adapter.apply(disabled)
    assert not adapter.awaiting_player and not adapter.parse_error
    assert [card.card_id for card in adapter.state.hand] == ["OWN"]
    adapter.apply(record("BLOCK_START BlockType=PLAY Entity=12 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"))
    adapter.apply(record("BLOCK_END"))
    assert not adapter.state.played_cards


def test_player_reference_updates_resources_and_only_game_turn_sets_clock():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action()]:
        adapter.apply(line)
    manager = adapter._hslog_parser._parsing_state.manager
    manager.create_or_update_player(name="FixturePlayer", entity_id=3, player_id=2)
    for key, value in [("TURN", 1), ("TEMP_RESOURCES", 2), ("OVERLOAD_LOCKED", 1), ("RESOURCES_USED", 3)]:
        adapter.apply(record(f"TAG_CHANGE Entity=FixturePlayer tag={key} value={value}"))
    assert not adapter.parse_error
    assert adapter.state.turn == 3 and adapter.state.mana == 3
    adapter.apply(record("TAG_CHANGE Entity=FixturePlayer tag=RESOURCES_USED value=4"))
    assert adapter.state.mana == 2
    adapter.apply(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=1"))
    assert adapter.state.current_player == "opponent"
    adapter.apply(record("TAG_CHANGE Entity=FixturePlayer tag=CURRENT_PLAYER value=1"))
    assert adapter.action_player == "unknown"  # Two active flags during handoff.
    adapter.apply(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=0"))
    assert adapter.state.current_player == "me"


def test_turn_evidence_is_independent_of_perspective_and_lapses_on_handoff():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action()]:
        adapter.apply(line)
    assert not adapter.awaiting_player and adapter.action_player == "unknown"
    adapter.apply(record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=1"))
    assert adapter.action_player == "me"
    revision = adapter.state_revision
    adapter.apply(record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=0"))
    assert adapter.action_player == "unknown" and adapter.state_revision > revision
    adapter.apply(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=1"))
    assert adapter.action_player == "opponent"
    adapter.apply(record("CREATE_GAME"))
    assert adapter.action_player == "unknown"


def test_turn_and_player_changes_across_polls_do_not_reuse_old_evidence():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(), record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=1")]:
        adapter.apply(line)
    assert adapter.action_player == "me"
    adapter.apply(record("TAG_CHANGE Entity=1 tag=TURN value=4"))
    adapter.apply(record("TAG_CHANGE Entity=3 tag=RESOURCES value=6"))
    assert adapter.action_player == "unknown"
    adapter.apply(record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=0"))
    adapter.apply(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=1"))
    assert adapter.action_player == "opponent"
    adapter.apply("TURN_START turn=5 player=me")
    assert adapter.action_player == "opponent"
    # The flags can also precede the global turn marker.
    adapter.apply(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=0"))
    adapter.apply(record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=1"))
    adapter.apply(record("TAG_CHANGE Entity=1 tag=TURN value=5"))
    assert adapter.action_player == "me"
    adapter.apply(record("TAG_CHANGE Entity=1 tag=TURN value=6"))
    assert adapter.action_player == "unknown"


def test_simplified_turn_requires_explicit_player_and_cannot_survive_new_game():
    adapter = StreamingStateAdapter()
    assert adapter.action_player == "unknown"
    adapter.apply("TURN_START turn=3 player=me")
    assert adapter.action_player == "me"
    adapter.apply("TURN_START turn=4")
    assert adapter.action_player == "unknown"
    adapter.apply("TURN_START turn=5 player=opponent")
    assert adapter.action_player == "opponent"
    adapter.apply("GAME_START match_id=other")
    assert adapter.action_player == "unknown"


def test_reconnect_counts_actual_slots_even_when_earlier_draws_are_missing():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *entity(15, "", CONTROLLER=2, ZONE="DECK"),
                 *entity(16, "", CONTROLLER=2, ZONE="DECK"), *local_action()]:
        adapter.apply(line)
    adapter.sync_deck_size(["OWN"] * 30)
    assert adapter.state.deck_size == 2
    adapter.apply(record("TAG_CHANGE Entity=15 tag=ZONE value=HAND"))
    assert adapter.state.deck_size == 1
    modes = LogModeAdapter()
    modes.state.decks.card_ids = ["OWN"] * 30
    assert not state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]


def test_real_hslog_tracks_deck_transitions_and_late_creator_tags():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.state.decks.card_ids = ["OWN", "A", "A", "B"]
    # The declared four-card list alone cannot prove the current size after a reconnect.
    for line in [*opening(), *entity(7, "", CONTROLLER=2, ZONE="DECK"),
                 *entity(8, "", CONTROLLER=2, ZONE="DECK"),
                 *entity(9, "", CONTROLLER=2, ZONE="DECK"), *local_action(),
                 record("SHOW_ENTITY - Updating Entity=9 CardID=A"),
                 record("    tag=ZONE value=HAND"), record("    tag=CONTROLLER value=2"),
                 *entity(10, "A", ZONE="HAND", CONTROLLER=2, CREATOR=6)]:
        adapter.apply(line)
    adapter.sync_deck_size(modes.state.decks.card_ids)
    assert not adapter.parse_error and adapter.state.deck_size == 2
    assert adapter.instances.cards[10].origin == "generated"
    for zone, size in [("PLAY", 2), ("HAND", 2), ("DECK", 3), ("DECK", 3), ("HAND", 2)]:
        adapter.apply(record(f"TAG_CHANGE Entity=9 tag=ZONE value={zone}"))
        deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
        assert deck["exact"] and deck["deck_size"] == size
        assert deck["cards"][0]["remaining"] == size - 1


def test_play_reveal_is_counted_once_and_agrees_with_replay():
    lines = [*opening(), *local_action(), *entity(8, "", CONTROLLER=1, ZONE="HAND"),
             record("BLOCK_START BlockType=PLAY Entity=8 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
             record("SHOW_ENTITY - Updating Entity=8 CardID=REVEALED"),
             record("    tag=CONTROLLER value=1"), record("    tag=CARDTYPE value=MINION"),
             record("    tag=ZONE value=PLAY"), record("    tag=HEALTH value=5"), record("BLOCK_END")]
    adapter = StreamingStateAdapter()
    for line in lines:
        adapter.apply(line)
    replay = parse_powerlog(lines)
    assert not replay.errors
    checkpoint, = replay.checkpoints
    assert adapter.state.opponent_played_cards == [checkpoint.post.entities[8].card_id] == ["REVEALED"]
    assert adapter.state.opponent_board[0].health == 5
    assert not adapter.state.own_played_cards


@pytest.mark.parametrize("slots,locked,nested,excluded", [
    (1, 0, False, ["spell"]), (1, 1, False, []), (2, 0, False, []), (1, 0, True, []),
])
def test_only_unambiguous_play_can_eliminate_a_secret_trigger(slots, locked, nested, excluded):
    adapter = StreamingStateAdapter()
    lines = [*opening(), *local_action(), record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=1"),
             record("TAG_CHANGE Entity=2 tag=FATIGUE value=3"),
             *entity(8, "NEVER_REVEAL", CONTROLLER=1, ZONE="SECRET", SECRET_LOCKED=locked),
             *entity(9, "OWN_SPELL", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL")]
    if slots > 1:
        lines += entity(10, "", CONTROLLER=1, ZONE="SECRET")
    lines += [record("BLOCK_START BlockType=PLAY Entity=9 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
              record("TAG_CHANGE Entity=9 tag=ZONE value=GRAVEYARD"), record("BLOCK_END")]
    if nested:
        lines[-1:-1] = [record("BLOCK_START BlockType=TRIGGER Entity=6 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
                        record("BLOCK_END")]
    for line in lines:
        adapter.apply(line)
    assert not adapter.parse_error
    data = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert data["fatigue"] == [0, 3] and len(data["secret_slots"]) == slots
    assert data["secret_slots"][0]["excluded"] == excluded
    assert "NEVER_REVEAL" not in json.dumps(data)
    adapter.apply(record("TAG_CHANGE Entity=8 tag=ZONE value=GRAVEYARD"))
    assert len(adapter.counters.secrets) == slots - 1


def test_spectator_and_conflicting_action_sources_do_not_expose_a_hand():
    adapter = StreamingStateAdapter()
    adapter.apply("D 01:02:03.0000000 ================== Start Spectator Game")
    for line in opening() + local_action():
        adapter.apply(line)
    assert adapter.awaiting_player and not adapter.state.hand
    adapter.apply("D 01:02:04.0000000 ================== End Spectator Game")
    for line in opening() + local_action():
        adapter.apply(line)
    assert [card.card_id for card in adapter.state.hand] == ["OWN"]
    adapter.apply(record("option 2 type=POWER mainEntity=4", "DebugPrintOptions"))
    assert adapter.parse_error and not adapter.state.hand


@pytest.mark.parametrize("start", [{"type": "GAME_START", "match_id": "same"},
                                   {"event": "MATCH_START"}, "CREATE_GAME matchId=new", record("CREATE_GAME")])
def test_every_start_clears_previous_game_even_with_missing_or_reused_id(start):
    adapter = StreamingStateAdapter()
    adapter.apply({"type": "GAME_START", "match_id": "same"})
    adapter.apply("PLAY_CARD card_id=OLD")
    adapter.apply("GAME_OVER")
    adapter.last_gated_summary = {"match_id": "same", "candidate_coverage": "exact"}
    adapter.apply(start)
    assert adapter.last_gated_summary is None and not adapter.completed_steps
    assert not adapter.state.played_cards and not adapter.state.game_over
    assert "OLD" not in str(adapter.events)


@pytest.fixture
def power(tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    return session / "Power.log"


@pytest.fixture
def poll_deck(power):
    power.write_bytes(b"GAME_START match_id=listing\n")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())

    async def append_and_poll(*lines):
        if lines:
            with power.with_name("Decks.log").open("a", encoding="utf-8") as handle:
                handle.writelines(f"{line}\n" for line in lines)
        await logs.poll()
        return state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]

    return append_and_poll


def assert_no_odds(report):
    assert not report["exact"]
    assert all(row["next_draw"] is None and row["within_draws"] is None for row in report["cards"])


@pytest.mark.asyncio
async def test_declared_forty_card_list_waits_through_idle_poll_and_rejects_overflow(poll_deck):
    cards = [f"CardID=C{i}" for i in range(40)]
    prefix = await poll_deck("selectedDeckId=abc DeckSize=40", *cards[:30])
    assert prefix["deck_size"] == 40
    assert_no_odds(prefix)
    assert_no_odds(await poll_deck())
    report = await poll_deck(*cards[30:])
    assert report["exact"] and report["deck_size"] == len(report["cards"]) == 40
    assert all(row["next_draw"] == pytest.approx(1 / 40) for row in report["cards"])
    assert_no_odds(await poll_deck("CardID=EXTRA"))


@pytest.mark.asyncio
async def test_end_marker_cannot_override_declared_size(poll_deck):
    cards = [f"CardID=C{i}" for i in range(30)]
    assert_no_odds(await poll_deck("selectedDeckId=abc DeckSize=40", *cards, "EndDeck"))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_line", ["CardID=", "CardID=bad-id", "CardID=X CardID=Y"])
async def test_invalid_card_record_cannot_be_skipped_to_certify_a_prefix(poll_deck, bad_line):
    cards = [f"CardID=C{i}" for i in range(30)]
    assert_no_odds(await poll_deck("selectedDeckId=abc DeckSize=30", bad_line, *cards[:29]))
    assert_no_odds(await poll_deck(cards[29], "EndDeck"))


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [29, 30, 31, 40, 41])
async def test_new_undeclared_list_requires_end_marker_and_valid_size(poll_deck, size):
    previous = await poll_deck("selectedDeckId=abc DeckSize=30", *(f"CardID=P{i}" for i in range(30)))
    assert previous["exact"] and previous["deck_size"] == 30
    assert_no_odds(await poll_deck("selectedDeckId=xyz", *(f"CardID=C{i}" for i in range(size))))
    report = await poll_deck("EndDeck")
    if size in {30, 40}:
        assert report["exact"] and report["deck_size"] == size
        assert {row["card_id"] for row in report["cards"]} == {f"C{i}" for i in range(size)}
    else:
        assert_no_odds(report)


@pytest.mark.asyncio
async def test_only_queued_deck_code_is_resolved_against_isolated_public_catalog(power):
    code = DeckCodec.encode(list(range(1, 31)), [42])
    listing = ["### demo", "# Deck ID: 17", code]
    queue = ["Finding Game With Deck:", *listing]
    unrelated = ["Finished Editing Deck:", "### other", "# Deck ID: 21", "AAEinvalid"]
    decks = power.with_name("Decks.log")
    decks.write_text("".join(f"D 01:02:03.0000000 {s}\n" for s in [*listing, *queue, *unrelated]), encoding="utf-8")
    power.write_bytes(b"GAME_START match_id=deck\nDRAW entity_id=10 card_id=OWN_1\n")
    db = KnowledgeStore(":memory:")
    try:
        db.import_cards([{"id": f"OWN_{i}", "dbfId": i} for i in range(1, 31)])
        logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(), db.resolve_deck_ids)
        await logs.poll()
        assert logs.modes.state.decks.ranked_deck_id == "17"
        report = state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]
        assert report["exact"] and report["deck_size"] == len(report["cards"]) == 29
        assert all(c["card_id"] != "OWN_1" for c in report["cards"])
        assert db.resolve_deck_ids([1, 9999]) == []
        db.import_cards([{"id": "SECOND", "dbfId": 1}])
        assert db.resolve_deck_ids([1]) == []
        with decks.open("a", encoding="utf-8") as handle:
            handle.write("Finding Game With Deck:\n### new\n# Deck ID: 19\nAAEbad\n")
        await logs.poll()
        assert not logs.modes.state.decks.card_ids and not logs.modes.state.decks.complete
    finally:
        db.connection.close()


@pytest.mark.asyncio
async def test_queue_before_power_preserves_unmapped_size_until_catalog_arrives(power):
    code = DeckCodec.encode(list(range(1, 41)), [42])
    decks = power.with_name("Decks.log")
    decks.write_text(f"Finding Game With Deck:\n### new\n# Deck ID: 19\n{code}\n", encoding="utf8")
    catalog = {}
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: [catalog[i] for i in ids] if catalog else [])
    await logs.poll()
    assert logs.adapter.deck_unavailable
    assert logs.adapter.state.deck_size == 40 and not logs.adapter._loaded_ids
    power.write_bytes(b"GAME_START match_id=test\nDRAW entity_id=10 card_id=C1\n")
    await logs.poll()
    assert logs.adapter.state.deck_size == 39 and not logs.adapter._loaded_ids
    assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
    catalog.update({i: f"C{i}" for i in range(1, 41)})
    logs.refresh_deck()
    assert state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]["exact"]
    assert len(logs.adapter._loaded_ids) == 40


@pytest.mark.asyncio
async def test_deck_disappearance_reconnect_and_rewrite_clear_earlier_cards(power):
    power.write_bytes(b"GAME_START match_id=x\n")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    deck = power.with_name("Decks.log")
    first = b"selectedDeckId=one DeckSize=30\n" + b"CardID=C\n" * 30
    deck.write_bytes(first)
    await logs.poll()
    assert logs.adapter._loaded_ids == ("C",) * 30
    deck.rename(power.with_name("Decks.old"))
    await logs.poll()
    assert not logs.adapter._loaded_ids and logs.adapter.state.ranked_deck_id is None
    deck.write_bytes(first.replace(b"=C", b"=D"))
    await logs.poll()
    assert logs.adapter._loaded_ids == ("D",) * 30
    deck.write_bytes(first.replace(b"=C", b"=E"))
    await logs.poll()
    assert logs.adapter._loaded_ids == ("E",) * 30
    deck.write_bytes(b"selectedDeckId=two DeckSize=40\n")
    await logs.poll()
    assert not logs.adapter._loaded_ids and logs.adapter.state.deck_size == 40
    assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate", [False, True])
@pytest.mark.parametrize("same_poll", [False, True])
async def test_reselected_json_deck_can_repeat_id_between_games(power, rotate, same_poll):
    decks = power.with_name("Decks.log")
    first = b'{"deckId":"repeat","cards":[{"id":"C","count":30}]}\n'
    decks.write_bytes(first)
    power.write_bytes(b"GAME_START match_id=one\n")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    await logs.poll()
    with power.open("ab") as handle:
        handle.write(b"GAME_OVER\n")
    if not same_poll:
        await logs.poll()
    with decks.open("ab") as handle:
        handle.write(first.replace(b'"C"', b'"D"'))
    await logs.poll()
    with power.open("wb" if rotate else "ab") as handle:
        handle.write(b"GAME_START match_id=two\nDRAW entity_id=8 card_id=D\n")
    await logs.poll()
    report = state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]
    assert report["exact"] and report["deck_size"] == 29
    assert logs.adapter._loaded_ids == ("D",) * 30


@pytest.mark.asyncio
async def test_next_queue_survives_power_rotation_after_game_end(power):
    power.write_bytes(b"GAME_START match_id=a\n")
    decks = power.with_name("Decks.log")
    decks.write_bytes(b"selectedDeckId=one DeckSize=30\n" + b"CardID=C\n" * 30)
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    await logs.poll()
    with power.open("ab") as handle:
        handle.write(b"GAME_OVER\n")
    await logs.poll()
    with decks.open("ab") as handle:
        handle.write(b"selectedDeckId=two DeckSize=40\n" + b"CardID=D\n" * 40)
    await logs.poll()
    assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
    power.write_bytes(b"GAME_START match_id=b\nDRAW card_id=D entity_id=2\n")
    await logs.poll()
    report = state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]
    assert report["exact"] and report["deck_size"] == 39
    assert logs.adapter._loaded_ids == ("D",) * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "split", "after_end", "late", "cards_only"])
async def test_two_games_cannot_share_an_untimed_deck_selection(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    decks = power.with_name("Decks.log")
    first = b"selectedDeckId=old DeckSize=30\n" + b"CardID=C\n" * 30
    if delivery == "cards_only":
        first = b'{"cards":[{"id":"C","count":30}]}\n'
    power.write_bytes(b"GAME_START match_id=one\nGAME_OVER\n")
    if delivery in {"after_end", "late"}:
        await logs.poll()
    if delivery != "late":
        decks.write_bytes(first)
    if delivery in {"split", "after_end"}:
        await logs.poll()
    with power.open("ab") as handle:
        handle.write(b"GAME_START match_id=two\nDRAW entity_id=8 card_id=C\n")
    await logs.poll()
    if delivery == "late":
        decks.write_bytes(first)
        await logs.poll()
    snapshot = state_snapshot(logs.adapter, logs.modes)
    assert snapshot["ranked_deck_id"] is None
    deck = snapshot["live_tracker"]["remaining_deck"]
    assert not deck["cards"]
    assert_no_odds(deck)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["appended", "appended_rotate", "reopened", "reopened_late"])
async def test_two_games_distinguish_new_queue_from_reopened_file(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    decks = power.with_name("Decks.log")
    first = b"selectedDeckId=old DeckSize=30\n" + b"CardID=C\n" * 30
    decks.write_bytes(first)
    power.write_bytes(b"GAME_START match_id=one\nGAME_OVER\n")
    await logs.poll()
    if delivery == "reopened":
        decks.rename(power.with_name("Decks.old"))
        await logs.poll()
        decks.write_bytes(first)
        await logs.poll()
    elif delivery.startswith("appended"):
        with decks.open("ab") as handle:
            handle.write(first.replace(b"old", b"new"))
    with power.open("wb" if delivery == "appended_rotate" else "ab") as handle:
        handle.write(b"GAME_START match_id=two\nDRAW entity_id=8 card_id=C\n")
    await logs.poll()
    if delivery == "reopened_late":
        decks.rename(power.with_name("Decks.old"))
        await logs.poll()
        decks.write_bytes(first)
        await logs.poll()
    snapshot = state_snapshot(logs.adapter, logs.modes)
    deck = snapshot["live_tracker"]["remaining_deck"]
    if delivery.startswith("appended"):
        assert snapshot["ranked_deck_id"] == "new" and deck["exact"]
    else:
        assert snapshot["ranked_deck_id"] is None
        assert_no_odds(deck)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", [
    "batch", "late", "split_code", "after_end", "before_start", "rotate", "rotate_batch", "empty_rotation",
])
@pytest.mark.parametrize("selection", [None, "01:03:00", "01:04:00", "01:05:00", "01:06:01"])
async def test_two_games_require_a_queue_between_end_and_start(power, delivery, selection):
    # Both decks have the same visible opening card and the same number of slots.
    game = "".join(opening() + [line for i in range(7, 36) for line in entity(i, "", CONTROLLER=2, ZONE="DECK")]
                   + local_action())
    end = record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE").replace("01:02:03", "01:04:00")
    second = game.replace("01:02:03", "01:06:00")
    split = delivery in {"after_end", "before_start", "rotate", "rotate_batch", "empty_rotation"}
    power.write_text(game + end + ("" if split else second), encoding="utf8")
    decks = power.with_name("Decks.log")

    def queue(at, deck_id, last):
        code = DeckCodec.encode([*range(1, 30), last], [42])
        lines = ["Finding Game With Deck:", "### demo", f"# Deck ID: {deck_id}", code]
        return "".join(f"D {at}.0000000 {line}\n" for line in lines)

    def resolve(ids):
        return ["OWN" if i == 1 else f"C{i}" for i in ids]

    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(), resolve)
    if delivery == "empty_rotation":
        # A finished game with a previous queue window, followed by a poll
        # between truncation and CREATE_GAME. Decks.log can lead Power.log.
        earlier = game.replace("01:02:03", "00:45:00") + end.replace("01:04:00", "00:55:00")
        power.write_text(earlier + game + end, encoding="utf8")
        await logs.poll()
        power.write_bytes(b"")
        await logs.poll()
        assert logs.watcher.power_reset
    if delivery in {"late", "after_end", "rotate"}:
        await logs.poll()
    history = queue("01:01:00", 17, 30)
    if selection:
        history += queue(selection, 18, 31)
    if delivery == "split_code":
        decks.write_text(history[:-6], encoding="utf8")
        await logs.poll()
        assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
        with decks.open("a", encoding="utf8") as handle:
            handle.write(history[-6:])
    else:
        decks.write_text(history, encoding="utf8")
    await logs.poll()
    if split:
        if delivery == "empty_rotation":
            assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
        with power.open("w" if delivery.startswith("rotate") else "a", encoding="utf8") as handle:
            handle.write(second)
        await logs.poll()
    assert await logs.poll() == 0
    snapshot = state_snapshot(logs.adapter, logs.modes)
    tracker = snapshot["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] == 29
    deck = tracker["remaining_deck"]
    if selection == "01:05:00":
        assert snapshot["ranked_deck_id"] == "18"
        assert deck["exact"] and {row["card_id"] for row in deck["cards"]} == set(resolve([*range(2, 30), 31]))
    else:
        assert snapshot["ranked_deck_id"] is None
        assert not deck["cards"] and not tracker["draw_odds"]
        assert_no_odds(deck)


def queued_deck(at, last):
    code = DeckCodec.encode([*range(1, 30), last], [42])
    rows = ["Finding Game With Deck:", "### demo", f"# Deck ID: {last}", code]
    return [f"D {at}.0000000 {row}\n" for row in rows]


def append_log(path, *lines):
    with path.open("a", encoding="utf8") as handle:
        handle.writelines(lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "split_code", "late", "decks_first"])
@pytest.mark.parametrize("conflict", ["missing_code_clock", "reversed_code", "late_name", "late_id", "valid"])
async def test_native_queue_clock_guards_live_odds_and_recovers(power, delivery, conflict):
    decks = power.with_name("Decks.log")
    game = "".join(opening() + [line for i in range(7, 36) for line in entity(i, "", CONTROLLER=2, ZONE="DECK")]
                   + local_action())
    end = record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: ["OWN" if i == 1 else f"C{i}" for i in ids])
    selection = queued_deck("01:05:00", 31)
    if conflict == "missing_code_clock":
        selection[-1] = selection[-1].split(" ", 2)[-1]
    elif conflict == "reversed_code":
        selection[-1] = selection[-1].replace("01:05:00", "01:03:59")
    elif conflict in {"late_name", "late_id"}:
        index = 1 if conflict == "late_name" else 2
        selection[index] = selection[index].replace("01:05:00", "01:05:01")
    else:
        selection[-1] = selection[-1].replace("01:05:00", "01:06:15")

    # Both a prior game and a cancelled selection match the new public opening.
    append_log(decks, *queued_deck("01:01:00", 30))
    append_log(power, game, end.replace("01:02:03", "01:04:00"))
    if delivery != "decks_first":
        append_log(power, game.replace("01:02:03", "01:06:00"))
    if delivery == "late":
        await logs.poll()
    append_log(decks, *queued_deck("01:04:30", 32), *selection[:-1])
    if delivery == "split_code":
        await logs.poll()
    append_log(decks, selection[-1])
    if delivery == "decks_first":
        await logs.poll()
        append_log(power, game.replace("01:02:03", "01:06:00"))

    async def check(expected):
        await logs.poll()
        state = state_snapshot(logs.adapter, logs.modes)
        tracker = state["live_tracker"]
        assert tracker["zone_counts"]["own_deck"] == 29
        deck = tracker["remaining_deck"]
        if expected is None:
            assert state["ranked_deck_id"] is None and not deck["cards"] and not tracker["draw_odds"]
            assert_no_odds(deck)
        else:
            assert state["ranked_deck_id"] == str(expected) and deck["exact"]
            assert any(row["card_id"] == f"C{expected}" and row["next_draw"] == pytest.approx(1 / 29)
                       for row in deck["cards"])

    await check(31 if conflict == "valid" else None)
    append_log(power, end.replace("01:02:03", "01:07:00"), game.replace("01:02:03", "01:09:00"))
    append_log(decks, *queued_deck("01:08:00", 33))
    await check(33)


@pytest.mark.asyncio
@pytest.mark.parametrize("split, prior", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("case", [
    "missing", "invalid", "garbled", "invalid_alone", "name_only", "id_only", "code_only", "compact", "timed",
])
async def test_native_queue_header_clock_cannot_backdate_a_future_deck(power, split, prior, case):
    decks = power.with_name("Decks.log")
    game = "".join(opening() + [line for i in range(7, 36) for line in entity(i, "", CONTROLLER=2, ZONE="DECK")]
                   + local_action())
    append_log(power, game)
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: ["OWN" if i == 1 else f"C{i}" for i in ids])
    if prior:
        append_log(decks, *queued_deck("01:00:00", 30))
        if split:
            await logs.poll()
            assert logs.adapter.state.ranked_deck_id == "30"

    timed = queued_deck("01:05:00", 31)
    bare = [row.split(" ", 2)[-1] for row in timed]
    if case == "timed":
        selection = timed
    elif case in {"missing", "invalid", "garbled", "invalid_alone"}:
        prefix = {"missing": "", "garbled": "D INVALID "}.get(case, "D 25:01:00 ")
        selection = [prefix + bare[0], *(bare if case == "invalid_alone" else timed)[1:]]
    else:
        selection = bare
        if case != "compact":
            index = {"name_only": 1, "id_only": 2, "code_only": 3}[case]
            selection[index] = timed[index]
    for index, line in enumerate(selection):
        append_log(decks, line)
        if split:
            await logs.poll()
            if case != "timed" and index < 3:
                assert logs.adapter.state.ranked_deck_id is None
                assert not logs.modes.state.decks.dbf_ids
    await logs.poll()
    snapshot = state_snapshot(logs.adapter, logs.modes)
    tracker = snapshot["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] == 29
    deck = tracker["remaining_deck"]
    # A timed future header can be staged. A broken header has no safe
    # boundary and must invalidate even an older, otherwise matching list.
    expected = "31" if case == "compact" else "30" if case == "timed" and prior else None
    assert snapshot["ranked_deck_id"] == expected
    if expected:
        assert deck["exact"] and tracker["draw_odds"]
        assert any(row["card_id"] == f"C{expected}" for row in deck["cards"])
    else:
        assert not logs.modes.state.decks.dbf_ids and logs.modes.decks.version is None
        assert not deck["cards"] and not tracker["draw_odds"]
        assert_no_odds(deck)

    end = record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")
    append_log(power, end.replace("01:02:03", "01:07:00"), game.replace("01:02:03", "01:09:00"))
    append_log(decks, *queued_deck("01:08:00", 33))
    await logs.poll()
    restored = state_snapshot(logs.adapter, logs.modes)
    assert restored["ranked_deck_id"] == "33"
    assert restored["live_tracker"]["remaining_deck"]["exact"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", [1, 2, 3])
@pytest.mark.parametrize("timed_code", [False, True])
async def test_compact_second_game_can_finish_a_split_queue_without_publishing_a_partial_id(power, cut, timed_code):
    decks = power.with_name("Decks.log")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: [f"C{i}" for i in ids])
    append_log(power, "GAME_START match_id=one\nGAME_OVER\n")
    append_log(decks, "selectedDeckId=old DeckSize=30\n", "CardID=C1\n" * 30)
    await logs.poll()

    append_log(power, "GAME_START match_id=two\nDRAW entity_id=8 card_id=C1\n")
    timed = queued_deck("01:05:00", 31)
    block = [line.split(" ", 2)[-1] for line in timed]
    if timed_code:
        block[-1] = timed[-1]
    append_log(decks, *block[:cut])
    await logs.poll()
    pending = state_snapshot(logs.adapter, logs.modes)
    assert pending["ranked_deck_id"] is None
    assert not pending["live_tracker"]["remaining_deck"]["cards"]
    assert not pending["live_tracker"]["draw_odds"]

    append_log(decks, *block[cut:])
    await logs.poll()
    state = state_snapshot(logs.adapter, logs.modes)
    deck = state["live_tracker"]["remaining_deck"]
    if timed_code:
        assert state["ranked_deck_id"] is None and not deck["cards"]
        assert_no_odds(deck)
    else:
        assert state["ranked_deck_id"] == "31" and deck["exact"]
        assert {row["card_id"] for row in deck["cards"]} == {f"C{i}" for i in [*range(2, 30), 31]}


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_bad_queue_clock_cannot_restore_an_older_untimed_deck(power, split):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: ["OWN" if i == 1 else f"C{i}" for i in ids])
    append_log(power, *opening(), *local_action())
    decks = power.with_name("Decks.log")
    old = [row.split(" ", 2)[-1] for row in queued_deck("01:00:00", 30)]
    selection = queued_deck("01:01:00", 31)
    append_log(decks, *old, *selection[:-1])
    if split:
        await logs.poll()
    append_log(decks, selection[-1].replace("01:01:00", "01:00:59"))
    await logs.poll()
    assert logs.adapter.state.ranked_deck_id is None
    assert not logs.modes.state.decks.dbf_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", [
    "during", "before_power", "batch", "header", "split_code", "no_current", "rotate", "too_soon", "tied",
    "tie_early", "tie_batch", "tie_late", "overflow", "several", "reversed_code",
])
async def test_future_queues_do_not_replace_the_active_deck_or_disappear_before_the_next_start(power, delivery):
    decks = power.with_name("Decks.log")
    game = "".join(opening() + [line for i in range(7, 36) for line in entity(i, "", CONTROLLER=2, ZONE="DECK")]
                   + local_action())
    end = record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")
    def resolve(ids):
        return ["OWN" if i == 1 else f"C{i}" for i in ids]

    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(), resolve)

    async def check(last):
        await logs.poll()
        snapshot = state_snapshot(logs.adapter, logs.modes)
        tracker = snapshot["live_tracker"]
        deck = tracker["remaining_deck"]
        assert tracker["zone_counts"]["own_deck"] == 29
        if last is None:
            assert snapshot["ranked_deck_id"] is None and not deck["cards"] and not tracker["draw_odds"]
            assert_no_odds(deck)
        else:
            assert snapshot["ranked_deck_id"] == str(last) and deck["exact"]
            assert {row["card_id"] for row in deck["cards"]} == set(resolve([*range(2, 30), last]))
            assert all(row["next_draw"] == pytest.approx(1 / 29) for row in deck["cards"])

    # Decks.log advances first, while the previous game is still live in Power.log.
    first = None if delivery == "no_current" else 30
    if first:
        append_log(decks, *queued_deck("01:01:00", first))
    if delivery not in {"before_power", "batch"}:
        append_log(power, game)
        await check(first)
    stamp = {"too_soon": "01:03:00", "tied": "01:06:00"}.get(delivery, "01:05:00")
    second = queued_deck(stamp, 31)
    if delivery == "reversed_code":
        second[-1] = second[-1].replace(stamp, "01:04:59")
    cut = {"header": 1, "split_code": 3}.get(delivery, 4)
    append_log(decks, *second[:cut])
    if delivery == "several":
        append_log(decks, *queued_deck("01:09:00", 32))
    if delivery == "before_power":
        await logs.poll()
    if delivery in {"before_power", "batch"}:
        append_log(power, game)
    await check(first)
    if delivery == "rotate":
        decks.write_bytes(b"")
        await logs.poll()
        assert logs.watcher.deck_reset
    if delivery == "overflow":
        for last in range(40, 56):
            append_log(decks, *queued_deck("01:05:30", last))
        await check(first)
    # The final selection ties the next start. Never fall back to the
    # cancelled one at 01:05, even when it has already been displayed.
    if delivery in {"tie_early", "tie_batch"}:
        append_log(decks, *queued_deck("01:06:00", 33))
        if delivery == "tie_early":
            await check(first)
    append_log(power, end.replace("01:02:03", "01:04:00"), game.replace("01:02:03", "01:06:00"))
    if delivery == "tie_late":
        await check(31)
        append_log(decks, *queued_deck("01:06:00", 33))
    if cut < 4:
        await logs.poll()
        assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
        append_log(decks, *second[cut:])
    expected = 55 if delivery == "overflow" else 31
    if delivery in {"rotate", "too_soon", "tied", "tie_early", "tie_batch", "tie_late", "reversed_code"}:
        expected = None
    await check(expected)
    if delivery != "several":
        append_log(decks, *queued_deck("01:09:00", 32))
    await check(expected)
    append_log(power, end.replace("01:02:03", "01:08:00"))
    await logs.poll()
    append_log(power, game.replace("01:02:03", "01:10:00"))
    await check(32)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["before_power", "batch", "late"])
async def test_queue_clock_rollback_cannot_certify_a_deck_from_tomorrow(power, delivery):
    decks = power.with_name("Decks.log")
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    lambda ids: ["OWN" if i == 1 else f"C{i}" for i in ids])
    game = "".join(opening() + [line for i in range(7, 36) for line in entity(i, "", CONTROLLER=2, ZONE="DECK")]
                   + local_action()).replace("01:02:03", "23:58:00")

    append_log(decks, *queued_deck("23:57:00", 30))
    if delivery == "late":
        power.write_text(game, encoding="utf8")
        await logs.poll()
        assert state_snapshot(logs.adapter, logs.modes)["ranked_deck_id"] == "30"
    append_log(decks, *queued_deck("00:01:00", 31))
    if delivery == "before_power":
        await logs.poll()
    if delivery != "late":
        power.write_text(game, encoding="utf8")
    for at in (None, "00:02:00"):
        if at:
            append_log(decks, *queued_deck(at, 32))
        await logs.poll()
        snapshot = state_snapshot(logs.adapter, logs.modes)
        tracker = snapshot["live_tracker"]
        assert snapshot["ranked_deck_id"] is None and not tracker["draw_odds"]
        assert_no_odds(tracker["remaining_deck"])
    decks.write_bytes(b"")
    await logs.poll()
    assert logs.watcher.deck_reset
    append_log(decks, *queued_deck("23:57:00", 30))
    await logs.poll()
    assert state_snapshot(logs.adapter, logs.modes)["ranked_deck_id"] == "30"


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate", [False, True])
async def test_new_power_game_cannot_reuse_previous_deck(power, rotate):
    power.write_bytes(b"GAME_START match_id=a\n")
    power.with_name("Decks.log").write_bytes(b"selectedDeckId=x DeckSize=30\n" + b"CardID=C\n" * 30)
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    await logs.poll()
    assert state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]["exact"]
    if rotate:
        power.rename(power.with_name("Power.old"))
        await logs.poll()
        assert logs.adapter.deck_unavailable
        assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])
    with power.open("ab") as handle:
        handle.write(b"GAME_START match_id=b\n")
    await logs.poll()
    assert not logs.adapter._loaded_ids and not logs.modes.state.decks.card_ids
    assert_no_odds(state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"])


@pytest.mark.asyncio
async def test_poll_serializes_split_lines_and_resets_after_rotation(power):
    adapter = StreamingStateAdapter()
    logs = LiveLogs(HearthstoneLogWatcher(), adapter, LogModeAdapter())
    await logs.poll()
    assert logs.status()["status"] == "disconnected"
    power.write_bytes("".join(opening() + local_action()).encode() + record("TAG_CHANGE Entity=6 tag=ATK value=10")[:-2].encode())
    await logs.poll()
    assert adapter.state.hand[0].attack == 0
    with power.open("ab") as handle:
        handle.write(b"0\n")
    assert sorted(await asyncio.gather(logs.poll(), logs.poll())) == [0, 1]
    assert adapter.state.hand[0].attack == 10
    power.write_bytes(b"TURN_START turn=2\n")
    await logs.poll()
    assert adapter.state.turn == 2 and not adapter.state.hand
    newer = power.parent.parent / "Hearthstone_2026_02_01_01_00_00"
    newer.mkdir()
    (newer / "Power.log").touch()
    await logs.poll()
    assert logs.status()["status"] == "waiting" and logs.last_event_at is None
    assert "wait_reason" not in logs.status()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary, expected", [
    (record("RESET_GAME"), "waiting"),
    (record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE"), "waiting"),
    ("D 01:02:04.0000000 ================== Start Spectator Game\n", "waiting"),
    (record("Player EntityID=bad"), "error"),
])
async def test_perspective_wait_does_not_outlive_an_unbound_game(power, boundary, expected):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    append_log(power, *opening())
    await logs.poll()
    assert logs.status()["wait_reason"] == "perspective"
    append_log(power, boundary)
    await logs.poll()
    assert logs.status()["status"] == expected
    assert "wait_reason" not in logs.status()


@pytest.mark.asyncio
async def test_stale_opening_does_not_report_a_perspective_wait(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    append_log(power, *opening())
    old = time.time() - STALE_AFTER_SECONDS - 10
    os.utime(power, (old, old))
    await logs.poll()
    assert logs.status()["status"] == "stale"
    assert "wait_reason" not in logs.status()


@pytest.mark.asyncio
async def test_waits_for_local_action_and_quarantines_a_bad_game_until_next_start(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    power.write_bytes("".join(opening()).encode())
    await logs.poll()
    assert logs.status()["status"] == "waiting"
    assert logs.status()["wait_reason"] == "perspective"
    assert logs.adapter.deck_unavailable and not logs.adapter.state.hand
    with power.open("ab") as handle:
        handle.write("".join(local_action()).encode())
    await logs.poll()
    assert logs.status()["status"] == "live"
    assert "wait_reason" not in logs.status()
    with power.open("ab") as handle:
        handle.write(record("Player EntityID=bad").encode())
    await logs.poll()
    assert logs.status()["status"] == "error"
    with power.open("ab") as handle:
        handle.write("".join(opening() + local_action()).encode())
    await logs.poll()
    assert logs.status()["status"] == "live" and logs.adapter.match_id == "2"


@pytest.mark.asyncio
async def test_old_power_and_unrelated_files_cannot_signal_live(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    power.write_bytes(b"TURN_START turn=3\n")
    old = time.time() - STALE_AFTER_SECONDS - 10
    os.utime(power, (old, old))
    await logs.poll()
    assert logs.status()["status"] == "stale"
    previous = logs.last_event_at
    (power.parent / "Decks.log").write_bytes(b"selectedDeckId=abc\n")
    with power.open("a") as handle:
        handle.write(record("CREATE_GAME").replace("GameState.", "PowerTaskList."))
    await logs.poll()
    assert logs.last_event_at == previous and logs.status()["status"] == "stale"
    with power.open("a") as handle:
        handle.write("TURN_START turn=4\n")
    await logs.poll()
    assert logs.status()["status"] == "live"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_completed_poll_wakes_all_sockets_even_during_a_send(power, monkeypatch, failed):
    logs = LiveLogs(HearthstoneLogWatcher(interval=60), StreamingStateAdapter(), LogModeAdapter())
    monkeypatch.setattr(main, "app", SimpleNamespace(state=SimpleNamespace(logs=logs)))
    polled, release = asyncio.Event(), asyncio.Event()

    async def poll():
        polled.set()
        if failed:
            raise OSError("synthetic")
        logs.adapter.log_health = "live"
        return 1

    async def snapshot():
        return logs.adapter.log_health

    monkeypatch.setattr(logs, "poll", poll)
    monkeypatch.setattr(main, "current_state", snapshot)

    class Socket:
        def __init__(self, slow):
            self.slow = slow
            self.frames = []

        async def accept(self):
            pass

        async def send_json(self, frame):
            self.frames.append(frame)
            if len(self.frames) > 1:
                raise main.WebSocketDisconnect()
            if self.slow:
                await release.wait()

    sockets = [Socket(False), Socket(True)]
    tasks = [asyncio.create_task(main.events(socket)) for socket in sockets]
    try:
        await asyncio.sleep(0)
        assert all(len(s.frames) == 1 for s in sockets)
        tasks.append(asyncio.create_task(logs.run()))
        await asyncio.wait_for(polled.wait(), timeout=2)
        release.set()
        # No wall-clock race against the periodic heartbeat. Both clients
        # must be runnable immediately, including the one finishing its send.
        await asyncio.sleep(0)
        assert [s.frames[1:] for s in sockets] == [["error" if failed else "live"]] * 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_socket_keeps_sending_when_background_consumer_is_stalled(power, monkeypatch):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    monkeypatch.setattr(main, "app", SimpleNamespace(state=SimpleNamespace(logs=logs)))

    async def snapshot():
        return logs.adapter.state.match_id

    monkeypatch.setattr(main, "current_state", snapshot)
    frames = []

    class Socket:
        async def accept(self):
            pass

        async def send_json(self, frame):
            frames.append(frame)
            if len(frames) > 1:
                raise main.WebSocketDisconnect()
            # No background ticks. A manual poll should reach the next heartbeat.
            power.write_bytes(b"GAME_START match_id=manual\nTURN_START turn=5\n")
            assert await logs.poll() == 2

    await asyncio.wait_for(main.events(Socket()), timeout=3)
    assert frames == [None, "manual"]


def test_lifespan_consumes_without_poll_and_stops_after_shutdown(power, monkeypatch):
    monkeypatch.setattr(main, "DATABASE_PATH", power.parent.parent / "test.db")
    monkeypatch.setattr(main, "HearthstoneLogWatcher", lambda: HearthstoneLogWatcher(interval=0.05))
    tasks = []
    run = LiveLogs.run

    async def capture_task(logs):
        tasks.append(asyncio.current_task())
        await run(logs)

    monkeypatch.setattr(LiveLogs, "run", capture_task)
    power.write_bytes(b"GAME_START match_id=one\nPLAY_CARD card_id=A\n")
    with TestClient(main.app) as client:
        with client.websocket_connect("/ws/events") as socket:
            for _ in range(5):
                snapshot = socket.receive_json()
                if snapshot["log_status"]["status"] == "live":
                    break
            assert snapshot["live_tracker"]["own_played_counts"] == {"A": 1}
            assert snapshot["log_status"]["last_event_at"] is not None
            assert client.get("/api/logs/status").json()["connected"]
            assert client.post("/api/logs/poll").json()["read"] == 0
            with power.open("ab") as handle:
                handle.write(b"GAME_START match_id=two\nTURN_START turn=4\n")
            for _ in range(5):
                state = client.get("/api/state").json()
                if state["match_id"] == "two":
                    break
                time.sleep(0.1)
            assert (state["turn"], state["completed_steps"]) == (4, [])
    assert main.store is None
    assert len(tasks) == 1 and tasks[0].cancelled()
