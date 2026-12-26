"""Only resolved, named plays belong in the public match timeline."""

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, replay, start
from test_live_logs import entity, local_action, opening, power, record


def history(adapter):
    return state_snapshot(adapter, LogModeAdapter())["live_tracker"]["play_history"]


def test_interleaved_plays_keep_resolution_order_and_do_not_change_old_snapshots():
    # The local controller in opening() is 2. Replaying a bounced card is a new play.
    adapter = replay(
        start(6), move(6, "PLAY"), END, move(6, "HAND"),
        start(4), record("SHOW_ENTITY - Updating Entity=4 CardID=PUBLIC"), move(4, "PLAY"), END,
    )
    before = history(adapter)
    for line in [start(6), move(6, "PLAY"), END, record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")]:
        adapter.consume_power_line(line)
    assert adapter.state.game_over and not adapter.parse_error
    assert before == [
        {"turn": 3, "side": "me", "card_id": "OWN"},
        {"turn": 3, "side": "opponent", "card_id": "PUBLIC"},
    ]
    assert history(adapter) == [*before, before[0]]
    adapter.consume_power_line(record("CREATE_GAME"))
    assert history(adapter) == []


@pytest.mark.asyncio
async def test_split_log_commits_once_at_block_end_with_the_opening_turn(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())

    async def append(*lines):
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert not logs.adapter.parse_error
        return state_snapshot(logs.adapter, logs.modes)["live_tracker"]["play_history"]

    assert await append(*opening(), *local_action(), start(6)) == []
    assert await append(record("TAG_CHANGE Entity=1 tag=TURN value=4"), move(6, "PLAY")) == []
    first = {"turn": 3, "side": "me", "card_id": "OWN"}
    assert await append(END, start(4), move(4, "GRAVEYARD")) == [first]
    assert await append(record("SHOW_ENTITY - Updating Entity=4 CardID=SPELL")) == [first]
    assert await append(END) == [first, {"turn": 4, "side": "opponent", "card_id": "SPELL"}]
    assert await logs.poll() == 0
    assert len(history(logs.adapter)) == 2


@pytest.mark.parametrize("events", [
    [start(4), move(4, "PLAY"), END],
    [start(4), record("SHOW_ENTITY - Updating Entity=4 CardID=SECRET"), move(4, "SECRET"), END],
    [start(4), record("SHOW_ENTITY - Updating Entity=4 CardID=CANCELLED"), move(4, "HAND"), END,
     start(4), move(4, "PLAY"), END],
    [*entity(7, "POWER", CONTROLLER=2, ZONE="HAND", CARDTYPE="HERO_POWER"),
     start(7), move(7, "PLAY"), END],
])
def test_hidden_or_unconfirmed_names_and_hero_powers_stay_out(events):
    assert history(replay(*events)) == []


def test_compact_timeline_never_invents_the_first_turn_or_reuses_a_hidden_name():
    adapter = StreamingStateAdapter()
    for line in [
        "GAME_START match_id=first", "PLAY_CARD card_id=A player=me",
        "TURN_START turn=5 player=opponent", "DRAW player=opponent entity_id=8 card_id=PRIVATE",
        "PLAY_CARD player=opponent entity_id=8", "PLAY_CARD player=opponent card_id=PRIVATE zone=SECRET",
        "PLAY_CARD player=opponent card_id=PRIVATE visible=false",
        "CARD_PLAYED player=opponent card_id=B", "GAME_END match_id=first",
    ]:
        adapter.apply(line)
    assert history(adapter) == [
        {"turn": None, "side": "me", "card_id": "A"},
        {"turn": 5, "side": "opponent", "card_id": "B"},
    ]
    adapter.apply("GAME_START match_id=second")
    assert history(adapter) == []


@pytest.mark.parametrize("line", [
    "PLAY_CARD player=me controller=opponent card_id=PRIVATE zone=SECRET",
    "PLAY_CARD player=opponent controller=me card_id=PRIVATE",
    "CARD_PLAYED player=unknown card_id=PRIVATE",
    "PLAY_CARD player=opponent card_id=PUBLIC cardId=PRIVATE",
    "PLAY_CARD player=opponent card_id=PRIVATE card_type=HERO_POWER",
    "PLAY_CARD player=opponent card_id=PRIVATE zone=DECK",
])
def test_uncertain_compact_plays_are_not_public(line):
    adapter = StreamingStateAdapter()
    adapter.apply(line)
    assert not history(adapter) and not adapter.state.played_cards and not adapter.events


def test_live_block_cannot_borrow_a_compact_reveal_or_an_inferred_turn():
    adapter = replay(record("TAG_CHANGE Entity=1 tag=TURN value=0"), start(4),
                     "PLAY_CARD player=opponent card_id=PRIVATE entity_id=4", move(4, "PLAY"), END,
                     start(6), move(6, "PLAY"), END)
    assert history(adapter) == [{"turn": None, "side": "me", "card_id": "OWN"}]
    snapshot = history(adapter)
    snapshot[0]["card_id"] = "CHANGED"
    assert history(adapter)[0]["card_id"] == "OWN"


@pytest.mark.parametrize("play", [
    "PLAY_CARD entity_id=7 zone=SECRET",
    "PLAY_CARD entity_id=7",
    "PLAY_CARD entity_id=7 zone=SECRET player=me",
    "PLAY_CARD zone=SECRET",
])
def test_implicit_owner_cannot_publish_an_opponent_slot_or_unattributed_secret(play):
    adapter = StreamingStateAdapter()
    adapter.apply("DRAW player=opponent entity_id=7")
    before = state_snapshot(adapter, LogModeAdapter())
    adapter.apply(play + " card_id=PRIVATE")
    assert state_snapshot(adapter, LogModeAdapter()) == before
    slot = adapter.instances.cards[7]
    assert (slot.controller, slot.zone, slot.card_id) == ("opponent", "HAND", None)
    assert not adapter.state.played_cards and "PRIVATE" not in str(adapter.events)


def test_explicit_friendly_secret_and_legacy_public_play_remain_available():
    adapter = StreamingStateAdapter()
    adapter.apply("PLAY_CARD zone=SECRET controller=self card_id=MY_SECRET")
    adapter.apply("PLAY_CARD card_id=LOCAL")
    assert history(adapter) == [
        {"turn": None, "side": "me", "card_id": "MY_SECRET"},
        {"turn": None, "side": "me", "card_id": "LOCAL"},
    ]
