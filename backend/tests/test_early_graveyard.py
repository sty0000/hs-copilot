"""Evidence that predates the first usable local option must stay public and scoped."""
import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, start
from test_deck_control import control, deal, reference
from test_graveyard_moves import DECK, HAND, POWER, SUB, SUB_END, burn, show
from test_live_logs import entity, local_action, opening, power, record
from test_tracker_roundtrip import draw


T4 = record("TAG_CHANGE Entity=1 tag=TURN value=4")
GY = "ZONE value=GRAVEYARD"


def feed(adapter, *lines):
    for line in lines:
        adapter.consume_power_line(line)
        assert not adapter.parse_error


def snapshot(adapter):
    data = state_snapshot(adapter, LogModeAdapter())
    assert not any(private in json.dumps(data) for private in ("ENEMY_HIDDEN", "SECRET_DECK", "PRIVATE"))
    return data["live_tracker"]


def run(*events, early=False):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(adapter, *opening(), *(local_action() if early else []), *events)
    if not early:
        assert adapter.awaiting_player
        assert snapshot(adapter)["graveyard_history"] == []
        feed(adapter, *local_action())
    assert not adapter.awaiting_player
    return adapter


@pytest.mark.parametrize("controller,side", [(1, "opponent"), (2, "me")])
@pytest.mark.parametrize("source,marked,revealed", [
    ("HAND", False, True), ("DECK", False, True), ("DECK", True, False), ("DECK", True, True),
])
@pytest.mark.parametrize("early", [True, False])
def test_same_evidence_has_same_original_turn_and_side(controller, side, source, marked, revealed, early):
    delta = show(7, "PUBLIC", GY) if revealed else [move(7, "GRAVEYARD")]
    adapter = run(*entity(7, "PRIVATE", CONTROLLER=controller, ZONE=source),
                  start(1, "DECK_ACTION"), *(burn(7) if marked else []), *delta, END, T4, early=early)
    live = snapshot(adapter)
    assert live["turn_number"] == 4
    assert live["graveyard_history"] == [
        dict(turn=3, side=side, source=source, card_id="PUBLIC" if revealed else None,
             cause="burned" if marked else None)
    ]
    assert not any(live[k] for k in ("play_history", "death_history", "return_history", "recent_draws"))
    assert not adapter.opponent_evidence() and not adapter.state.own_drawn_cards


@pytest.mark.parametrize("markers", [
    [], burn(4), burn(5)[:1], [*burn(5), *burn(5)], [SUB, *burn(5), SUB_END],
    [burn(5)[0], record("    Info[1] = 5")],
])
def test_early_anonymous_departure_requires_one_direct_matching_marker(markers):
    adapter = run(POWER, *markers, move(5, "GRAVEYARD"), END)
    assert snapshot(adapter)["graveyard_history"] == []


@pytest.mark.parametrize("events", [
    [POWER, *burn(4), move(4, "GRAVEYARD"), END],
    [POWER, *show(5, "PRIVATE", "ZONE value=DECK"), move(5, "GRAVEYARD"), END],
    [POWER, move(5, "GRAVEYARD"), *show(5, "PRIVATE", GY), END],
    [POWER, *show(5, "PRIVATE", GY), *burn(5)],
    [POWER, start(1, "TRIGGER"), *show(5, "PRIVATE", GY), *burn(5), END],
    [start(4), *show(4, "PUBLIC", GY), END],
    [start(4), POWER, *show(4, "PUBLIC", GY), END, END],
])
def test_no_retroactive_name_or_self_play_on_incomplete_evidence(events):
    assert snapshot(run(*events))["graveyard_history"] == []


@pytest.mark.parametrize("name,flags", [
    ("UNKNOWN", []), ("UNKNOWN", ["SUPPRESS_MILL_ANIMATION value=1"]),
    ("PRIVATE", ["SUPPRESS_MILL_ANIMATION value=1"]),
])
def test_explicit_zone_is_independent_of_a_placeholder_or_masked_name(name, flags):
    adapter = run(POWER, *show(5, name, GY, *flags), END)
    assert snapshot(adapter)["graveyard_history"] == [DECK]


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("tags", [
    ["SUPPRESS_MILL_ANIMATION value=1", GY], [GY, "SUPPRESS_MILL_ANIMATION value=1"],
    ["ZONE value=DECK", GY], [GY, "ZONE value=HAND"],
])
def test_suppression_hides_a_face_but_disputed_zones_need_a_matching_burn(tags, marked):
    adapter = run(POWER, *show(5, "PRIVATE", *tags), *(burn(5) if marked else []), END)
    if marked:
        expected = [dict(DECK, cause="burned")]
    else:
        expected = [DECK] if tags.count(GY) == 1 and "SUPPRESS_MILL_ANIMATION value=1" in tags else []
    assert snapshot(adapter)["graveyard_history"] == expected


@pytest.mark.parametrize("early", [True, False])
def test_mass_loss_with_explicit_zones_and_suppressed_faces_is_not_a_burn(early):
    # Seventeen opponent deck departures within a nested POWER. The
    # suppression flags follow each zone and no burn metadata is present.
    cards = [line for eid in range(30, 47) for line in entity(eid, "", CONTROLLER=1, ZONE="DECK")]
    losses = [line for eid in range(30, 47)
              for line in show(eid, f"PRIVATE_{eid}", "CONTROLLER value=1", GY,
                               "SUPPRESS_MILL_ANIMATION value=1")]
    adapter = run(*cards, record("TAG_CHANGE Entity=1 tag=TURN value=20"),
                  start(1), POWER, *losses, END, END, early=early)
    live = snapshot(adapter)
    assert live["graveyard_history"] == [dict(DECK, turn=20)] * 17
    assert live["zone_counts"]["opponent_deck"] == 1
    assert not live["play_history"] and not adapter.opponent_evidence()


def test_late_binding_keeps_order_and_never_uses_current_control_or_repeats_a_row():
    adapter = run(*entity(7, "PRIVATE", CONTROLLER=2, ZONE="DECK"),
                  POWER, *show(4, "FIRST", GY), SUB, *show(5, "SECOND", GY), *burn(5), SUB_END,
                  *burn(7), move(7, "GRAVEYARD"), END,
                  record("TAG_CHANGE Entity=5 tag=CONTROLLER value=2"), T4)
    expected = [dict(HAND, card_id="FIRST"), dict(DECK, card_id="SECOND", cause="burned"),
                dict(DECK, side="me", cause="burned")]
    rows = snapshot(adapter)["graveyard_history"]
    assert rows == expected
    rows[0]["card_id"] = "EDITED"
    feed(adapter, *local_action())
    assert snapshot(adapter)["graveyard_history"] == expected
    feed(adapter, POWER, *show(6, "LAST", GY), END)
    assert snapshot(adapter)["graveyard_history"] == expected + [dict(HAND, turn=4, side="me", card_id="LAST")]


@pytest.mark.parametrize("reset", [[], [record("RESET_GAME")]])
def test_new_game_discards_early_rows_before_binding(reset):
    adapter = run(POWER, *show(5, "PREVIOUS", GY), *burn(5), END, *reset, *opening())
    assert snapshot(adapter)["graveyard_history"] == []


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("eid", [9, 63])
@pytest.mark.parametrize("late", [False, True])
def test_public_loss_depletes_only_the_friendly_copy(size, eid, late):
    adapter = StreamingStateAdapter()
    events = [start(1, "DECK_ACTION"), *burn(eid), *show(eid, "C3", GY), END, T4]
    live = deal(adapter, size, events, late, "PRIVATE")["live_tracker"]
    deck = live["remaining_deck"]
    lost = 4 if eid == 9 else 3
    expected = {f"C{i}" for i in range(lost, size)}
    assert deck["exact"] and deck["deck_size"] == deck["known_remaining"] == size - lost
    assert set(deck["depleted"]) == {f"C{i}" for i in range(lost)}
    assert {r["card_id"] for r in deck["cards"]} == expected
    assert {r["card_id"] for r in reference(adapter, size)} == expected
    assert all(r["next_draw"] == pytest.approx(1 / (size - lost)) for r in deck["cards"])
    assert not live["recent_draws"] and not adapter.opponent_evidence()


@pytest.mark.parametrize("events", [
    [move(9, "GRAVEYARD")],
    show(9, "C3", GY, "SUPPRESS_MILL_ANIMATION value=1"),
    show(9, "C3", "ZONE value=DECK", GY),
    [move(9, "GRAVEYARD"), *show(9, "C3", GY)],
    [record("CHANGE_ENTITY - Updating Entity=9 CardID=C3"), *show(9, "C3", GY)],
])
def test_burn_proof_alone_cannot_identify_original_for_draw_odds(events):
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, [POWER, *burn(9), *events, END], True)["live_tracker"]
    assert live["zone_counts"]["own_deck"] == 26
    assert not live["remaining_deck"]["exact"] and not live["draw_odds"]
    with pytest.raises(ValueError):
        reference(adapter, 30)


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("transfer", [True, False])
@pytest.mark.parametrize("timing", ["before", "after", "closed"])
def test_suppressed_name_cannot_change_exhausted_cards_or_estimates(timing, transfer, late):
    results = []
    for hidden in ["C3", "C4"]:
        adapter = StreamingStateAdapter()
        flag = "SUPPRESS_MILL_ANIMATION value=1"
        tags = {"before": [flag, GY], "after": [GY, flag], "closed": [GY]}[timing]
        events = [POWER, *burn(9), *show(9, hidden, *tags), END]
        if timing == "closed":
            events.append(record(f"TAG_CHANGE Entity=9 tag={flag}"))
        if transfer:
            events.append(control(9, 1))
        live = deal(adapter, 30, events, late)["live_tracker"]
        assert live["graveyard_history"] == [dict(DECK, side="me", cause="burned")]
        assert not live["remaining_deck"]["exact"] and not live["draw_odds"]
        assert not live["remaining_deck"]["depleted"]
        with pytest.raises(ValueError):
            reference(adapter, 30)
        results.append(live)
    assert results[0] == results[1]


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("hidden", [True, False])
def test_transformed_burn_keeps_reliable_original(late, hidden):
    adapter = StreamingStateAdapter()
    events = [*show(9, "C3"), record("CHANGE_ENTITY - Updating Entity=9 CardID=X"),
              POWER, *burn(9), *show(9, "X", GY),
              *([record("    tag=SUPPRESS_MILL_ANIMATION value=1")] if hidden else []), END]
    live = deal(adapter, 30, events, late)["live_tracker"]
    assert live["graveyard_history"] == [dict(DECK, side="me", cause="burned", card_id=None if hidden else "X")]
    assert live["remaining_deck"]["exact"]
    assert live["remaining_deck"]["depleted"] == ["C0", "C1", "C2", "C3"]
    assert len(reference(adapter, 30)) == 26


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("hand", [True, False])
def test_prior_copy_evidence_is_independent_of_the_loss_name(hand, late):
    adapter = StreamingStateAdapter()
    if hand:
        events = [*draw(9), record("CHANGE_ENTITY - Updating Entity=9 CardID=X"),
                  POWER, *show(9, "X", GY), END]
    else:
        events = [*show(9, "C3"), POWER, *burn(9), *show(9, "C3", GY, "SUPPRESS_MILL_ANIMATION value=1"), END]
    live = deal(adapter, 30, events, late)["live_tracker"]
    assert live["remaining_deck"]["exact"]
    assert live["remaining_deck"]["depleted"] == ["C0", "C1", "C2", "C3"]
    assert live["graveyard_history"][0]["card_id"] == ("X" if hand else None)


def test_late_suppression_updates_revision_without_mutating_previous_snapshot():
    adapter = run(POWER, *burn(5), *show(5, "VISIBLE", GY), END, early=True)
    previous = adapter.sync_revision()
    before = snapshot(adapter)
    feed(adapter, record("TAG_CHANGE Entity=5 tag=SUPPRESS_MILL_ANIMATION value=1"))
    assert adapter.sync_revision() > previous
    assert before["graveyard_history"][0]["card_id"] == "VISIBLE"
    assert snapshot(adapter)["graveyard_history"] == [dict(DECK, cause="burned")]


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("prior", [[*show(9, "C3"), T4], [POWER, *show(9, "C3"), END]])
def test_later_bare_burn_cannot_revoke_an_independent_name(prior, late):
    adapter = StreamingStateAdapter()
    events = [*prior, POWER, *burn(9), move(9, "GRAVEYARD"),
              record("TAG_CHANGE Entity=9 tag=SUPPRESS_MILL_ANIMATION value=1"), END]
    live = deal(adapter, 30, events, late)["live_tracker"]
    assert live["graveyard_history"][0]["card_id"] is None
    assert live["remaining_deck"]["depleted"] == ["C0", "C1", "C2", "C3"]
    assert len(reference(adapter, 30)) == 26


def test_suppressed_hand_loss_preserves_previous_turn_draw():
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, [*draw(9), T4, POWER, move(9, "GRAVEYARD"),
                             record("TAG_CHANGE Entity=9 tag=SUPPRESS_MILL_ANIMATION value=1"), END], False)["live_tracker"]
    assert live["graveyard_history"] == [dict(HAND, side="me", turn=4)]
    assert live["remaining_deck"]["depleted"] == ["C0", "C1", "C2", "C3"]


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("movement", [[move(9, "GRAVEYARD")], show(9, "C3", GY)])
def test_suppressed_split_reveal_in_current_effect_cannot_identify_copy(late, movement):
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, [POWER, *burn(9), *show(9, "C3"), *movement,
                             record("TAG_CHANGE Entity=9 tag=SUPPRESS_MILL_ANIMATION value=1"), END], late)["live_tracker"]
    assert live["graveyard_history"] == [dict(DECK, side="me", cause="burned")]
    assert not live["remaining_deck"]["exact"] and not live["draw_odds"]


@pytest.mark.parametrize("boundary", [[], [END, POWER], [SUB]])
@pytest.mark.parametrize("closed", [True, False])
def test_only_current_departure_can_be_suppressed(boundary, closed):
    finish = [SUB_END, END] if boundary == [SUB] else [END]
    suppression = [record("TAG_CHANGE Entity=5 tag=SUPPRESS_MILL_ANIMATION value=1")]
    tail = finish + suppression if closed else suppression + finish
    adapter = run(POWER, *show(5, "FIRST", GY), *boundary, move(5, "DECK"),
                  move(5, "GRAVEYARD"), *tail)
    assert snapshot(adapter)["graveyard_history"] == [dict(DECK, card_id="FIRST")]


@pytest.mark.parametrize("marked", [False, True])
def test_suppression_before_first_publication_cannot_feed_local_card_lookup(marked, monkeypatch):
    with TestClient(main.app) as client:
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        feed(main.adapter, *opening(), *entity(7, "PRIVATE", CONTROLLER=1, ZONE="DECK"), POWER,
             *show(5, "PRIVATE", GY), *(burn(5) if marked else []), *show(7, "VISIBLE", GY), END,
             record("TAG_CHANGE Entity=5 tag=SUPPRESS_MILL_ANIMATION value=1"), T4)

        def lookup(ids):
            assert set(ids) == {"VISIBLE"}
            return {"VISIBLE": {"name": "Visible", "cost": 1}}

        monkeypatch.setattr(main.store, "get_card_labels", lookup)
        assert client.get("/api/state").json()["live_tracker"]["faces"] == {}
        feed(main.adapter, *local_action())
        data = client.get("/api/state").json()
        expected = [dict(DECK, cause="burned" if marked else None)]
        assert data["live_tracker"]["graveyard_history"] == [*expected, dict(DECK, card_id="VISIBLE")]
        assert data["live_tracker"]["faces"] == lookup(["VISIBLE"])
        assert "PRIVATE" not in json.dumps(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "repeat", "partial"])
async def test_only_complete_public_departures_appear_on_first_local_option(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(lines, ready=False):
        data = "".join(lines).encode()
        chunks = data.splitlines(keepends=True) if delivery == "line" else [data]
        if delivery == "partial":
            chunks = [data[:-3], data[-3:]]
        for i, chunk in enumerate(chunks):
            with power.open("ab") as stream:
                stream.write(chunk)
            await logs.poll()
            assert not logs.adapter.parse_error
            if delivery == "repeat":
                assert await logs.poll() == 0
            data = state_snapshot(logs.adapter, logs.modes)
            assert data["tracker_only"] and data["analysis_request_id"] is None
            assert "PRIVATE" not in json.dumps(data) and "SECRET_DECK" not in json.dumps(data)
            if not ready or i < len(chunks) - 1:
                assert data["live_tracker"]["graveyard_history"] == []
        return data

    await append([*opening(), *entity(7, "PRIVATE", CONTROLLER=1, ZONE="DECK"),
                  POWER, *show(5, "VISIBLE", GY), *burn(5)])
    await append([move(7, "GRAVEYARD"), *burn(7), move(4, "GRAVEYARD"), END])
    pending = await append([T4])
    first = await append(local_action(), True)
    assert first["state_revision"] > pending["state_revision"]
    live = first["live_tracker"]
    assert live["graveyard_history"] == [dict(DECK, card_id="VISIBLE", cause="burned"),
                                         dict(DECK, cause="burned")]
    assert live["zone_counts"]["opponent_deck"] == 0 and not live["recent_draws"]
    assert not live["play_history"] and not first["completed_steps"]
    assert await logs.poll() == 0 and snapshot(logs.adapter)["graveyard_history"] == live["graveyard_history"]
