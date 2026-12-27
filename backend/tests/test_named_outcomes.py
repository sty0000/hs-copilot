"""Synthetic player metadata and PLAYSTATE records through the temporary watcher."""
import json
import sqlite3
from contextlib import closing

import pytest

from app.match_history import MatchHistory
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, opening, record
from test_live_outcomes import COMPLETE, consumer, power, tag
from test_mulligan_tracking import offer, ready_game, send


pytestmark = pytest.mark.asyncio
NAMES = ((1, "Alpha#1234"), (2, "Bravo#5678"))
ANON = "UNKNOWN HUMAN PLAYER"


def game(local, mappings=(), *, early=False):
    lines = opening()[:5]
    position = 1 if early else len(lines)
    lines[position:position] = [
        record(f"PlayerID={pid}, PlayerName={name}", "DebugPrintGame")
        for pid, name in mappings
    ]
    return [*lines, *entity(6, "OWN", CONTROLLER=local, ZONE="HAND", CARDTYPE="MINION"),
            *local_action()]


async def outcomes(power, *games):
    results = []
    logs = consumer(results)
    power.write_text("".join(
        "".join(lines + [COMPLETE]).replace("01:02:03", f"01:{minute:02}:03")
        for minute, lines in enumerate(games, 2)
    ), encoding="utf8")
    await logs.poll()
    return [outcome for _, outcome in results]


@pytest.mark.parametrize("local", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
async def test_terminal_order_cannot_identify_players(power, local, reverse):
    end = [tag("Alpha", "WON"), tag("Bravo", "LOST")]
    if reverse:
        end.reverse()
    assert await outcomes(power, game(local) + end) == ["unknown"]


@pytest.mark.parametrize("local,expected", [(1, "win"), (2, "loss")])
@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_explicit_metadata_resolves_unique_short_name(power, local, expected, early, reverse):
    end = [tag("Alpha", "WON"), tag("Bravo#5678", "LOST")]
    if reverse:
        end.reverse()
    assert await outcomes(power, game(local, NAMES, early=early) + end) == [expected]


@pytest.mark.parametrize("local", [1, 2])
async def test_shared_placeholder_does_not_bind_by_order(power, local):
    lines = game(local, ((1, ANON), (2, ANON)))
    assert await outcomes(power, lines + [tag(ANON, "WON")]) == ["unknown"]


async def test_placeholder_cannot_claim_remaining_player(power):
    lines = game(2, ((1, "Alpha"), (2, ANON)))
    assert await outcomes(power, lines + [tag("Alpha", "LOST"), tag(ANON, "WON")]) == ["unknown"]


async def test_real_metadata_after_placeholders_restores_identity(power):
    lines = game(2, ((1, ANON), (2, ANON), *NAMES))
    assert await outcomes(power, lines + [tag("Bravo", "WON")]) == ["win"]


@pytest.mark.parametrize("conflict", [
    ((1, "Alpha"), (2, "Alpha")),
    ((1, "Alpha#1234"), (2, "Alpha#5678")),
    ((1, "Alpha"), (1, "Bravo")),
])
async def test_conflict_does_not_misattribute_or_swallow_next_game(power, conflict):
    first = game(1, conflict) + [tag("Alpha", "LOST")]
    second = game(2) + [tag(3, "WON")]
    assert await outcomes(power, first, second) == ["unknown", "win"]


async def test_name_bindings_expire_at_game_boundary(power):
    first = game(1, NAMES) + [tag("Alpha", "WON")]
    second = game(1) + [tag("Alpha", "LOST")]
    assert await outcomes(power, first, second) == ["win", "unknown"]


@pytest.mark.parametrize("local", [1, 2])
async def test_numeric_player_entity_needs_no_name(power, local):
    assert await outcomes(power, game(local) + [tag(local + 1, "WON")]) == ["win"]


async def test_bracketed_entity_descriptor_keeps_explicit_player_id(power):
    explicit_entity = "[entityName=Bravo id=3 zone=PLAY zonePos=0 cardId= player=2]"
    assert await outcomes(power, game(2) + [tag(explicit_entity, "WON")]) == ["win"]


@pytest.mark.parametrize("ref", ["[id=3 id=2]", "[id=6]", "[entityName=Bravo]", "[id=3 player=1]"])
async def test_unverified_descriptor_cannot_claim_result(power, ref):
    assert await outcomes(power, game(2, NAMES) + [tag(ref, "WON")]) == ["unknown"]


@pytest.mark.parametrize("value", ["WON ", "4", "WON DEF CHANGE"])
async def test_native_spacing_and_numeric_state(power, value):
    assert await outcomes(power, game(1, NAMES) + [tag("Alpha", value)]) == ["win"]


async def test_recheck_alias_on_complete_after_late_metadata(power):
    lines = game(1, NAMES[:1]) + [tag("Alpha", "WON"),
                                  record("PlayerID=2, PlayerName=Alpha#5678", "DebugPrintGame")]
    assert await outcomes(power, lines) == ["unknown"]


async def test_named_turn_and_resources_use_the_same_binding(power):
    logs = consumer([])
    lines = game(2, NAMES, early=True) + [
        record("TAG_CHANGE Entity=Bravo tag=CURRENT_PLAYER value=1 "),
        record("TAG_CHANGE Entity=Bravo#5678 tag=RESOURCES value=7 "),
    ]
    power.write_text("".join(lines), encoding="utf8")
    await logs.poll()
    assert logs.adapter.state.current_player == "me" and logs.adapter.state.mana == 7


def mulligan_game(local_name, *, chosen=7, mixed=False):
    lines = [line.replace("TURN value=3", "TURN value=1") for line in opening()[:5]]
    for eid in range(6, 14):
        controller = 2 if eid < 9 or (eid == 9 and mixed) else 1
        lines.extend(entity(eid, "OWN" if controller == 2 else "", CONTROLLER=controller, ZONE="HAND"))
    return [
        *lines, *offer(7, local_name, (6, 7, 8)), *offer(9, ANON, (9, 10, 11, 12, 13), 5),
        record("TAG_CHANGE Entity=1 tag=TURN value=1"),
        record("id=9 Player=Alpha#1234 EntitiesCount=0", "DebugPrintEntitiesChosen"),
        send(7), record(f"id={chosen} Player=Bravo#5678 EntitiesCount=0", "DebugPrintEntitiesChosen"),
        *local_action(),
    ]


@pytest.mark.parametrize("local_name,chosen", [("Bravo#5678", 7), (ANON, 7)])
async def test_resolve_player_from_complete_offer_or_matching_receipt(power, local_name, chosen):
    lines = mulligan_game(local_name, chosen=chosen)
    assert await outcomes(power, lines + [tag("Alpha", "LOST "), tag("Bravo", "WON ")]) == ["win"]


async def test_unmatched_receipt_does_not_bind_anonymous_offer(power):
    assert await outcomes(power, mulligan_game(ANON, chosen=5) + [tag("Bravo", "WON")]) == ["unknown"]


async def test_mixed_offer_does_not_bind_by_first_card(power):
    lines = mulligan_game(ANON, mixed=True)
    assert await outcomes(power, lines + [tag("Alpha", "WON")]) == ["unknown"]


async def test_duplicate_choice_id_revokes_its_name_evidence(power):
    lines = mulligan_game(ANON) + offer(7, ANON, (6, 7, 8))
    assert await outcomes(power, lines + [tag("Bravo", "WON")]) == ["unknown"]


async def test_explicit_player_id_tag_supports_legacy_name(power):
    lines = game(1) + [record("TAG_CHANGE Entity=Alpha tag=ENTITY_ID value=2")]
    assert await outcomes(power, lines + [tag("Alpha", "LOST")]) == ["loss"]


@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
async def test_late_mapping_in_disk_log_is_private_and_idempotent(power, delivery):
    lines = game(2) + [tag("乙方", "TIED "), record("PlayerID=2, PlayerName=乙方#5678", "DebugPrintGame"), COMPLETE]
    raw = "".join(lines).encode()
    chunks = [raw]
    if delivery == "line":
        chunks = raw.splitlines(keepends=True)
    elif delivery == "partial":
        split = raw.index("乙方".encode()) + 1
        chunks = [raw[:split], raw[split:]]
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    with closing(sqlite3.connect(":memory:")) as db:
        history = MatchHistory(db)
        history.configure(True)
        for chunk in chunks:
            with power.open("ab") as stream:
                stream.write(chunk)
            await logs.poll()
            snapshot = state_snapshot(logs.adapter, logs.modes)
            assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
            assert "乙方" not in json.dumps(snapshot, ensure_ascii=False)
            if delivery == "repeat":
                assert await logs.poll() == 0
        assert [result for _, result in results] == ["tie"]
        restarted = consumer(results)
        restarted.adapter.tracker_only = True
        await restarted.poll()
        assert results[0] == results[1]
        for key, result in results:
            history.record(key, result)
        assert history.summary()["recent"] == ["tie"]
        assert "乙方" not in json.dumps(history.summary(), ensure_ascii=False)


async def test_short_name_matches_ignore_case_but_need_unique_owner(power):
    shared = ((1, "Alpha#1234"), (2, "alpha#5678"))
    assert await outcomes(power, game(1, shared) + [tag("Alpha", "WON")],
                          game(1, NAMES) + [tag("ALPHA", "WON")]) == ["unknown", "win"]


@pytest.mark.parametrize("intervening", [[], [record("TAG_CHANGE Entity=1 tag=TURN value=1")]])
async def test_conflict_before_send_never_exposes_other_hand(intervening):
    adapter, modes = ready_game()
    for line in [*offer(2, "Bravo", (11, 12, 13, 14), 4), *intervening,
                 record("PlayerID=2, PlayerName=Bravo", "DebugPrintGame"), send(2)]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, modes)
        assert not adapter.parse_error and adapter.awaiting_player
        assert not snapshot["hand"] and "PRIVATE_TEST" not in json.dumps(snapshot)


@pytest.mark.parametrize("key", ["FIRST_PLAYER", "CONTROLLER"])
async def test_unknown_player_tag_does_not_interrupt_numeric_settlement(power, key):
    lines = game(2) + [record(f"TAG_CHANGE Entity=Bravo tag={key} value=1"),
                       record("PlayerID=2, PlayerName=Bravo", "DebugPrintGame"), tag(3, "WON")]
    assert await outcomes(power, lines) == ["win"]


async def test_numeric_receipt_after_named_offer_does_not_interrupt_game():
    adapter, modes = ready_game()
    for line in [*offer(2, "Bravo", (6, 7, 8)), record("TAG_CHANGE Entity=1 tag=TURN value=1"),
                 record("id=2 Player=3 EntitiesCount=0", "DebugPrintEntitiesChosen"), send(2)]:
        adapter.consume_power_line(line)
        assert not adapter.parse_error
    assert set(state_snapshot(adapter, modes)["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}


@pytest.mark.parametrize("player", ["3", "Bravo"])
async def test_conflicting_receipt_cannot_bind_numeric_offer(player):
    adapter, modes = ready_game()
    for line in [record("PlayerID=2, PlayerName=Bravo", "DebugPrintGame"),
                 record(f"id=1 Player={player} EntitiesCount=0", "DebugPrintEntitiesChosen"), send(1)]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, modes)
        assert not adapter.parse_error and adapter.awaiting_player
        assert not snapshot["hand"] and "PRIVATE_TEST" not in json.dumps(snapshot)
