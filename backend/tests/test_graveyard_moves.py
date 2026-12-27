"""Separate observed hand/deck losses from plays, deaths and unproven causes."""

import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, replay, start
from test_death_history import tracker
from test_live_logs import entity, local_action, opening, power, record


POWER = start(1, "POWER")
HAND = {"turn": 3, "side": "opponent", "card_id": None, "source": "HAND", "cause": None}
DECK = dict(HAND, source="DECK")


def burn(eid):
    return [record("META_DATA - Meta=BURNED_CARD Data=0 InfoCount=1"), record(f"    Info[0] = {eid}")]


@pytest.mark.asyncio
async def test_split_burn_and_hand_loss_publish_once_on_explicit_close(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(*lines):
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert not logs.adapter.parse_error
        snapshot = state_snapshot(logs.adapter, logs.modes)
        assert not any(name in json.dumps(snapshot) for name in ("ENEMY_HIDDEN", "SECRET_DECK"))
        return snapshot["live_tracker"]["graveyard_history"]

    assert await append(*opening(), *local_action(), POWER, move(4, "GRAVEYARD")) == []
    before = logs.adapter.zone_counts()
    assert before["opponent_hand"] == 0 and before["opponent_deck"] == 1
    meta, info = burn(5)
    assert await append(record("TAG_CHANGE Entity=1 tag=TURN value=4"), meta, info[:-2]) == []
    assert await append(info[-2:], record("SHOW_ENTITY - Updating Entity=5 CardID=PUBLIC")) == []
    assert await append(record("    tag=ZONE value=GRAVEYARD"), move(5, "GRAVEYARD"), END[:-2]) == []
    first = await append(END[-2:])
    assert first == [HAND, dict(DECK, turn=4, card_id="PUBLIC", cause="burned")]
    assert await logs.poll() == 0
    live = tracker(logs.adapter)
    assert live["graveyard_history"] == first
    assert live["zone_counts"]["opponent_deck"] == 0
    assert not any(live[k] for k in ("play_history", "death_history", "return_history", "recent_draws"))
    assert await append(*opening(), *local_action()) == []
    assert len(first) == 2


@pytest.mark.parametrize("source", ["HAND", "DECK"])
@pytest.mark.parametrize("private", ["HIDDEN_A", "HIDDEN_B", ""])
def test_private_packets_and_late_reveals_never_name_an_anonymous_loss(source, private):
    a = replay(*entity(7, private, CONTROLLER=1, ZONE=source), start(1, "TRIGGER"),
               move(7, "GRAVEYARD"), record("SHOW_ENTITY - Updating Entity=7 CardID=LATER"),
               record("    tag=ZONE value=GRAVEYARD"), END)
    assert tracker(a)["graveyard_history"] == [dict(HAND, source=source)]
    assert not a.state.opponent_played_cards and not a.opponent_evidence()


@pytest.mark.parametrize("events", [
    [start(4), move(4, "GRAVEYARD"), END],
    [start(4), POWER, move(4, "GRAVEYARD"), END, END],
    [POWER, start(4), move(4, "GRAVEYARD"), END, END],
    [start(6), move(6, "GRAVEYARD"), END],
    [POWER, move(6, "PLAY"), move(6, "GRAVEYARD"), END],
    [POWER, *entity(7, "OLD", CONTROLLER=1, ZONE="GRAVEYARD"), END],
    [move(4, "GRAVEYARD")],
    [POWER, move(4, "GRAVEYARD"), *local_action()],
])
def test_play_sources_other_zones_and_incomplete_evidence_are_excluded(events):
    assert tracker(replay(*events))["graveyard_history"] == []


def test_perspective_cannot_be_assigned_after_the_fact():
    a = StreamingStateAdapter()
    for line in [*opening(), POWER, move(4, "GRAVEYARD"), END, *local_action()]:
        a.consume_power_line(line)
    assert not a.parse_error and not a.awaiting_player
    assert tracker(a)["graveyard_history"] == []


@pytest.mark.parametrize("markers", [
    [], burn(4), burn(5)[:1], [start(1, "TRIGGER"), *burn(5), END],
    [record("META_DATA - Meta=BURNED_CARD Data=5 InfoCount=0")],
])
def test_full_hand_and_unmatched_metadata_do_not_prove_a_burn(markers):
    extra = [line for eid in range(7, 16) for line in entity(eid, "", CONTROLLER=1, ZONE="HAND")]
    a = replay(*extra, start(1, "DECK_ACTION"), *markers, move(5, "GRAVEYARD"), END)
    assert a.zone_counts()["opponent_hand"] == 10
    assert tracker(a)["graveyard_history"] == [DECK]


def test_burn_applies_only_to_the_matching_deck_card_in_this_block():
    a = replay(POWER, *burn(4), move(4, "GRAVEYARD"), END,
               start(1, "TRIGGER"), *burn(5), move(5, "GRAVEYARD"), END)
    assert tracker(a)["graveyard_history"] == [HAND, dict(DECK, cause="burned")]


@pytest.mark.parametrize(("source", "effect", "cause"), [
    ("EX1_310", 7, "discard"), ("EX1_310", 1, None), ("OTHER", 7, None),
])
def test_discard_requires_a_confirmed_matching_effect_and_same_side(source, effect, cause):
    a = replay(*entity(7, source, CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION"),
               start(7), move(7, "PLAY"), record("TAG_CHANGE Entity=7 tag=DISCARD_CARDS value=2"),
               start(effect, "POWER"), move(6, "GRAVEYARD"), move(4, "GRAVEYARD"), END, END)
    live = tracker(a)
    assert live["graveyard_history"] == [dict(HAND, side="me", card_id="OWN", cause=cause), HAND]
    assert live["play_history"] == [{"turn": 3, "side": "me", "card_id": source}]
    assert live["zone_counts"]["own_hand"] == 0
    assert not a.state.own_drawn_cards and not a.recent_draws


def test_known_discard_source_in_play_without_a_confirmed_play_is_insufficient():
    a = replay(*entity(7, "EX1_310", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", DISCARD_CARDS=2),
               start(7, "POWER"), move(6, "GRAVEYARD"), END)
    assert tracker(a)["graveyard_history"] == [dict(HAND, side="me", card_id="OWN")]


def show(eid, card_id, *tags):
    return [record(f"SHOW_ENTITY - Updating Entity={eid} CardID={card_id}"),
            *(record(f"    tag={tag}") for tag in tags)]


@pytest.mark.parametrize("tags", [
    ["SUPPRESS_MILL_ANIMATION value=1", "ZONE value=GRAVEYARD"],
    ["ZONE value=GRAVEYARD", "SUPPRESS_MILL_ANIMATION value=1"],
    ["ZONE value=DECK", "ZONE value=GRAVEYARD"],
    ["ZONE value=GRAVEYARD", "ZONE value=HAND"],
])
def test_suppressed_or_conflicting_reveal_never_names_a_card(tags):
    a = replay(POWER, *show(5, "PRIVATE", "CARDTYPE value=MINION", *tags), *burn(5), END, move(5, "PLAY"))
    assert tracker(a)["graveyard_history"] == [dict(DECK, cause="burned")]
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))


@pytest.mark.parametrize("flags", [[], ["SUPPRESS_MILL_ANIMATION value=1"]])
def test_hidden_transfer_in_reveal_cannot_supply_a_graveyard_or_board_identity(flags):
    a = replay(POWER, *show(5, "PRIVATE", "CARDTYPE value=MINION", "CONTROLLER value=2",
                           "ZONE value=GRAVEYARD", *flags), *burn(5), END, move(5, "PLAY"))
    assert tracker(a)["graveyard_history"] == [dict(DECK, cause="burned", side="me")]
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))
    assert a.instances.cards[5].card_id is None


@pytest.mark.parametrize("last", ["SUPPRESS_MILL_ANIMATION value=1", "ZONE value=HAND"])
def test_invalid_reveal_cannot_be_reused_as_a_confirmed_play(last):
    a = replay(start(4), *show(4, "PRIVATE", "CARDTYPE value=SPELL", "ZONE value=GRAVEYARD", last), END)
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))
    assert not a.state.opponent_played_cards and not a.opponent_evidence()


@pytest.mark.parametrize("tail", [[], ["ZONE value=GRAVEYARD"]])
def test_pending_transfer_cannot_reactivate_a_concealed_identity_on_block_end(tail):
    a = replay(POWER, move(5, "GRAVEYARD"),
               *show(5, "PRIVATE", "CARDTYPE value=MINION", "CONTROLLER value=2", *tail),
               END, move(5, "PLAY"), move(5, "HAND"))
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))
    live = tracker(a)
    assert live["graveyard_history"] == [DECK]
    assert live["return_history"][0]["card_id"] is None


@pytest.mark.parametrize("before", [True, False])
def test_suppressed_mill_cannot_leak_via_a_later_zone_move(before):
    tags = ["ZONE value=GRAVEYARD", "SUPPRESS_MILL_ANIMATION value=1"]
    a = replay(POWER, *show(5, "PRIVATE", "CARDTYPE value=MINION", *(tags[::-1] if before else tags)),
               *burn(5), END, move(5, "PLAY"))
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))
    assert a.instances.cards[5].card_id is None
    for line in show(5, "NEW_PUBLIC", "ZONE value=PLAY"):
        a.consume_power_line(line)
    assert state_snapshot(a, LogModeAdapter())["opponent_board"] == ["NEW_PUBLIC"]
    assert tracker(a)["graveyard_history"] == [dict(DECK, cause="burned")]


SUB = record("SUB_SPELL_START - SpellPrefabGUID=Spell Source=1 TargetCount=0")
SUB_END = record("SUB_SPELL_END")


def test_subspell_end_cannot_reopen_the_parent_play():
    a = replay(start(6), move(6, "PLAY"), SUB, move(5, "GRAVEYARD"), *burn(5), SUB_END, END)
    assert a.state.own_played_cards == ["OWN"]
    assert tracker(a)["graveyard_history"] == [dict(DECK, cause="burned")]


@pytest.mark.parametrize("marker_inside", [True, False])
def test_trigger_with_nested_subspell_pairs_only_within_the_same_scope(marker_inside):
    markers = burn(5)
    a = replay(start(1, "TRIGGER"), SUB, *show(5, "VISIBLE", "ZONE value=GRAVEYARD"),
               *(markers if marker_inside else []), SUB_END)
    assert tracker(a)["graveyard_history"] == []
    for line in [*([] if marker_inside else markers), END]:
        a.consume_power_line(line)
    assert not a.parse_error
    assert tracker(a)["graveyard_history"] == [
        dict(DECK, card_id="VISIBLE", cause="burned" if marker_inside else None)
    ]


@pytest.mark.parametrize(("count", "targets", "burned"), [
    (2, [(0, 5), (1, 7)], True),
    (2, [(0, 5), (0, 7)], False),
    (2, [(0, 5), (1, 5)], False),
    (2, [(0, 5)], False),
    (1, [(1, 5)], False),
])
def test_burn_metadata_after_multiple_movements_requires_complete_distinct_targets(count, targets, burned):
    a = replay(*entity(7, "SECOND_HIDDEN", CONTROLLER=1, ZONE="DECK"),
               POWER, move(5, "GRAVEYARD"), move(7, "GRAVEYARD"),
               record(f"META_DATA - Meta=14 Data=0 InfoCount={count}"),
               *(record(f"    Info[{index}] = {eid}") for index, eid in targets), END)
    assert tracker(a)["graveyard_history"] == [dict(DECK, cause="burned" if burned else None)] * 2


def test_nested_effect_keeps_order_and_does_not_attach_an_outer_burn():
    a = replay(POWER, move(4, "GRAVEYARD"), *burn(5), start(1, "TRIGGER"), move(5, "GRAVEYARD"), END)
    assert tracker(a)["graveyard_history"] == []
    a.consume_power_line(move(6, "GRAVEYARD"))
    a.consume_power_line(END)
    live = tracker(a)
    assert live["graveyard_history"] == [HAND, DECK, dict(HAND, side="me", card_id="OWN")]
    live["graveyard_history"][0]["card_id"] = "EDITED"
    assert tracker(a)["graveyard_history"][0] == HAND


def test_public_play_and_effect_must_match_and_not_exceed_the_discard_limit():
    cards = [line for eid in (8, 9) for line in entity(eid, "HIDDEN", CONTROLLER=1, ZONE="HAND")]
    for count in (1, 2):
        a = replay(*cards, start(4), *show(4, "EX1_308", "CARDTYPE value=SPELL", "ZONE value=GRAVEYARD"),
                   start(4, "POWER"), *(move(eid, "GRAVEYARD") for eid in range(8, 8 + count)), END, END)
        assert tracker(a)["graveyard_history"] == [dict(HAND, cause="discard" if count == 1 else None)] * count
        assert a.state.opponent_played_cards == ["EX1_308"]


def test_only_confirmed_public_faces_are_queried_and_closing_a_block_revises_state(monkeypatch):
    with TestClient(main.app) as client:
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        for line in [*opening(), *local_action(), POWER,
                     *show(4, "VISIBLE", "ZONE value=GRAVEYARD"),
                     *show(5, "PRIVATE", "ZONE value=GRAVEYARD", "SUPPRESS_MILL_ANIMATION value=1"),
                     *burn(5)]:
            main.adapter.consume_power_line(line)

        def lookup(ids):
            assert set(ids) == {"VISIBLE"}
            return {"VISIBLE": {"name": "Public card", "cost": 0}}

        monkeypatch.setattr(main.store, "get_card_labels", lookup)
        before = client.get("/api/state").json()
        assert before["live_tracker"]["faces"] == {}
        main.adapter.consume_power_line(END)
        after = client.get("/api/state").json()
        assert after["state_revision"] > before["state_revision"]
        assert after["live_tracker"]["faces"] == lookup(["VISIBLE"])
        assert after["live_tracker"]["graveyard_history"] == [
            dict(HAND, card_id="VISIBLE"), dict(DECK, cause="burned")
        ]
        for snapshot in (before, after):
            assert not any(marker in json.dumps(snapshot) for marker in ("ENEMY_HIDDEN", "SECRET_DECK", "PRIVATE"))
