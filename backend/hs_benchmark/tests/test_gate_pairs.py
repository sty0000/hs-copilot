import json

import pytest

from app.game import Action, Card, CardCoverage, GameState, Route
from app.llm.ranking import RiskAnchors
from hs_benchmark.gate_pairs import gate_pair, parse_replies


def run_pair(replies=None, *, exact=False, card_id="A"):
    coverage = CardCoverage.EXACT if exact else CardCoverage.PARTIAL_PROXY
    state = GameState(mana=1, hand=[Card("A", "A", cost=1, coverage=coverage)])
    routes = [
        Route("play", [Action("play", card_id="A", description="play A")], 1.0),
        Route("pass", [], 0.0),
    ]
    risks = {i: RiskAnchors(r.score, 0, 0, 0, 0, False) for i, r in enumerate(routes)}
    return gate_pair("case", state, routes, risks, {card_id: "Draw a card."}, replies)


@pytest.fixture
def data():
    pair = run_pair()
    return {
        "model": "local-model",
        "responses": [
            {"case_id": "case", "arm": arm, "prompt": pair[arm]["prompt"],
             "status_code": 200, "finish_reason": "stop",
             "text": json.dumps({"choice_id": i, "play_around": False, "reason": "test"})}
            for i, arm in enumerate(("plain", "text"))
        ],
    }


def test_capture_and_replay(data):
    pair = run_pair()
    assert "Draw a card." not in pair["plain"]["prompt"]
    assert "Draw a card." in pair["text"]["prompt"]
    assert all(r["choice"] is None and r["status"] == "missing_reply" for r in pair.values())
    replay = run_pair(parse_replies(data))
    assert [replay[arm]["choice"] for arm in ("plain", "text")] == [0, 1]
    assert all(r["status"] == "gate3" for r in replay.values())


def test_no_text_and_gate_bypass():
    pair = run_pair(card_id="absent")
    assert pair["plain"]["prompt"] == pair["text"]["prompt"]
    for result in run_pair(exact=True).values():
        assert result == {"prompt": None, "choice": None, "status": "gate2"}


@pytest.mark.parametrize("text", ["离线 Mock", "{}", '{"choice_id":9,"play_around":true,"reason":"x"}'])
def test_fallback_is_never_a_choice(data, text):
    data["responses"][0]["text"] = text
    pair = run_pair(parse_replies(data))
    assert pair["plain"]["status"] == "invalid_schema"
    assert pair["plain"]["choice"] is None
    assert pair["text"]["choice"] == 1


def test_mismatch(data):
    data["responses"][0]["prompt"] += " "
    with pytest.raises(ValueError, match="prompt mismatch"):
        run_pair(parse_replies(data))


@pytest.mark.parametrize("changes,reason", [
    ({"finish_reason": "length"}, "truncated"),
    ({"finish_reason": None}, "unfinished"),
    ({"finish_reason": "content_filter"}, "unfinished"),
    ({"text": '{"choice_id":1,"choice_id":0,"play_around":false,"reason":"x"}'}, "invalid_schema"),
    ({"text": json.dumps({"choice_id": 0, "play_around": False, "reason": "a" * 4096})}, "response_too_long"),
    ({"status_code": 503}, "router_error"),
    ({"text": ""}, "invalid_schema"),
])
def test_replay_preserves_failures_even_for_parseable_json(data, changes, reason):
    data["responses"][0].update(changes)
    result = run_pair(parse_replies(data))
    assert result["plain"]["status"] == reason and result["plain"]["choice"] is None
    assert result["text"]["choice"] == 1


@pytest.mark.parametrize("change", [
    lambda d: d.update(model=" "),
    lambda d: d.update(model="local-mock"),
    lambda d: d.update(responses=[]),
    lambda d: d["responses"].pop(),
    lambda d: d["responses"].append(d["responses"][0]),
    lambda d: d["responses"][0].pop("prompt"),
    lambda d: d["responses"][0].pop("finish_reason"),
    lambda d: d["responses"][0].update(status_code=True),
    lambda d: d["responses"][0].update(text=None),
    lambda d: d["responses"][0].update(arm="other"),
    lambda d: d["responses"][0].update(case_id=" "),
])
def test_invalid_envelope(data, change):
    change(data)
    with pytest.raises(ValueError):
        parse_replies(data)
