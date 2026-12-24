import pytest

from app.game import Action, legal_actions
from hs_benchmark import mirror


def test_same_policy_same_results_in_real_arena():
    seen = set()

    def choose(name, state):
        seen.add(name)
        assert not state.deck
        return next((a for a in legal_actions(state) if a.kind != "pass"), None)

    report = mirror.mirror_report(choose, pairs=1, seed=17)
    assert seen == {"rules", "beam", "cvar"}
    assert len(report["decks"]) == 4
    assert report["policies"]["rules"]["games"] == 8
    assert all(row["unchanged"] == 8 for row in report["paired_deltas"])
    assert "matches" not in report


def test_illegal_action_does_not_become_pass():
    with pytest.raises(ValueError, match="illegal sandbox action"):
        mirror.mirror_report(lambda *_: Action("pass", attack=99), pairs=1, seed=1)


def _fake_tournament(agents, *, num_pairs, seed, **kwargs):
    name, opponent = agents
    assert num_pairs == 1 and seed == 3
    matches = []
    for i, deck in enumerate(mirror.predefined_decks()):
        for a, b in [(name, opponent), (opponent, name)]:
            matches.append({
                "agent_a": a, "agent_b": b, "seed": seed + i,
                "deck_a": deck, "deck_b": deck,
                "winner": {"rules": "A", "beam": "A" if a == name else "draw", "cvar": "B"}[name],
            })
    return {"matches": matches[::-1] if name == "beam" else matches}


def test_draws_and_paired_changes_ignore_record_order(monkeypatch):
    monkeypatch.setattr(mirror, "run_mirrored_tournament", _fake_tournament)
    report = mirror.mirror_report(lambda *_: None, pairs=1, seed=3)
    assert report["policies"]["beam"] == {
        "games": 8, "wins": 4, "draws": 4, "losses": 0, "win_rate": 0.5, "score_rate": 0.75,
    }
    first, second = report["paired_deltas"]
    assert first == {
        "before": "rules", "after": "beam", "games": 8, "improved": 4,
        "unchanged": 4, "regressed": 0, "score_delta": 0.25, "win_rate_delta": 0,
    }
    assert (second["improved"], second["regressed"], second["score_delta"]) == (4, 4, -0.25)


@pytest.mark.parametrize("error", ["missing", "duplicate", "seed", "deck", "winner"])
def test_reject_corrupt_schedule(monkeypatch, error):
    def corrupt(agents, **kwargs):
        result = _fake_tournament(agents, **kwargs)
        rows = result["matches"]
        if "beam" in agents:
            if error == "missing":
                rows.pop()
            elif error == "duplicate":
                rows.append(rows[0])
            elif error == "seed":
                rows[0]["seed"] = rows[1]["seed"] = 100
            elif error == "deck":
                rows[0]["deck_b"] = rows[-1]["deck_b"]
            else:
                rows[0]["winner"] = "unknown"
        return result

    monkeypatch.setattr(mirror, "run_mirrored_tournament", corrupt)
    with pytest.raises(ValueError, match="sandbox"):
        mirror.mirror_report(lambda *_: None, pairs=1, seed=3)
