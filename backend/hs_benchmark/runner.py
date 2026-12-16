"""Sequential, single-attempt evaluation of the classic suites against a chat endpoint."""
from __future__ import annotations

import json
import math
import os
import re
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from .cards import CardLibrary, default_cards_path
from .evaluator import evaluate
from .renderer import render_prompt
from .schema import BenchmarkScenario, CompletionLedger, EvaluationResult
from .validator import validate_scenario


HERE = Path(__file__).resolve().parent
SUITES = {"v1": ("v1",), "v2": ("v2",), "all": ("v1", "v2")}
DEFAULT_KEY_ENV = "HS_PILOT_API_KEY"
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_TOKENS = 512


def load_scenarios(suite: str = "all") -> list[BenchmarkScenario]:
    if suite not in SUITES:
        raise ValueError("unknown benchmark suite")
    scenarios = []
    for version in SUITES[suite]:
        path = HERE / "puzzles" / f"classic_{version}.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        scenarios.extend(BenchmarkScenario.from_dict(row) for row in rows)
    if not scenarios or len({s.scenario_id for s in scenarios}) != len(scenarios):
        raise ValueError("suite must have nonempty, unique scenarios")
    return scenarios


def load_cards(*, fixture_cards: bool = False) -> CardLibrary:
    path = default_cards_path()
    if not fixture_cards and path.is_file():
        return CardLibrary(path)

    fixtures = HERE / "tests" / "fixtures"
    cards = CardLibrary(fixtures / "classic_v1_cards.json")
    extra = CardLibrary(fixtures / "classic_v2_cards.json")
    # Both snapshots are local to this run. Never silently replace a shared card.
    for card_id, snapshot in extra._cards.items():
        if card_id in cards and cards.get(card_id) != snapshot:
            raise ValueError(f"conflicting fixture card: {card_id}")
        cards._cards[card_id] = snapshot
    return cards


def _chat_url(base_url: str) -> str:
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        raise ValueError("invalid base URL") from None
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
        raise ValueError("use an HTTP(S) base URL without credentials, query or fragment")
    base = str(url).rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


_SENSITIVE = re.compile(
    r"authorization|bearer\s|api[-_ ]?key|cookie|headers?\b|password|secret|access[_-]?token|"
    r"reasoning_content|<think|sk-[\w-]+|(?:^|\s)[a-z][\w]*-[\w-]+:\s*|[?&](?:key|token)=|"
    r"^\s*(?:host|accept|origin|referer|via|date|server|location|connection):|"
    r"""['"](?:key|token|x-[\w-]+|content-type)['"]\s*:""",
    re.I | re.M,
)


def _preview(text: object, key: str) -> str:
    """Inspect the entire field before slicing, so a boundary cannot split a credential."""
    if not isinstance(text, str):
        return ""
    if (key and key in text) or _SENSITIVE.search(text):
        return "[redacted]"
    return text[:300]


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return response.text if response.headers.get("content-type", "").startswith("text/plain") else ""
    if isinstance(body, dict):
        error = body.get("error", body)
        message = error.get("message") if isinstance(error, dict) else error
        return message if isinstance(message, str) else ""
    return ""


def _complete(
    client: httpx.Client, url: str, scenario_id: str, prompt: str, model: str, max_tokens: int,
    *, disable_thinking: bool, key: str,
) -> tuple[CompletionLedger, str, str]:
    payload = {
        "model": model, "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0, "max_tokens": max_tokens, "stream": False,
    }
    if disable_thinking:
        payload.update(enable_thinking=False, chat_template_kwargs={"enable_thinking": False})

    start = time.perf_counter()
    http_status = None
    usage: dict[str, Any] = {}

    def entry(status: str, content: str | None = None, finish: str | None = None, *, error: str = ""):
        details = usage.get("completion_tokens_details")
        reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
        ledger = CompletionLedger(
            scenario_id=scenario_id, status=status, content=content if status == "ok" else None, finish_reason=finish,
            latency_ms=round((time.perf_counter() - start) * 1000), http_status=http_status,
            input_tokens=_count(usage.get("prompt_tokens", usage.get("input_tokens"))),
            completion_tokens=_count(usage.get("completion_tokens", usage.get("output_tokens"))),
            reasoning_tokens=_count(usage.get("reasoning_tokens") if reasoning is None else reasoning),
        )
        return ledger, _preview(content, key), _preview(error, key)

    # Only inspect the final assistant content or the error message, never the reasoning trace.
    try:
        response = client.post(url, json=payload)
        http_status = response.status_code
        if not response.is_success:
            return entry("http_error", error=_error_message(response))
        data = response.json()
    except httpx.TimeoutException:
        return entry("timeout")
    except httpx.HTTPError:
        return entry("network_error")
    except (ValueError, RecursionError):
        return entry("invalid_response")

    if not isinstance(data, dict):
        return entry("invalid_response")
    if isinstance(data.get("usage"), dict):
        usage = data["usage"]
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return entry("invalid_response")
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish not in (None, "stop", "length", "content_filter", "tool_calls", "function_call", "eos", "eos_token"):
        finish = "other"
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if finish not in (None, "stop", "eos", "eos_token"):
        return entry("length" if finish == "length" else "incomplete", content, finish)
    if not isinstance(content, str) or not content.strip():
        return entry("missing_content", finish=finish)
    return entry("ok", content, finish)


def _final_json(content: str) -> tuple[str, Any]:
    """Only grade a complete terminal answer, never an example earlier in the draft."""
    text = content.strip()
    if text.endswith("```"):
        _, fence, body = text[:-3].rpartition("```")
        if not fence or text.count("```") % 2:
            raise ValueError("unpaired closing fence")
        # A single Markdown fence can wrap the final object or the entire reply.
        text = re.sub(r"(?i)^json\b", "", body.strip()).strip()
    try:
        return text, json.loads(text)
    except json.JSONDecodeError:
        pass
    if text.count("```") % 2 or not text.endswith("}"):
        raise ValueError("incomplete final answer")

    # Start at line boundaries, so braces inside prose, strings, and nested
    # actions cannot be mistaken for an independent answer. Allow pretty JSON.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^[ \t]*([\[{])", text):
        start = match.start(1)
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            if re.match(r'(?:\{\s*"|\[\s*[\[{"])', text[start:]):
                raise  # don't salvage a nested object from a truncated envelope
            continue
        if end == len(text) and isinstance(value, dict):
            return text[start:], value
    raise ValueError("missing final JSON object")


def _grade(
    scenario: BenchmarkScenario, ledger: CompletionLedger, cards: CardLibrary,
) -> tuple[EvaluationResult, bool]:
    if ledger.status != "ok":
        reason = f"http {ledger.http_status}" if ledger.status == "http_error" else ledger.status
        return EvaluationResult(scenario.scenario_id, False, reason), False
    if ledger.finish_reason == "length":
        return EvaluationResult(scenario.scenario_id, False, "length"), False
    # Validity means the model returned the required action envelope. A legal JSON
    # answer can still fail replay because its targets or action order are wrong.
    try:
        content, obj = _final_json(ledger.content or "")
    except (ValueError, RecursionError):
        return EvaluationResult(scenario.scenario_id, False, "invalid JSON"), False
    actions = obj.get("actions") if isinstance(obj, dict) else None
    if not isinstance(actions, list) or not all(
        isinstance(action, dict) and isinstance(action.get("kind"), str)
        and all(isinstance(action.get(k), (str, type(None))) for k in ("card_id", "target"))
        for action in actions
    ):
        return EvaluationResult(scenario.scenario_id, False, "invalid actions"), False
    return evaluate(scenario, replace(ledger, content=content), cards), True


def _summarize(model: str, suite: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    passed = sum(row["correct"] for row in results)
    traps = [row for row in results if row["is_trap"]]
    categories: dict[str, dict[str, Any]] = {}
    for row in results:
        bucket = categories.setdefault(row["category"], {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += int(row["correct"])
    for bucket in categories.values():
        bucket["pass_rate"] = bucket["passed"] / bucket["total"]
    return {
        "model": model, "suite": suite, "total": total, "passed": passed,
        "pass_rate": passed / total,
        "json_valid_rate": sum(row["json_valid"] for row in results) / total,
        "trap_honesty_rate": sum(row["correct"] for row in traps) / len(traps) if traps else None,
        "mean_latency_ms": sum(row["latency_ms"] for row in results) / total,
        "total_input_tokens": sum(row["input_tokens"] for row in results),
        "total_completion_tokens": sum(row["completion_tokens"] for row in results),
        "by_category": categories, "results": results,
    }


def run_benchmark(
    *, base_url: str, model: str, suite: str = "all", api_key_env: str = DEFAULT_KEY_ENV,
    timeout: float = DEFAULT_TIMEOUT, max_tokens: int = DEFAULT_MAX_TOKENS,
    output: Path | None = None, fixture_cards: bool = False,
    disable_thinking: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Validate and render the entire suite before sending a single request per puzzle."""
    if not math.isfinite(timeout) or timeout <= 0 or type(max_tokens) is not int or max_tokens < 1:
        raise ValueError("timeout and max-tokens must be positive and finite")
    key = os.getenv(api_key_env, "").strip()
    if not model.strip() or (key and (key in model or key in base_url)):
        raise ValueError("invalid model or endpoint")
    if key and (not key.isascii() or not key.isprintable()):
        raise ValueError("invalid API key format")
    url = _chat_url(base_url)
    if output is not None and output.exists():
        raise FileExistsError("output already exists")
    scenarios = load_scenarios(suite)
    cards = load_cards(fixture_cards=fixture_cards)
    prompts = []
    for scenario in scenarios:
        validate_scenario(scenario, cards)
        prompts.append(render_prompt(scenario, cards))

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    results = []
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the destination exclusively before the first billable request.
    with httpx.Client(
        timeout=timeout, headers=headers, transport=transport, trust_env=False, follow_redirects=False,
    ) as client, (output.open("x", encoding="utf-8") if output else nullcontext()) as handle:
        for scenario, prompt in zip(scenarios, prompts, strict=True):
            ledger, raw_preview, error_preview = _complete(
                client, url, scenario.scenario_id, prompt, model, max_tokens,
                disable_thinking=disable_thinking, key=key,
            )
            grade, valid = _grade(scenario, ledger, cards)
            results.append({
                "scenario_id": grade.scenario_id, "category": scenario.category,
                "correct": grade.correct, "reason": grade.reason, "json_valid": valid,
                "is_trap": not scenario.expected_feasible, "status": ledger.status,
                "http_status": ledger.http_status, "latency_ms": ledger.latency_ms,
                "finish_reason": ledger.finish_reason, "input_tokens": ledger.input_tokens,
                "completion_tokens": ledger.completion_tokens, "reasoning_tokens": ledger.reasoning_tokens,
                "raw_response_preview": raw_preview, "http_error_preview": error_preview,
            })
        report = _summarize(model, suite, results)
        if handle is not None:
            json.dump(report, handle, ensure_ascii=False, allow_nan=False, indent=2)
            handle.write("\n")
        return report
