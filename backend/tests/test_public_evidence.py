"""Public observations for the opponent model, independent of the display history."""

import pytest

from app.game import StreamingStateAdapter
from test_live_logs import entity, local_action, opening, record


def test_evidence_counts_copies_once_and_resets_per_match():
    adapter = StreamingStateAdapter()
    for event in ("DRAW entity_id=7 card_id=PRIVATE", "PLAY_CARD entity_id=7 card_id=A",
                  "BOUNCE entity_id=7", "PLAY_CARD entity_id=7 card_id=A",
                  "PLAY_CARD entity_id=8 card_id=A origin=deck",
                  "GENERATE entity_id=9", "PLAY_CARD entity_id=9 card_id=B"):
        adapter.apply(f"{event} player=opponent")
    assert adapter.opponent_evidence() == ("A", "A")
    assert adapter.state.opponent_played_cards == ["A", "A", "A", "B"]
    adapter.apply("GAME_START match_id=next")
    adapter.apply("PLAY_CARD player=opponent entity_id=7 card_id=A")
    assert adapter.opponent_evidence() == ()


@pytest.mark.parametrize("event", [
    "PLAY_CARD player=me entity_id=7 origin=deck card_id=SELF",
    "PLAY_CARD player=opponent origin=deck card_id=NO_ID",
    "PLAY_CARD player=opponent entity_id=7 card_id=NO_SOURCE",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=UNKNOWN",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=GAME_005",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=X card_type=HERO_POWER",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=X zone=SECRET",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=X visible=0",
    "PLAY_CARD player=unknown entity_id=7 origin=deck card_id=X",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=X copied_from_entity_id=8",
    "PLAY_CARD player=opponent entity_id=7 origin=deck card_id=X transformed=1",
    "PLAY_CARD player=opponent entity_id=7 generated=1 card_id=X",
])
def test_unreliable_or_generated_compact_events_never_seed_beliefs(event):
    adapter = StreamingStateAdapter()
    adapter.apply(event)
    assert adapter.opponent_evidence() == ()


@pytest.mark.parametrize("hidden", ["zone=SECRET", "zone=HAND", "zone=DECK", "visible=false"])
def test_hidden_compact_play_never_enters_display_history(hidden):
    adapter = StreamingStateAdapter()
    adapter.apply(f"PLAY_CARD player=opponent origin=deck entity_id=7 card_id=PRIVATE {hidden}")
    assert not adapter.opponent_evidence() and not adapter.state.opponent_played_cards
    assert not adapter.events


def test_compact_transfer_and_synthetic_slot_cannot_supply_originals():
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW player=me entity_id=7 card_id=A")
    adapter.apply("PLAY_CARD player=opponent entity_id=7 origin=deck card_id=A")
    adapter.apply("DRAW player=opponent entity_id=8")
    adapter.apply("PLAY_CARD player=opponent card_id=B")
    assert adapter.opponent_evidence() == ()


def change(tag, value):
    return record(f"TAG_CHANGE Entity=8 tag={tag} value={value}")


def public_play(*, hidden="", start="DECK", end="GRAVEYARD", reveal=True, kind="SPELL", extra=(), show_tags=()):
    adapter = StreamingStateAdapter()
    lines = [
        *opening(), *local_action(), *entity(8, hidden, CONTROLLER=1, ZONE=start),
        change("ZONE", "HAND"), *extra,
        record("BLOCK_START BlockType=PLAY Entity=8 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
    ]
    if reveal:
        lines.extend([record("SHOW_ENTITY - Updating Entity=8 CardID=PUBLIC"),
                      record(f"    tag=CARDTYPE value={kind}"), *show_tags])
    for line in [*lines, change("ZONE", end), record("BLOCK_END")]:
        adapter.apply(line)
    assert not adapter.parse_error
    return adapter


def test_revealed_hand_snapshot_does_not_hide_the_played_minion():
    adapter = public_play(hidden="PRIVATE", end="PLAY", kind="MINION",
                          show_tags=[record("    tag=ZONE value=HAND")])
    assert adapter.opponent_evidence() == ("PUBLIC",)
    assert adapter.state.opponent_played_cards == ["PUBLIC"]
    assert [card.card_id for card in adapter.state.opponent_board] == ["PUBLIC"]


def test_cancelled_play_does_not_authorize_a_later_unrevealed_transition():
    adapter = public_play(end="HAND", kind="MINION", show_tags=[record("    tag=ZONE value=HAND")])
    adapter.apply(change("ZONE", "PLAY"))
    assert not adapter.state.opponent_board and not adapter.opponent_evidence()


def replay_minion(adapter):
    for line in [
        record("BLOCK_START BlockType=PLAY Entity=8 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("SHOW_ENTITY - Updating Entity=8 CardID=PUBLIC"),
        record("    tag=CARDTYPE value=MINION"), change("ZONE", "PLAY"), record("BLOCK_END"),
    ]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error
    assert [card.card_id for card in adapter.state.opponent_board] == ["PUBLIC"]


def test_hslog_bounced_minion_is_played_twice_but_only_observed_once():
    adapter = public_play(end="PLAY", kind="MINION")
    assert adapter.opponent_evidence() == ("PUBLIC",)
    adapter.consume_power_line(change("ZONE", "HAND"))
    assert not adapter.state.opponent_board
    replay_minion(adapter)
    assert adapter.state.opponent_played_cards == ["PUBLIC", "PUBLIC"]
    assert adapter.opponent_evidence() == ("PUBLIC",)


def test_hslog_cancelled_play_requires_a_new_reveal_and_completed_play():
    adapter = public_play(end="HAND", kind="MINION")
    assert not adapter.state.opponent_played_cards and not adapter.opponent_evidence()
    replay_minion(adapter)
    assert adapter.state.opponent_played_cards == ["PUBLIC"]
    assert adapter.opponent_evidence() == ("PUBLIC",)


def test_hslog_stolen_card_becomes_public_but_is_not_an_opponent_deck_sample():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(), *entity(8, "PUBLIC", CONTROLLER=2, ZONE="DECK"),
                 change("ZONE", "HAND"), change("CONTROLLER", 1)]:
        adapter.consume_power_line(line)
    assert not adapter.instances.cards[8].card_id
    replay_minion(adapter)
    assert adapter.state.opponent_played_cards == ["PUBLIC"]
    assert not adapter.opponent_evidence()


def test_public_summon_from_deck_enters_board_but_is_not_played():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(), *entity(8, "PRIVATE", CONTROLLER=1, ZONE="DECK"),
                 record("BLOCK_START BlockType=POWER Entity=4 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
                 record("SHOW_ENTITY - Updating Entity=8 CardID=PUBLIC"),
                 record("    tag=CARDTYPE value=MINION"), record("    tag=ZONE value=PLAY"),
                 record("    tag=HEALTH value=3"), record("BLOCK_END")]:
        adapter.apply(line)
    assert [c.card_id for c in adapter.state.opponent_board] == ["PUBLIC"]
    assert not adapter.state.opponent_played_cards and not adapter.opponent_evidence()


def test_stealing_a_public_friendly_minion_preserves_the_board_without_new_evidence():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(),
                 *entity(8, "FRIEND", CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION", ATK=4, HEALTH=3),
                 change("ZONE", "PLAY"), change("CONTROLLER", 1)]:
        adapter.apply(line)
    assert [card.card_id for card in adapter.state.opponent_board] == ["FRIEND"]
    assert not adapter.opponent_evidence() and not adapter.state.board
    adapter.apply(change("ZONE", "HAND"))
    adapter.apply(change("ZONE", "PLAY"))
    assert not adapter.state.opponent_board


def test_only_in_block_reveal_supplies_the_observation():
    for hidden in ("", "PRIVATE_A", "PRIVATE_B"):
        assert public_play(hidden=hidden).opponent_evidence() == ("PUBLIC",)
        assert public_play(hidden=hidden, reveal=False).opponent_evidence() == ()


@pytest.mark.parametrize("end", ["GRAVEYARD", "PLAY"])
def test_unrevealed_identity_never_enters_public_state(end):
    from app.logs import LogModeAdapter
    from app.routes_phase3a import state_snapshot

    snapshots = []
    for hidden in ("PRIVATE_A", "PRIVATE_B"):
        adapter = public_play(hidden=hidden, reveal=False, end=end, extra=[change("CARDTYPE", "MINION")])
        assert adapter.state.opponent_played_cards == adapter.state.played_cards == []
        assert not adapter.completed_steps and not adapter.opponent_evidence()
        assert not adapter.state.opponent_board and not adapter.instances.cards[8].card_id
        snapshot = state_snapshot(adapter, LogModeAdapter())
        assert hidden not in str(snapshot)
        snapshots.append(snapshot)
    assert snapshots[0]["live_tracker"] == snapshots[1]["live_tracker"]


@pytest.mark.parametrize("args", [
    {"extra": [change("CREATOR", 7)]},
    {"extra": [change("COPIED_FROM_ENTITY_ID", 7)]},
    {"extra": [change("TRANSFORMED_FROM_CARD", 7)]},
    {"extra": [change("CONTROLLER", 2), change("CONTROLLER", 1)]},
    {"extra": [change("ZONE", "DECK")]},
    {"kind": "HERO_POWER", "end": "PLAY"}, {"start": "HAND"},
    {"end": "HAND"}, {"end": "DECK"}, {"end": "SECRET"},
])
def test_hslog_uncertain_or_non_public_play_is_excluded(args):
    assert public_play(**args).opponent_evidence() == ()


def test_late_creator_invalidates_revision_even_after_spell_left_the_board():
    adapter = public_play()
    revision = adapter.sync_revision()
    adapter.last_gated_summary = {"state_revision": revision}
    adapter.apply(change("CREATOR", 7))
    assert adapter.opponent_evidence() == ()
    assert adapter.state.opponent_played_cards == ["PUBLIC"]
    assert adapter.state_revision > revision
    assert adapter.last_gated_summary is None
