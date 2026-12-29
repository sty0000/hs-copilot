"""Anonymous opponent secret evidence from synthetic GameState packets."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, opening, power, record


def change(eid, tag, value):
    return record(f"TAG_CHANGE Entity={eid} tag={tag} value={value}")


def feed(adapter, *lines):
    for line in lines:
        adapter.apply(line)
        assert not adapter.parse_error


def game(*lines):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(adapter, *opening(), *local_action(), change(3, "CURRENT_PLAYER", 1), *lines)
    return adapter


def slots(adapter):
    return state_snapshot(adapter, LogModeAdapter())["live_tracker"]["secret_slots"]


def play(adapter, kind, *events, eid=9):
    destination = "GRAVEYARD" if kind == "SPELL" else "PLAY"
    feed(adapter, *entity(eid, f"OWN_{kind}", CONTROLLER=2, ZONE="HAND", CARDTYPE=kind),
         record(f"BLOCK_START BlockType=PLAY Entity={eid} EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
         *events, change(eid, "ZONE", destination), record("BLOCK_END"))


@pytest.mark.parametrize("tag", [
    "SIGIL", "OBJECTIVE", "OBJECTIVE_AURA", "PALADIN_AURA", "QUEST", "SIDE_QUEST", "QUESTLINE",
])
@pytest.mark.parametrize("late", [False, True])
def test_public_non_secret_marker_disqualifies_slot_in_either_order(tag, late):
    if late:
        adapter = game(*entity(8, "HIDDEN", CONTROLLER=1, ZONE="SECRET"))
        assert len(slots(adapter)) == 1
        feed(adapter, change(8, tag, 1))
    else:
        adapter = game(*entity(8, "HIDDEN", CONTROLLER=1, **{tag: 1}, ZONE="SECRET"))
    assert slots(adapter) == []


@pytest.mark.parametrize("lines", [
    entity(8, "", CONTROLLER=1, ZONE="SECRET", SECRET=1),
    entity(8, "", CONTROLLER=1, ZONE="SECRET"),
    [change(4, "ZONE", "SECRET")],  # Opposing hand card has a hidden MINION type.
])
def test_missing_or_private_card_type_does_not_remove_anonymous_slot(lines):
    slot, = slots(game(*lines))
    assert slot["candidates"] == ["spell", "minion", "attack", "other"]


def test_hidden_identity_substitution_does_not_change_public_snapshot():
    def snapshot(hidden):
        adapter = game(*entity(8, hidden, CONTROLLER=1, ZONE="SECRET", SECRET=1))
        play(adapter, "SPELL")
        data = state_snapshot(adapter, LogModeAdapter())
        assert hidden not in json.dumps(data)
        data["live_tracker"].pop("elapsed_seconds")
        return data

    assert snapshot("PRIVATE_A") == snapshot("PRIVATE_B")


@pytest.mark.parametrize("kind", ["SPELL", "MINION"])
def test_clean_play_keeps_first_exclusion_turn_until_slot_leaves(kind):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"))
    play(adapter, kind)
    slot, = slots(adapter)
    trigger = kind.lower()
    assert slot["excluded"] == [trigger]
    assert set(slot["candidates"]) == {"spell", "minion", "attack", "other"} - {trigger}
    assert slot["excluded_at"] == {trigger: 3}
    feed(adapter, change(1, "TURN", 5), change(3, "CURRENT_PLAYER", 1))
    play(adapter, kind, eid=10)
    assert slots(adapter) == [slot]
    feed(adapter, change(8, "ZONE", "HAND"))
    assert slots(adapter) == []
    feed(adapter, change(8, "ZONE", "SECRET"))
    fresh, = slots(adapter)
    assert fresh["excluded"] == [] and fresh["excluded_at"] == {}


@pytest.mark.parametrize("locked,events", [
    (1, [change(8, "SECRET_LOCKED", 0)]),
    (0, [change(8, "SECRET_LOCKED", 1), change(8, "SECRET_LOCKED", 0)]),
    (0, [*entity(10, "", CONTROLLER=1, ZONE="SECRET"), change(10, "ZONE", "HAND")]),
    (0, [change(9, "COUNTER", 1)]),
    (0, [change(9, "COUNTER", 1), change(9, "COUNTER", 0)]),
    (0, [change(9, "CONTROLLER", 1)]),
    (0, [change(3, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1)]),
    (0, [change(1, "TURN", 5), change(3, "CURRENT_PLAYER", 1)]),
    (0, [change(9, "CARDTYPE", "MINION"), change(9, "CARDTYPE", "SPELL")]),
    (0, [change(8, "ZONE", "HAND"), change(8, "ZONE", "SECRET")]),
    (0, [record("CHANGE_ENTITY - Updating Entity=8 CardID=")]),
    (0, [record("CHANGE_ENTITY - Updating Entity=9 CardID=ANOTHER_SPELL")]),
    (0, [change(9, "TIMES_BEEN_TRANSFORMED", 1)]),
], ids=["initial-lock", "temporary-lock", "temporary-second-slot", "countered", "temporary-counter",
        "control-change", "turn-owner", "new-turn", "kind", "reentry", "new-secret", "new-card", "transform"])
def test_ambiguous_play_cannot_exclude_a_trigger(locked, events):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET", SECRET_LOCKED=locked))
    play(adapter, "SPELL", *events)
    slot, = slots(adapter)
    assert slot["excluded"] == [] and not slot.get("excluded_at")


@pytest.mark.parametrize("kind,cid", [("LOCATION", "PLACE"), ("MINION", "")])
def test_full_opponent_board_blocks_minion_exclusion_even_without_visible_minions(kind, cid):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"))
    for eid in range(20, 27):
        feed(adapter, *entity(eid, cid, CONTROLLER=1, ZONE="PLAY", CARDTYPE=kind))
    play(adapter, "MINION")
    slot, = slots(adapter)
    assert slot["excluded"] == [] and not slot.get("excluded_at")


def test_evidence_uses_separate_first_turns_and_a_detached_snapshot():
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"))
    play(adapter, "SPELL")
    first, = slots(adapter)
    feed(adapter, change(1, "TURN", 5), change(3, "CURRENT_PLAYER", 1))
    play(adapter, "MINION", eid=10)
    assert first["excluded_at"] == {"spell": 3}
    assert slots(adapter)[0]["excluded_at"] == {"spell": 3, "minion": 5}
    feed(adapter, change(1, "TURN", 2))
    assert slots(adapter)[0]["excluded"] == []


def test_unnumbered_turn_cannot_exclude():
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"),
                   change(1, "TURN", 0), change(3, "CURRENT_PLAYER", 1))
    play(adapter, "SPELL")
    assert slots(adapter)[0]["excluded"] == []


@pytest.mark.parametrize("replacement", [
    record("CHANGE_ENTITY - Updating Entity=8 CardID="),
    change(8, "TIMES_BEEN_TRANSFORMED", 1),
    change(8, "OBJECTIVE", 1),
])
def test_slot_role_or_identity_change_invalidates_existing_evidence(replacement):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"))
    play(adapter, "SPELL")
    previous = adapter.sync_revision()
    feed(adapter, replacement)
    assert adapter.sync_revision() > previous
    if not slots(adapter):
        feed(adapter, change(8, "OBJECTIVE", 0))
    assert slots(adapter)[0]["excluded_at"] == {}


@pytest.mark.parametrize("tag", ["SIGIL", "OBJECTIVE", "QUEST"])
def test_private_or_previous_role_cannot_classify_a_new_slot(tag):
    adapter = game(change(4, tag, 1), change(4, "ZONE", "SECRET"))
    assert len(slots(adapter)) == 1
    feed(adapter, change(4, tag, 1))
    assert slots(adapter) == []
    feed(adapter, change(4, "ZONE", "HAND"), change(4, "ZONE", "SECRET"))
    assert len(slots(adapter)) == 1


@pytest.mark.parametrize("tag", ["SIGIL", "OBJECTIVE", "QUEST"])
def test_continuous_public_role_survives_move_from_play_but_private_role_does_not(tag):
    public = game(*entity(8, "PUBLIC", CONTROLLER=1, ZONE="PLAY", CARDTYPE="SPELL", **{tag: 1}),
                  change(8, "ZONE", "SECRET"))
    assert not slots(public)
    private = game(change(4, tag, 1), change(4, "ZONE", "PLAY"), change(4, "ZONE", "SECRET"))
    assert len(slots(private)) == 1


@pytest.mark.parametrize("tag", ["SIGIL", "OBJECTIVE", "QUEST"])
@pytest.mark.parametrize("replacement", [
    change(8, "TIMES_BEEN_TRANSFORMED", 1), record("CHANGE_ENTITY - Updating Entity=8 CardID="),
])
def test_replacement_while_in_play_breaks_public_role_continuity(tag, replacement):
    adapter = game(*entity(8, "PUBLIC", CONTROLLER=1, ZONE="PLAY", CARDTYPE="SPELL", **{tag: 1}),
                   replacement, change(8, "ZONE", "SECRET"))
    assert len(slots(adapter)) == 1


@pytest.mark.parametrize("tag", ["SECRET_LOCKED", "CURRENT_PLAYER", "CONTROLLER"])
def test_unresolved_tag_cannot_authorize_an_exclusion(tag):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"))
    play(adapter, "SPELL", change("Unknown", tag, 1), change("Unknown", tag, 0))
    assert not slots(adapter)[0]["excluded"]


@pytest.mark.parametrize("kind", ["SPELL", "MINION"])
def test_concealed_play_cannot_supply_private_type_for_last_board_space(kind):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"),
                   change(4, "CARDTYPE", kind), change(4, "ZONE", "PLAY"))
    for eid in range(20, 26):
        feed(adapter, *entity(eid, "PUBLIC", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"))
    play(adapter, "MINION")
    assert not slots(adapter)[0]["excluded"]


@pytest.mark.parametrize("eid", [1, 2, 3, 4, 8])
def test_only_public_active_locks_can_block_a_probe(eid):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET"), change(eid, "SECRET_LOCKED", 1))
    play(adapter, "SPELL")
    assert slots(adapter)[0]["excluded"] == (["spell"] if eid == 4 else [])


@pytest.mark.parametrize("eid", [8, 11])
def test_old_lock_does_not_affect_a_new_slot(eid):
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET", SECRET_LOCKED=1),
                   change(8, "ZONE", "GRAVEYARD"), change(eid, "CONTROLLER", 1),
                   change(eid, "ZONE", "SECRET"))
    play(adapter, "SPELL")
    assert slots(adapter)[0]["excluded_at"] == {"spell": 3}


def test_non_secret_effect_keeps_existing_safety_gate():
    from test_live_projection import consume, scene, view

    adapter = consume(scene(extra=entity(10, "", CONTROLLER=1, ZONE="SECRET", CARDTYPE="SPELL", OBJECTIVE=1)))
    assert not slots(adapter)
    copy = view(adapter)
    assert copy.secrets == ["unknown"]
    assert copy.live_evidence["status"] == "unsupported_state"


def test_only_the_anonymous_slot_is_tested_alongside_a_known_objective():
    adapter = game(*entity(8, "", CONTROLLER=1, ZONE="SECRET", OBJECTIVE=1),
                   *entity(11, "", CONTROLLER=1, ZONE="SECRET", SECRET=1))
    play(adapter, "SPELL")
    slot, = slots(adapter)
    assert slot["excluded_at"] == {"spell": 3}
    assert len(adapter.counters.secrets) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "repeat", "partial"])
async def test_live_slot_revision_and_evidence_across_polls(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(*lines):
        chunks = lines if delivery == "line" else ["".join(lines)]
        if delivery == "partial":
            chunks = [chunks[0][:-3], chunks[0][-3:]]
        for chunk in chunks:
            with power.open("ab") as stream:
                stream.write(chunk.encode())
            await logs.poll()
            assert logs.status()["status"] != "error"
            snapshot = state_snapshot(logs.adapter, logs.modes)
            assert "PRIVATE" not in json.dumps(snapshot)
            assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
            if delivery == "repeat":
                assert await logs.poll() == 0
                assert logs.adapter.sync_revision() == snapshot["state_revision"]
        return snapshot["live_tracker"]["secret_slots"]

    assert len(await append(*opening(), *local_action(), change(3, "CURRENT_PLAYER", 1),
                            *entity(8, "PRIVATE", CONTROLLER=1, ZONE="SECRET"))) == 1
    before = logs.adapter.sync_revision()
    assert await append(record("    tag=OBJECTIVE value=1")) == []
    assert logs.adapter.sync_revision() > before
    await append(change(8, "ZONE", "HAND"), change(8, "ZONE", "SECRET"))
    for eid, locked in [(9, True), (10, False)]:
        events = [change(8, "SECRET_LOCKED", 1), change(8, "SECRET_LOCKED", 0)] if locked else []
        pending, = await append(*entity(eid, "OWN_SPELL", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
                                record(f"BLOCK_START BlockType=PLAY Entity={eid} EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
                                *events, change(eid, "ZONE", "GRAVEYARD"))
        assert not pending["excluded_at"]
        final, = await append(record("BLOCK_END"))
        assert final["excluded_at"] == ({} if locked else {"spell": 3})
    assert await append(change(8, "ZONE", "GRAVEYARD")) == []
