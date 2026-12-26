"""Only confirmed public mini-HS plays become opponent observations."""

import pytest

from app.game import Card, GameState, apply_action, legal_actions
from app.sandbox.match import _PublicPlays, run_match


def spell(key, cid="BOLT"):
    return Card(cid, cid, cost=1, effects={"direct_damage"}, damage=1, instance_id=key)


def play_or_pass(state, legal):
    return next((i for i, action in enumerate(legal) if action.kind == "play"), 0)


def test_opponent_history_counts_two_original_copies_after_resolution_and_is_isolated():
    left = GameState(hand=[spell("x"), spell("y")], mana=4, match_id="seed", ranked_deck_id="truth")
    right = GameState(hand=[spell("z", "REPLY")], mana=4, ranked_deck_id="other-truth")
    seen = [[], []]

    def policy(seat):
        def choose(state, legal):
            assert not state.deck and state.match_id is None and state.ranked_deck_id is None
            seen[seat].append(tuple(state.opponent_played_cards))
            state.opponent_played_cards.append("FAKE")
            state.hand.clear()
            index = play_or_pass(state, legal)
            legal[index].card_id = "FORGED"
            return index
        return choose

    run_match(left, right, 2, policy(0), policy(1), mini_hs=True, public_history=True)
    assert seen[0][:3] == [(), (), ()]
    assert seen[0][3:] == [("REPLY",)]
    assert seen[1] and all(history == ("BOLT", "BOLT") for history in seen[1])
    assert left.match_id == "seed" and len(left.hand) == 2
    assert right.ranked_deck_id == "other-truth"


def test_rejected_generated_and_repeated_reveals_are_not_new_evidence():
    initial = GameState(hand=[spell("x")])
    history = _PublicPlays((initial, GameState()))
    action = next(a for a in legal_actions(initial) if a.kind == "play")
    resolved = apply_action(initial, action)
    history.record(0, action, initial)
    history.record(1, action, resolved)
    generated = GameState(hand=[spell("other")])
    generated_action = next(a for a in legal_actions(generated) if a.kind == "play")
    history.record(0, generated_action, apply_action(generated, generated_action))
    assert history.opponent_of(1) == history.opponent_of(0) == []
    history.record(0, action, resolved)
    history.record(0, action, resolved)
    assert history.opponent_of(1) == ["BOLT"]


def test_hidden_opponent_order_and_private_metadata_do_not_change_the_decision_view():
    def observe(reverse):
        cards = [spell("u", "SECRET_A"), spell("v", "SECRET_B")]
        left = GameState(deck=cards[::-1] if reverse else cards, match_id=str(reverse))
        right = GameState(hand=[spell("t")], ranked_deck_id=str(reverse))
        views = []

        def capture(state, legal):
            views.append((state, legal))
            return 0

        run_match(left, right, 1, lambda state, legal: 0, capture, mini_hs=True, public_history=True)
        assert len(views) == 1 and "SECRET" not in repr(views)
        return views

    assert observe(False) == observe(True)


@pytest.mark.parametrize("key", [None, "", "  ", "duplicate"])
def test_public_history_requires_distinct_original_instances_across_both_seats(key):
    left = GameState(hand=[spell("duplicate")])
    right = GameState(deck=[spell(key)])
    with pytest.raises(ValueError, match="instance IDs"):
        run_match(left, right, mini_hs=True, public_history=True)


def test_public_history_is_opt_in_and_only_supported_in_mini_hs():
    views = []

    def capture(state, legal):
        views.append(state)
        return 0

    left = GameState(hand=[spell(None)], match_id="legacy")
    right = GameState(hand=[spell(None)], ranked_deck_id="reference")
    run_match(left, right, 1, play_or_pass, capture, mini_hs=True)
    assert not views[0].opponent_played_cards
    assert views[0].match_id == "legacy" and views[0].ranked_deck_id == "reference"
    with pytest.raises(ValueError, match="mini_hs"):
        run_match(left, right, public_history=True)
