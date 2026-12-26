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
    assert len(probe["excluded"]) + probe["eligible"] == puzzles["count"]
    assert sum(row["reason"] == "no_hand" for row in probe["excluded"]) == 2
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


@pytest.mark.parametrize("reason", ["prompt_too_long", "identical_prompts"])
def test_unusable_prompts_are_reported_outside_eligible_pairs(monkeypatch, reason):
    case = next(s for s in ab.load_scenarios() if s.scenario_id == "gnome_whirlwind")
    monkeypatch.setattr(ab, "load_scenarios", lambda: [case])
    if reason == "prompt_too_long":
        monkeypatch.setattr("hs_benchmark.gate_pairs.public_scene", lambda _: {"board": [{"name": "x" * 6000}]})
    else:
        original = ab.gate_pair
        monkeypatch.setattr(ab, "gate_pair", lambda key, state, routes, risks, texts, replies:
                            original(key, state, routes, risks, {}, replies))
    report, prompts = ab.compare()
    probe = report["partial_hand_probe"]
    assert probe["excluded"] == [{"case_id": case.scenario_id, "reason": reason}]
    assert probe["eligible"] == 0 and prompts == probe["paired"] == probe["attempts"] == []
    assert all(delta["accuracy_delta"] is None for delta in probe["deltas"])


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


def test_recall_separates_fixed_probes_from_eligible_pairs(tmp_path):
    path = tmp_path / "recall.json"
    args = ["--recall", "--output", str(path)]
    with pytest.raises(SystemExit):
        ab.main([*args, "--prompts", str(tmp_path / "prompts.json")])
    assert ab.main(args) == 0
    report = json.loads(path.read_bytes())
    assert report["schema"] == "planner-recall-v1"
    assert len(report["batches"]) == 3
    for batch in report["batches"]:
        assert [run["k"] for run in batch["runs"]] == [1, 3, 5]
        for run in batch["runs"]:
            for name, count, positive in [("original", 17, 14), ("fixed_partial", 11, 11)]:
                group = run[name]
                cases = group["cases"]
                assert len({r["case_id"] for r in cases}) == count
                assert group["positive"] == positive
                assert group["gate3_attempts"] == sum(r["gate3_attempted"] for r in cases)
                assert group["reachable_rate"] == sum(
                    r["lethal"] and any(r["wins"]) for r in cases) / positive
                assert group["top1_rate"] == sum(
                    r["lethal"] and r["wins"][0] for r in cases) / positive
                for row in cases:
                    assert 1 <= len(row["wins"]) == row["trace"]["returned"] <= run["k"]
                    assert row["gate"] in {"gate1", "gate2", "fallback"}
                    assert (row["gate"] == "fallback") == row["gate3_attempted"]
                    assert row["gate_hit"] == (row["wins"][row["chosen_line_id"]] == row["lethal"])
                for stage in ("search", "risk", "total"):
                    latency = group["latency_ms"][stage]
                    assert 0 <= latency["p50"] <= latency["p95"]
            probes = {row["case_id"]: row for row in run["fixed_partial"]["cases"]}
            assert set(probes) == set(ab.FIXED_PROBES)
            group = run["all_partial"]
            rows = {row["case_id"]: row for row in group["cases"]}
            assert len(rows) == group["count"] == 15
            assert rows.keys() - probes.keys() == {
                "divine_shield_charge", "draw_order", "spell_trigger_trap", "double_shield_trap"}
            assert all(rows[key] == row for key, row in probes.items())
            calls = [key for key, row in rows.items() if row["gate3_attempted"]]
            assert group["gate3_case_ids"] == calls
            assert group["gate3_attempts"] == len(calls)
            if run["k"] >= 3:
                for name in ("three_taunts_one_smite", "hoarder_mana_fork"):
                    assert any(probes[name]["wins"])
                    assert probes[name]["gate"] != "gate1"
    legacy = report["partial_hand_probe"]
    assert legacy["eligible"] == len(legacy["attempts"])
    assert not legacy["paired"]
    assert all(d["accuracy_delta"] is None for d in legacy["deltas"])


def test_empty_recall_has_no_rates_or_latency():
    group = ab._summarize([])
    assert group["count"] == 0
    assert group["reachable_rate"] is group["top1_rate"] is None
    assert group["latency_ms"]["total"] == {"p50": None, "p95": None}
