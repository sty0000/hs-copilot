"""Both players may enter INPUT before the engine can resolve their names."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, start
from test_early_plays import show
from test_hand_arrivals import mulligan, turn
from test_live_logs import assert_no_odds, entity, local_action, power, record
from test_mulligan_tracking import offer, send


FIRST = (6, 7, 8)
SECOND = (11, 12, 13, 14, 15)


def opening(second=SECOND, local=1):
    lines = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=1"),
        record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"), turn(1),
    ]
    for owner, hand in [(1, FIRST), (2, second)]:
        for eid in hand:
            name = f"LOCAL_{eid}" if owner == local else "PRIVATE"
            lines.extend(entity(eid, name, CONTROLLER=owner, ZONE="HAND"))
    return lines


def prompt(name, number, cards):
    return [mulligan(name, "INPUT"), *offer(number, name, cards, len(cards))]


def consume(lines):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.tracker_only = True
    for line in lines:
        adapter.consume_power_line(line)
    return adapter, modes


def snapshot(adapter, modes):
    snap = state_snapshot(adapter, modes)
    assert not adapter.parse_error
    assert snap["tracker_only"] and snap["analysis_request_id"] is None
    public = json.dumps(snap)
    assert all(token not in public for token in ("Alpha", "Bravo", "PRIVATE"))
    return snap


def unbound(snap):
    assert not snap["hand"] and not snap["live_tracker"]["has_snapshot"]
    assert all(v is None for v in snap["live_tracker"]["zone_counts"].values())
    assert_no_odds(snap["live_tracker"]["remaining_deck"])


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
async def test_named_input_at_submission_and_early_opponent_play(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(lines, *, pending=False, submitting=False):
        data = "".join(lines).encode()
        chunks = [data]
        if delivery == "line":
            chunks = data.splitlines(keepends=True)
        elif delivery == "partial":
            chunks = [data[:-3], data[-3:]]
        for i, chunk in enumerate(chunks):
            with power.open("ab") as stream:
                stream.write(chunk)
            await logs.poll()
            if delivery == "repeat":
                assert await logs.poll() == 0
            snap = snapshot(logs.adapter, logs.modes)
            if pending or (submitting and i < len(chunks) - 1):
                unbound(snap)
        return snap

    await append([*opening(), *prompt("Alpha", 7, FIRST), *prompt("Bravo", 9, SECOND)], pending=True)
    initial = await append([send(7)], submitting=True)
    assert set(initial["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}
    t = initial["live_tracker"]
    assert t["zone_counts"]["own_hand"] == 3 and t["zone_counts"]["opponent_hand"] == 5
    assert logs.adapter.action_player == "unknown"
    assert_no_odds(t["remaining_deck"])
    assert len(t["held_cards"]) == 5 and all("arrival" not in slot for slot in t["held_cards"])

    done = await append([mulligan(name, phase) for name in ("Bravo", "Alpha")
                         for phase in ("DEALING", "WAITING", "DONE")])
    assert [c.get("arrival") for c in done["live_tracker"]["held_cards"]] == ["opening"] * 5
    early = await append([turn(2), start(11), show(11, "VISIBLE"), record("    tag=CARDTYPE value=MINION"),
                          move(11, "PLAY"), END])
    expected = [{"turn": 2, "side": "opponent", "card_id": "VISIBLE"}]
    assert early["live_tracker"]["play_history"] == expected
    assert early["live_tracker"]["zone_counts"]["opponent_hand"] == 4
    later = await append(local_action())
    assert later["live_tracker"]["play_history"] == expected


@pytest.mark.parametrize("count", [4, 5])
@pytest.mark.parametrize("local", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
def test_offer_id_selects_the_submitting_player_not_the_first_hand(local, count, reverse):
    second = SECOND[:count]
    offers = [prompt("Alpha", 7, FIRST), prompt("Bravo", 9, second)]
    if reverse:
        offers.reverse()
    adapter, modes = consume([*opening(second, local), *offers[0], *offers[1]])
    unbound(snapshot(adapter, modes))
    adapter.consume_power_line(send(7 if local == 1 else 9))
    snap = snapshot(adapter, modes)
    assert set(snap["hand"]) == {f"LOCAL_{eid}" for eid in (FIRST if local == 1 else second)}


@pytest.mark.parametrize("case", [
    "first_missing", "second_missing", "first_mismatch", "second_mismatch", "same_name", "placeholder",
    "interrupted", "no_turn", "no_starter", "wrong_starter", "same_size", "extra_card", "mixed",
    "duplicate_card", "duplicate_slot", "incomplete", "wrong_ack", "next_game", "reentry",
    "wrong_owner", "extra_entity", "skipped_slot", "repeated_input",
])
def test_both_inputs_must_match_adjacent_complete_offers(case):
    base = opening()
    first = prompt("Alpha", 7, FIRST)
    other = prompt("Bravo", 9, SECOND)
    if case == "first_missing":
        first = first[1:]
    elif case == "second_missing":
        other = other[1:]
    elif case == "first_mismatch":
        first[0] = mulligan("Alpha#1111", "INPUT")
    elif case == "second_mismatch":
        other[0] = mulligan("SomeoneElse", "INPUT")
    elif case == "same_name":
        other = prompt("Alpha", 9, SECOND)
    elif case == "placeholder":
        other = prompt("UNKNOWN HUMAN PLAYER", 9, SECOND)
    elif case == "interrupted":
        other.insert(1, turn(1))
    elif case == "no_turn":
        base.remove(turn(1))
    elif case == "no_starter":
        base.remove(record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"))
    elif case == "wrong_starter":
        base = [line.replace("Entity=2 tag=FIRST_PLAYER", "Entity=3 tag=FIRST_PLAYER") for line in base]
    elif case == "same_size":
        base = opening(SECOND[:3])
        other = prompt("Bravo", 9, SECOND[:3])
    elif case == "extra_card":
        base.extend(entity(16, "PRIVATE", CONTROLLER=2, ZONE="HAND"))
    elif case == "mixed":
        other = prompt("Bravo", 9, (*SECOND[:-1], FIRST[0]))
    elif case == "duplicate_card":
        other = prompt("Bravo", 9, (*SECOND[:-1], SECOND[0]))
    elif case == "duplicate_slot":
        other[-1] = other[-1].replace("Entities[4]", "Entities[3]")
    elif case == "wrong_owner":
        first[-1] = first[-1].replace("zone=HAND", "zone=HAND player=2")
    elif case == "extra_entity":
        other[-1] = other[-1].replace("zone=HAND", "zone=HAND id=11")
    elif case == "skipped_slot":
        first[2] = first[2].replace("Entities[0]", "Entities[5]")
    elif case == "repeated_input":
        first.insert(0, mulligan("Alpha", "INPUT"))
    elif case == "incomplete":
        other.pop()
    elif case == "reentry":
        base.append(mulligan("Alpha", "DONE"))
    elif case == "next_game":
        base += [*first, *other, *opening()]
        first, other = first[1:], other[1:]
    game = consume([*base, *first, *other, send(99 if case == "wrong_ack" else 7)])
    unbound(snapshot(*game))


@pytest.mark.parametrize("change", [
    pytest.param([record("TAG_CHANGE Entity=3 tag=FIRST_PLAYER value=1")], id="two_starters"),
    pytest.param([record("PlayerID=2, PlayerName=Alpha", "DebugPrintGame")], id="conflicting_metadata"),
    pytest.param([record("id=9 Player=Alpha EntitiesCount=0", "DebugPrintEntitiesChosen")], id="wrong_receipt"),
    pytest.param(offer(9, "Bravo", SECOND, 5), id="repeated_offer"),
    pytest.param(offer(12, "Bravo", SECOND, 5), id="new_offer"),
    pytest.param([move(11, "DECK"), move(11, "HAND")], id="hand_reentry"),
    pytest.param([record(f"TAG_CHANGE Entity=11 tag=CONTROLLER value={pid}") for pid in (1, 2)],
                 id="control_reverted"),
    pytest.param([mulligan("Bravo", "WAITING")], id="phase_advanced"),
    pytest.param([mulligan("SomeoneElse", "INPUT")], id="extra_input"),
    pytest.param([mulligan("Bravo", "DONE"), mulligan("Bravo", "INPUT")], id="reselect"),
    pytest.param([mulligan("Alpha", "DONE"), mulligan("Alpha", "INPUT")], id="local_reselect"),
    pytest.param([send(99)], id="previous_invalid_ack"),
])
def test_late_conflicts_invalidate_the_pair_before_submission(change):
    game = consume([*opening(), *prompt("Alpha", 7, FIRST), *prompt("Bravo", 9, SECOND), *change, send(7)])
    unbound(snapshot(*game))


def receipt(count=1):
    return record(f"id=9 Player=Bravo EntitiesCount={count}", "DebugPrintEntitiesChosen")


def selected(eid, index=0):
    return record(f"Entities[{index}]=[entityName=Card id={eid} zone=HAND]", "DebugPrintEntitiesChosen")


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("case", [
    "prior_send", "prior_receipt", "legacy_id", "foreign_selection", "missing_selection",
    "wrong_slot", "repeat_selection", "bad_owner", "misparsed_id", "wrong_zone", "unproven_draw",
])
async def test_contradictory_evidence_cannot_expose_the_other_hand(power, case, batch):
    before = opening()
    offers = [*prompt("Alpha", 7, FIRST), *prompt("Bravo", 9, SECOND)]
    after = []
    if case == "prior_send":
        before.append(send(7))
    elif case == "prior_receipt":
        before.append(record("id=9 Player=Alpha EntitiesCount=0", "DebugPrintEntitiesChosen"))
    elif case == "legacy_id":
        after.append(record("id=9 PlayerId=1 ChoiceType=MULLIGAN CountMin=0 CountMax=3", "DebugPrintChoices"))
    elif case == "foreign_selection":
        after = [receipt(), selected(6)]
    elif case == "missing_selection":
        after = [receipt()]
    elif case == "wrong_slot":
        after = [receipt(), selected(11, 1)]
    elif case == "repeat_selection":
        after = [receipt(2), selected(11), selected(11, 1)]
    else:
        descriptor = {"bad_owner": "id=11 zone=HAND player=-1", "misparsed_id": "id=6 zone=HAND player=1 id=11x",
                      "wrong_zone": "id=11 zone=PLAY", "unproven_draw": "id=11 zone=DECK"}[case]
        offers[-5] = offers[-5].replace("id=11 zone=HAND", descriptor)
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True
    lines = [*before, *offers, *after, send(9)]
    for chunk in (["".join(lines)] if batch else lines):
        with power.open("ab") as stream:
            stream.write(chunk.encode())
        await logs.poll()
        unbound(snapshot(logs.adapter, logs.modes))
    with power.open("ab") as stream:
        stream.write("".join(local_action()).encode())
    await logs.poll()
    assert set(snapshot(logs.adapter, logs.modes)["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}


def test_old_draw_descriptor_and_valid_receipt_do_not_block_submission():
    lines = opening()
    lines.extend([move(11, "DECK"), move(11, "HAND")])
    other = prompt("Bravo", 9, SECOND)
    other[2] = other[2].replace("zone=HAND", "zone=DECK player=2")
    game = consume([*lines, *prompt("Alpha", 7, FIRST), *other, receipt(2), selected(11), selected(12, 1), send(7)])
    assert set(snapshot(*game)["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}


def test_late_identity_does_not_retroactively_verify_a_missing_input():
    adapter, modes = consume([
        *opening(), *prompt("Alpha", 7, FIRST), *offer(9, "Bravo", SECOND, 5), send(7),
        record("PlayerID=2, PlayerName=Bravo", "DebugPrintGame"),
        mulligan("Alpha", "DONE"), mulligan("Bravo", "DONE"),
    ])
    unbound(snapshot(adapter, modes))
    for line in local_action():
        adapter.consume_power_line(line)
    snap = snapshot(adapter, modes)
    assert set(snap["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}
    held = snap["live_tracker"]["held_cards"]
    assert len(held) == 5 and all("arrival" not in card for card in held)
