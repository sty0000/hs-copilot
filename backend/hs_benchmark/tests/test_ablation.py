import json
from types import SimpleNamespace

import pytest

from app.game.engine import Action, GameState, Route, legal_actions
from hs_benchmark import ablation as ab


@pytest.mark.parametrize("attrs", [{"game_over": True}, {"current_player": "opponent"}, {"current_player": "unknown"}])
def test_independent_replay_rejects_non_decisions(attrs):
    with pytest.raises(ValueError, match="invalid action"):
        ab._replay(GameState(**attrs), [legal_actions(GameState())[0]])


def test_fixed_suite_has_no_imputed_model_results(tmp_path):
    output = tmp_path / "scores.json"
    prompts = tmp_path / "requests.json"
    args = ["--output", str(output), "--prompts", str(prompts)]
    assert ab.main(args) == 0
    report = json.loads(output.read_bytes())
    puzzles = report["puzzles"]
    assert (puzzles["count"], puzzles["positive"]) == (17, 14)
    assert len({case["case_id"] for case in puzzles["cases"]}) == 17
    for delta in puzzles["deltas"]:
        diff = puzzles["correct"][delta["after"]] - puzzles["correct"][delta["before"]]
        assert delta["gains"] - delta["losses"] == diff
        assert delta["accuracy_delta"] == diff / 17
    probe = report["partial_hand_probe"]
    assert 0 < probe["baseline_correct"] <= probe["candidate_ceiling"] <= probe["eligible"]
    assert probe["choice_matters"] > 0
    assert probe["paired"] == [] and probe["declared_model"] is None
    assert all(d["accuracy_delta"] is None for d in probe["deltas"])
    records = json.loads(prompts.read_bytes())
    assert len(records) == 2 * probe["eligible"]
    for a, b in zip(records[::2], records[1::2], strict=True):
        assert set(a) == set(b) == {"case_id", "arm", "prompt"}
        assert a["arm"] == "plain" and b["arm"] == "text"
        assert a["case_id"] == b["case_id"] and a["prompt"] != b["prompt"]
        plain, text = [r["prompt"].split("\nScene:") for r in (a, b)]
        assert plain[1] == text[1]
        scene = json.loads(plain[1])
        assert set(scene) == {"turn", "mana", "hero_health", "hero_armor", "opponent_health",
                              "opponent_armor", "hand_count", "deck_remaining", "board", "opponent_board"}
        def without_text(prompt):
            candidates = json.loads(prompt.split("\nCandidates:")[1])
            for candidate in candidates:
                candidate.pop("unknown_card_text")
            return candidates
        assert without_text(plain[0]) == without_text(text[0])
    assert "mirror" not in report
    with pytest.raises(SystemExit):
        ab.main(args)
    assert json.loads(output.read_bytes()) == report


def test_only_matched_valid_replies_count_and_grading_uses_replay(monkeypatch):
    case = next(s for s in ab.load_scenarios() if s.scenario_id == "gnome_whirlwind")
    monkeypatch.setattr(ab, "load_scenarios", lambda: [case])
    _, requests = ab.compare()
    rows = [dict(r, status_code=200, finish_reason="stop",
                 text=json.dumps({"choice_id": i, "play_around": False, "reason": "test"}))
            for i, r in enumerate(requests)]

    def score():
        replies = ab.parse_replies({"model": "fixture", "responses": rows})
        return ab.compare(replies)[0]["partial_hand_probe"]

    probe = score()
    assert probe["paired"] == [{"case_id": case.scenario_id, "cvar": True, "plain": True, "text": False}]
    assert probe["deltas"][1]["accuracy_delta"] == -1
    rows[1]["text"] = "invalid"
    assert score()["paired"] == []
    for row in rows:
        row["case_id"] = "stale"
    with pytest.raises(ValueError, match="outside"):
        score()


def test_failed_arms_remain_visible_but_outside_the_paired_denominator(monkeypatch):
    cases = [s for s in ab.load_scenarios()
             if s.scenario_id in {"gnome_whirlwind", "strict_json", "burn_or_trade"}]
    monkeypatch.setattr(ab, "load_scenarios", lambda: cases)
    _, prompts = ab.compare()
    text = json.dumps({"choice_id": 0, "play_around": False, "reason": "test"})
    rows = [dict(r, status_code=200, finish_reason="stop", text=text) for r in prompts]
    rows[0]["finish_reason"] = "length"
    rows[3]["text"] = ""
    replies = ab.parse_replies({"model": "fixture", "responses": rows})
    probe = ab.compare(replies)[0]["partial_hand_probe"]
    assert probe["attempts"][0]["plain"] == "truncated"
    assert probe["attempts"][1]["text"] == "invalid_schema"
    assert [c["case_id"] for c in probe["paired"]] == [cases[2].scenario_id]
    assert all(delta["paired"] == 1 for delta in probe["deltas"])


def test_reject_illegal_empty_and_post_turn_lines():
    state = GameState(opponent_health=1, hero_power_available=True, hero_power_damage=1, mana=2)
    end, lethal = legal_actions(state)
    assert ab._replay(state, [lethal]) and not ab._replay(state, [end])
    for line in ([], [end, lethal], [lethal, end], [Action("attack", "fake")]):
        with pytest.raises(ValueError):
            ab._replay(state, line)


def test_routes_detect_planner_regressions_and_keep_verified_lethal(monkeypatch):
    state = GameState(opponent_health=1, hero_power_available=True, hero_power_damage=1, mana=2)
    end, lethal = legal_actions(state)
    candidates = [Route("unusable", [end, lethal], 99), Route("end", [end, end], 1),
                  Route("attack", [lethal], 0)]
    monkeypatch.setattr(ab, "plan_routes", lambda *args, **kwargs: candidates)
    with pytest.raises(ValueError, match="after pass"):
        ab._routes(state)
    candidates[:] = [Route("end", [end], 1), Route("attack", [lethal], 0)]
    routes = ab._routes(state)
    assert routes == candidates
    risks = {0: SimpleNamespace(j_risk=10), 1: SimpleNamespace(j_risk=0)}
    assert ab._risk_choice(state, routes, risks) == 1
    assert ab.choose("beam", state) == end
    assert ab.choose("cvar", state) == lethal
    candidates.clear()
    with pytest.raises(ValueError, match="no usable"):
        ab._routes(state)


def test_cli_does_not_overwrite_or_share_paths(tmp_path):
    path = str(tmp_path / "report.json")
    for args in (["--prompts", path], ["--mirror-pairs", "-1"]):
        with pytest.raises(SystemExit):
            ab.main(["--output", path, *args])
    assert not list(tmp_path.iterdir())
