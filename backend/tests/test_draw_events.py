"""Only confirmed friendly deck-to-hand arrivals may highlight the overlay."""
import pytest

from app.game import StreamingStateAdapter
from test_live_logs import entity, local_action, opening, record
from test_mulligan_tracking import offer, ready_game, send
from test_tracker_roundtrip import move


def feed(adapter, *lines):
    for line in lines:
        adapter.consume_power_line(line)
        assert not adapter.parse_error


def reveal(eid, cid):
    return record(f"SHOW_ENTITY - Updating Entity={eid} CardID={cid}")


def test_live_draws_wait_for_identity_and_keep_repeated_copies_after_play():
    adapter = StreamingStateAdapter()
    feed(adapter, *opening(), *entity(7, "", CONTROLLER=2, ZONE="DECK"),
         *entity(8, "", CONTROLLER=2, ZONE="DECK"), *local_action(),
         move(5, "HAND"), reveal(5, "PRIVATE"), move(7, "HAND"), move(7, "HAND"))
    assert not adapter.recent_draws
    feed(adapter, reveal(8, "A"), move(8, "HAND"), move(8, "HAND"), move(8, "PLAY"),
         move(8, "HAND"), reveal(7, "A"), reveal(7, "A"))
    assert adapter.recent_draws == [{"seq": 1, "card_id": "A"}, {"seq": 2, "card_id": "A"}]
    feed(adapter, *entity(9, "TOKEN", CONTROLLER=2, ZONE="HAND", CREATOR=8))
    assert len(adapter.recent_draws) == 2
    feed(adapter, move(9, "DECK"), move(9, "HAND"))
    assert adapter.recent_draws[-1] == {"seq": 3, "card_id": "TOKEN"}
    before = adapter.draw_epoch
    feed(adapter, record("RESET_GAME"))
    assert adapter.draw_epoch > before and not adapter.recent_draws


@pytest.mark.parametrize("interrupt", [
    [move(7, "PLAY"), move(7, "HAND")],
    [record("CHANGE_ENTITY - Updating Entity=7 CardID=OTHER")],
    [record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=1")],
    [record("TAG_CHANGE Entity=7 tag=CONTROLLER value=1"),
     record("TAG_CHANGE Entity=7 tag=CONTROLLER value=2")],
])
def test_new_identity_never_backfills_an_old_arrival(interrupt):
    adapter = StreamingStateAdapter()
    feed(adapter, *opening(), *entity(7, "", CONTROLLER=2, ZONE="DECK"), *local_action(),
         move(7, "HAND"), *interrupt, reveal(7, "OTHER"))
    assert not adapter.recent_draws


def test_no_retroactive_highlights_from_perspective_binding_or_mulligan():
    adapter = StreamingStateAdapter()
    feed(adapter, *opening(), *entity(7, "", CONTROLLER=2, ZONE="DECK"), move(7, "HAND"),
         *local_action(), reveal(7, "A"))
    assert not adapter.recent_draws

    adapter, _ = ready_game()
    feed(adapter, *offer(2, 3, (6, 7, 8)), send(2), move(9, "HAND"),
         record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"), *local_action(),
         reveal(9, "NEXT"), move(10, "HAND"), reveal(10, "LAST"))
    assert adapter.recent_draws == [{"seq": 1, "card_id": "LAST"}]


def test_compact_draws_ignore_non_draws_and_reset_even_with_reused_match_id():
    adapter = StreamingStateAdapter()
    adapter.apply("GAME_START match_id=same")
    before = adapter.draw_epoch
    for event in [
        "DRAW player=opponent entity_id=9 card_id=PRIVATE", "DRAW entity_id=9 card_id=OTHER",
        "DRAW entity_id=8", "DRAW entity_id=7 card_id=UNKNOWN", "DRAW origin=generated card_id=G",
        "DRAW visible=false card_id=HIDDEN", "DRAW transformed=true card_id=TRANSFORMED",
        "DRAW creator=4 card_id=GENERATED", "DRAW copied_from_entity_id=11 card_id=COPY",
        "DRAW player=me controller=opponent card_id=CONFLICT",
        "GENERATE entity_id=6 card_id=G", "DRAW entity_id=6 card_id=G", "BOUNCE card_id=B",
    ]:
        adapter.apply(event)
    assert not adapter.recent_draws
    adapter.apply("SHUFFLE entity_id=6 card_id=G")
    adapter.apply("DRAW entity_id=6 card_id=G")
    adapter.apply("DRAW entity_id=6 card_id=G")
    adapter.apply("PLAY_CARD entity_id=6 card_id=G")
    assert adapter.recent_draws == [{"seq": 1, "card_id": "G"}]
    for i in range(12):
        adapter.apply(f"DRAW card_id=C{i}")
    exposed = adapter.recent_draws
    exposed[-1]["card_id"] = "MUTATED"
    assert adapter.recent_draws == [{"seq": i + 2, "card_id": f"C{i}"} for i in range(2, 12)]
    adapter.apply("GAME_START match_id=same")
    assert adapter.draw_epoch > before and not adapter.recent_draws
    adapter.apply("DRAW card_id=A")
    assert adapter.recent_draws == [{"seq": 1, "card_id": "A"}]
