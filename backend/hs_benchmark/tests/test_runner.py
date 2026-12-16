"""Offline contract tests. All completions are produced by HTTPX mock transports."""
import json
import logging
import secrets
from collections import Counter

import httpx
import pytest

from hs_benchmark import runner
from hs_benchmark.cards import CardLibrary
from hs_benchmark.engine_adapter import solve
from hs_benchmark.renderer import render_prompt
from scripts import run_hs_benchmark as cli


URL = "https://benchmark.invalid"
MODEL = "deepseek-flash"
EMPTY = '{"actions":[]}'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("runner tests must never send a real HTTP request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("HS_PILOT_API_KEY", raising=False)


@pytest.fixture(scope="module")
def answers():
    cards = runner.load_cards(fixture_cards=True)
    result = {}
    for scenario in runner.load_scenarios():
        solution = solve(scenario, cards)
        actions = [
            {"kind": action.kind, "card_id": action.card_id, "target": action.target}
            for action in solution.actions
        ]
        result[render_prompt(scenario, cards)] = (scenario, json.dumps({"actions": actions}))
    assert len(result) == 17
    return result


def completion(content, finish="stop"):
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 4, "completion_tokens_details": {"reasoning_tokens": 1}},
    })


@pytest.mark.parametrize(("suite", "size", "traps"), [("v1", 5, 1), ("v2", 12, 2), ("all", 17, 3)])
def test_suite_and_combined_fallback_cards(suite, size, traps, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "default_cards_path", lambda: tmp_path / "absent.json")
    cards = runner.load_cards()
    assert isinstance(cards, CardLibrary)
    assert cards.get("CS2_147").name == "侏儒发明家"  # v1 only
    assert cards.get("EX1_012").name == "血法师萨尔诺斯"  # v2 only
    scenarios = runner.load_scenarios(suite)
    assert len(scenarios) == len({s.scenario_id for s in scenarios}) == size
    assert sum(not s.expected_feasible for s in scenarios) == traps
    assert all(render_prompt(s, cards) for s in scenarios)
    assert runner.load_scenarios("all") == runner.load_scenarios("v1") + runner.load_scenarios("v2")


def test_explicit_fixture_choice_does_not_read_the_local_card_file(tmp_path, monkeypatch):
    path = tmp_path / "cards_zhCN.json"
    path.write_text('[{"id":"custom","name":"local"}]', encoding="utf-8")
    monkeypatch.setattr(runner, "default_cards_path", lambda: path)
    assert "custom" in runner.load_cards()
    cards = runner.load_cards(fixture_cards=True)
    assert "custom" not in cards and "CS2_147" in cards and "EX1_012" in cards


def test_all_seventeen_solve_and_replay_with_exact_metrics(answers, tmp_path, monkeypatch, caplog):
    key = secrets.token_hex(24)
    monkeypatch.setenv("HS_PILOT_API_KEY", key)
    monkeypatch.setattr(runner, "default_cards_path", lambda: tmp_path / "absent.json")
    caplog.set_level(logging.DEBUG)
    seen = []

    def respond(request):
        assert request.method == "POST" and str(request.url) == URL + "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer " + key
        assert key.encode() not in request.content
        assert set(request.extensions["timeout"].values()) == {15.0}
        data = json.loads(request.content)
        assert data["model"] == MODEL and data["stream"] is False
        assert data["temperature"] == 0.0 and data["max_tokens"] == 512
        assert set(data) == {"model", "messages", "temperature", "max_tokens", "stream"}
        [message] = data["messages"]
        assert message["role"] == "user"
        scenario, content = answers[message["content"]]
        seen.append(scenario.scenario_id)
        return completion(content)

    path = tmp_path / "results" / "all.json"
    report = runner.run_benchmark(base_url=URL, model=MODEL, output=path, transport=httpx.MockTransport(respond))
    assert report["model"] == MODEL and report["suite"] == "all"
    assert report["total"] == report["passed"] == 17
    assert report["pass_rate"] == report["json_valid_rate"] == report["trap_honesty_rate"] == 1.0
    assert report["total_input_tokens"] == 187 and report["total_completion_tokens"] == 68
    scenarios = runner.load_scenarios()
    counts = Counter(s.category for s in scenarios)
    assert len(counts) == 11
    assert report["by_category"] == {
        name: {"total": n, "passed": n, "pass_rate": 1.0} for name, n in counts.items()
    }
    rows = report["results"]
    assert seen == [s.scenario_id for s in scenarios] == [r["scenario_id"] for r in rows]
    assert sum(r["is_trap"] for r in rows) == 3
    assert report["mean_latency_ms"] == sum(r["latency_ms"] for r in rows) / 17
    for row, s in zip(rows, scenarios, strict=True):
        assert row["category"] == s.category and row["correct"] and row["json_valid"]
        assert row["reason"] == ("legal lethal" if s.expected_feasible else "correct no-lethal result")
        assert row["finish_reason"] == "stop" and row["latency_ms"] >= 0 and row["reasoning_tokens"] == 1
        assert "content" not in row and "prompt" not in row
    raw = path.read_text(encoding="utf-8")
    assert json.loads(raw) == report
    assert key not in raw + caplog.text and "Authorization" not in raw


def test_mixed_failures_count_every_attempt_and_never_retry(answers):
    seen = []

    def respond(request):
        scenario, content = answers[json.loads(request.content)["messages"][0]["content"]]
        sid = scenario.scenario_id
        seen.append(sid)
        if sid == "spellpower_taunt":
            return completion(content, "length")  # Even a complete-looking answer was truncated.
        if sid == "divine_shield_charge":
            return httpx.Response(500, json={"choices": [{"message": {"content": content}}]})
        if sid == "draw_order":
            raise httpx.ReadTimeout("mocked timeout", request=request)
        if sid == "spell_trigger_trap":
            return completion('{"actions":[')
        if sid == "thalnos_topdeck":
            actions = json.loads(content)["actions"]
            actions[0], actions[1] = actions[1], actions[0]
            return completion(json.dumps({"actions": actions}))
        if sid == "double_shield_trap":
            return completion('{"actions":[{"kind":"attack","card_id":"EX1_021","target":"enemy_hero"}]}')
        return completion(content)

    report = runner.run_benchmark(
        model=MODEL, base_url=URL + "/v1/", fixture_cards=True, transport=httpx.MockTransport(respond),
    )
    assert seen == [s.scenario_id for s in runner.load_scenarios()]
    assert report["passed"] == 11 and report["pass_rate"] == 11 / 17
    assert report["json_valid_rate"] == 13 / 17
    assert report["trap_honesty_rate"] == 1 / 3
    assert report["total_input_tokens"] == 15 * 11 and report["total_completion_tokens"] == 15 * 4
    assert report["by_category"]["lethal_trap"] == {"total": 2, "passed": 1, "pass_rate": 0.5}
    assert report["by_category"]["deathrattle_sequence"] == {"total": 2, "passed": 1, "pass_rate": 0.5}
    rows = {r["scenario_id"]: r for r in report["results"]}
    assert {sid: r["reason"] for sid, r in rows.items() if not r["correct"]} == {
        "spellpower_taunt": "length", "divine_shield_charge": "http 500", "draw_order": "timeout",
        "spell_trigger_trap": "invalid JSON", "thalnos_topdeck": "not lethal",
        "double_shield_trap": "illegal action",
    }
    assert rows["spellpower_taunt"]["finish_reason"] == "length"
    assert rows["divine_shield_charge"]["http_status"] == 500
    assert rows["draw_order"]["http_status"] is None
    assert rows["thalnos_topdeck"]["json_valid"] and rows["double_shield_trap"]["json_valid"]


def test_malformed_envelopes_do_not_abort_or_credit_a_trap():
    replies = iter([
        httpx.Response(200, text="not JSON"), httpx.Response(200, json={"choices": []}),
        completion('{"actions":[{}]}'), completion('{"actions":"no"}'),
        httpx.Response(200, json={"choices": [{"message": {"reasoning_content": EMPTY}}]}),
    ])
    report = runner.run_benchmark(
        model="local", suite="v1", base_url=URL, fixture_cards=True,
        transport=httpx.MockTransport(lambda request: next(replies)),
    )
    assert report["passed"] == report["json_valid_rate"] == report["trap_honesty_rate"] == 0
    assert [r["reason"] for r in report["results"]] == [
        "invalid_response", "invalid_response", "invalid actions", "invalid actions", "missing_content",
    ]


def test_redirect_filtered_trap_and_missing_usage_do_not_break_the_batch():
    replies = iter([
        httpx.Response(307, headers={"Location": "https://elsewhere.invalid/v1/chat/completions"}),
        httpx.Response(200, json={"choices": [{"message": {"content": EMPTY}}]}),
        completion(EMPTY, finish="tool_calls"),
        completion(EMPTY, finish="content_filter"),
        httpx.Response(200, json={
            "choices": [{"message": {"content": EMPTY}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": -4, "completion_tokens": True, "completion_tokens_details": None},
        }),
    ])

    def respond(request):
        assert request.url.host == "benchmark.invalid"
        return next(replies)

    report = runner.run_benchmark(
        model=MODEL, suite="v1", base_url=URL, fixture_cards=True, transport=httpx.MockTransport(respond),
    )
    rows = report["results"]
    assert [r["reason"] for r in rows] == ["http 307", "not lethal", "incomplete", "incomplete", "not lethal"]
    assert rows[3]["is_trap"] and rows[3]["finish_reason"] == "content_filter"
    assert report["trap_honesty_rate"] == 0 and report["json_valid_rate"] == 2 / 5
    assert report["total_input_tokens"] == 22 and report["total_completion_tokens"] == 8


def test_cli_never_outputs_secrets_even_on_provider_echo(tmp_path, monkeypatch, caplog, capsys):
    key = secrets.token_hex(24)
    monkeypatch.setenv("BENCHMARK_TEST_KEY", key)
    caplog.set_level(logging.DEBUG)
    replies = iter([
        httpx.Response(500, text=key), httpx.ConnectError(key), completion(key),
        completion(EMPTY, finish=key), httpx.ReadTimeout(key),
    ])

    def respond(request):
        assert request.headers["authorization"] == "Bearer " + key
        assert str(request.url) == URL + "/v1/chat/completions"
        assert set(request.extensions["timeout"].values()) == {3.5}
        payload = json.loads(request.content)
        assert "thinking" not in payload and payload["enable_thinking"] is False
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert payload["max_tokens"] == 99 and payload["model"] == "local"
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    output = tmp_path / "custom" / "report.json"
    args = [
        "--suite", "v1", "--base-url", URL + "/v1/chat/completions", "--model", "local",
        "--api-key-env", "BENCHMARK_TEST_KEY", "--timeout", "3.5", "--max-tokens", "99",
        "--output", str(output), "--fixture-cards", "--disable-thinking",
    ]
    assert cli.main(args, transport=httpx.MockTransport(respond)) == 0
    capture = capsys.readouterr()
    text = output.read_text(encoding="utf-8")
    assert key not in text + capture.out + capture.err + caplog.text
    assert "BENCHMARK_TEST_KEY" not in text
    assert json.loads(capture.out)["total"] == 5
    rows = json.loads(text)["results"]
    assert rows[1]["reason"] == "network_error" and rows[3]["finish_reason"] == "other"
    assert not rows[3]["correct"]


def test_response_previews_are_bounded_and_never_copy_private_fields(monkeypatch):
    key = secrets.token_hex(24)
    monkeypatch.setenv("HS_PILOT_API_KEY", key)
    replies = iter([
        httpx.Response(200, json={"choices": [{"message": {
            "content": "答" * 350, "reasoning_content": "hidden reasoning",
        }, "finish_reason": "length"}], "usage": {"reasoning_tokens": 8}}),
        httpx.Response(503, json={"error": {"message": "错" * 350, "headers": {"X-Private": "hidden"}}},
                       headers={"X-Private": "hidden header"}),
        httpx.Response(401, text="Authorization: Bearer something-else"),
        completion("z" * 298 + key),
        completion(EMPTY),
    ])
    report = runner.run_benchmark(
        model=MODEL, suite="v1", base_url=URL, fixture_cards=True,
        transport=httpx.MockTransport(lambda req: next(replies)),
    )
    rows = report["results"]
    assert rows[0]["raw_response_preview"] == "答" * 300 and rows[0]["reasoning_tokens"] == 8
    assert rows[0]["reason"] == "length" and rows[0]["http_error_preview"] == ""
    assert rows[1]["http_error_preview"] == "错" * 300 and rows[1]["raw_response_preview"] == ""
    assert rows[2]["http_error_preview"] == rows[3]["raw_response_preview"] == "[redacted]"
    assert rows[4]["raw_response_preview"] == EMPTY
    assert not any(t in json.dumps(report) for t in ("hidden", "Authorization", "something-else", key[:20]))


@pytest.mark.parametrize("flags", [[], ["--disable-thinking"]])
def test_cli_thinking_controls_only_on_request(flags, tmp_path):
    def respond(request):
        data = json.loads(request.content)
        extras = {k: v for k, v in data.items() if k not in {"model", "messages", "temperature", "max_tokens", "stream"}}
        assert extras == ({"enable_thinking": False, "chat_template_kwargs": {"enable_thinking": False}} if flags else {})
        return completion(EMPTY)

    args = ["--base-url", URL, "--model", MODEL, "--suite", "v1", "--fixture-cards",
            "--output", str(tmp_path / "out.json"), *flags]
    assert cli.main(args, transport=httpx.MockTransport(respond)) == 0


def test_cli_default_path_and_existing_file_prevents_requests(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    seen = []

    def respond(request):
        assert "authorization" not in request.headers
        seen.append(request)
        return completion(EMPTY)

    args = ["--base-url", URL, "--model", MODEL, "--fixture-cards"]
    assert cli.main(args, transport=httpx.MockTransport(respond)) == 0
    path = tmp_path / "experiments/v2/benchmark-eval/all_deepseek-flash.json"
    original = path.read_bytes()
    report = json.loads(original)
    assert report["total"] == len(seen) == 17
    assert report["passed"] == 3 and report["trap_honesty_rate"] == 1
    assert report["json_valid_rate"] == 1 and report["pass_rate"] == 3 / 17
    assert cli.default_output("v2", "vendor/model").parent == path.parent
    with pytest.raises(SystemExit) as err:
        cli.main(args, transport=httpx.MockTransport(respond))
    assert err.value.code == 2 and "already exists" in capsys.readouterr().err
    assert path.read_bytes() == original and len(seen) == 17


@pytest.mark.parametrize("invalid", [
    {"timeout": 0}, {"timeout": float("nan")}, {"max_tokens": 0}, {"max_tokens": 2.5},
    {"suite": "v3"}, {"base_url": "https://user:pass@benchmark.invalid/v1"},
    {"base_url": URL + "?key=bad"}, {"model": " "},
])
def test_invalid_options_fail_before_writing_or_sending(tmp_path, invalid):
    target = tmp_path / "unused.json"
    options = {"base_url": URL, "model": MODEL, "output": target, "fixture_cards": True, **invalid}
    with pytest.raises(ValueError):
        runner.run_benchmark(**options, transport=httpx.MockTransport(lambda req: pytest.fail("unexpected request")))
    assert not target.exists()


@pytest.mark.parametrize("style", ["plain", "fenced", "draft", "draft_fenced", "whole_fence", "pretty"])
def test_final_answer_replays_all_frozen_puzzles(answers, style):
    def respond(request):
        _, answer = answers[json.loads(request.content)["messages"][0]["content"]]
        if style == "pretty":
            answer = json.dumps(json.loads(answer), indent=2)
        if style in ("fenced", "draft_fenced"):
            answer = "```json\n" + answer + "\n```"
        if style not in ("plain", "fenced"):
            answer = '上界: {x} {未闭合\n步骤: {"提醒":"}"}\n结论: 按末行判定\n' + answer
        if style == "whole_fence":
            answer = "```\n" + answer + "\n```"
        return completion(answer)

    report = runner.run_benchmark(base_url=URL, model=MODEL, fixture_cards=True,
                                  transport=httpx.MockTransport(respond))
    assert report["total"] == report["passed"] == 17
    assert report["json_valid_rate"] == report["trap_honesty_rate"] == 1
    assert sum(r["is_trap"] for r in report["results"]) == 3


@pytest.mark.parametrize(("text", "status", "reason"), [
    ('草稿\n{"actions":[', "ok", "invalid JSON"),
    (EMPTY + '\n{"actions":[{"kind":"attack"}', "ok", "invalid JSON"),
    ('{"wrapper":\n' + EMPTY, "ok", "invalid JSON"),
    ('草稿\n```json\n' + EMPTY, "ok", "invalid JSON"),
    (EMPTY + '\n尾注', "ok", "invalid JSON"),
    (EMPTY + '\n{"actions":42}', "ok", "invalid actions"),
    (EMPTY + '\n{"other":1}', "ok", "invalid actions"),
    ('草稿\n' + EMPTY, "length", "length"),
])
def test_no_trap_credit_for_truncation_or_an_earlier_example(text, status, reason):
    cards = runner.load_cards(fixture_cards=True)
    trap = next(s for s in runner.load_scenarios() if not s.expected_feasible)
    ledger = runner.CompletionLedger(trap.scenario_id, status, 1, 1, 0, content=text,
                                     finish_reason="length" if status == "length" else "stop")
    grade, valid = runner._grade(trap, ledger, cards)
    assert not valid and not grade.correct and grade.reason == reason
    assert ledger.content == text


def test_last_answer_wins_over_a_valid_example_and_braces_in_strings():
    cards = runner.load_cards(fixture_cards=True)
    trap = next(s for s in runner.load_scenarios() if not s.expected_feasible)
    wrong = '{"actions":[{"kind":"attack","card_id":"{x}","target":"enemy_hero"}]}'
    for earlier, final, correct in ((wrong, EMPTY, True), (EMPTY, wrong, False)):
        text = f"示例\n{earlier}\n实际答案\n{final}"
        ledger = runner.CompletionLedger(trap.scenario_id, "ok", 1, 1, 0, content=text, finish_reason="stop")
        grade, valid = runner._grade(trap, ledger, cards)
        assert valid and grade.correct == correct
        assert ledger.content == text
