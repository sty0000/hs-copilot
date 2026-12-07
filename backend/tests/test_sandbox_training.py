from __future__ import annotations

import json

import pytest

from app.game.engine import Action, Card, GameState, legal_actions
from app.sandbox.match import MockModel, StrategyPolicy, run_batch, run_match
from app.training.pipeline import (
    build_multi_task_dataset,
    evaluate_predictions,
    export_gguf,
    qlora_config,
    register_model,
    split_by_group,
    train,
)


class PassPolicy:
    def __init__(self):
        self.players = []

    def choose_action(self, state, legal):
        self.players.append(state.current_player)
        return next(index for index, action in enumerate(legal) if action.kind == "pass")


def test_match_alternates_players_and_only_records_legal_action_indices():
    policy_a, policy_b = PassPolicy(), PassPolicy()
    match = run_match(GameState(), GameState(), max_turns=2,
                      policy_a=policy_a, policy_b=policy_b)
    assert [entry["player"] for entry in match.trajectory] == ["A", "B", "A", "B"]
    assert all(entry["action"]["kind"] == "pass" for entry in match.trajectory)
    assert all(0 <= entry["legal_action_index"] < entry["legal_action_count"]
               for entry in match.trajectory)
    assert match.winner == "draw"


def test_model_policy_and_strategy_policy_run_headless_game():
    state_a = GameState(mana=2, hand=[Card("A-hit", "A hit", 1, attack=2, effects={"direct_damage"}, damage=2)])
    state_b = GameState(mana=2, hand=[Card("B-hit", "B hit", 1, attack=3, effects={"direct_damage"}, damage=3)])
    match = run_match(state_a, state_b, max_turns=1,
                      policy_a=StrategyPolicy("快攻"), policy_b=MockModel("play"))
    assert [entry["player"] for entry in match.trajectory] == ["A", "B"]
    assert match.trajectory[0]["action"]["target"] == "enemy_hero"
    assert match.trajectory[1]["action"]["target"] == "enemy_hero"
    assert match.trajectory[-1]["hero_health"] < 30
    assert match.trajectory[-1]["opponent_health"] < 30


def test_invalid_policy_index_is_rejected():
    with pytest.raises(ValueError, match="illegal action index"):
        run_match(GameState(), policy_a=lambda state, legal: len(legal))


def test_batch_runs_ten_real_cpu_matches_and_reports_win_rates():
    result = run_batch(games=10, max_turns=3, policy_a=MockModel("pass"),
                       policy_b=StrategyPolicy("控场"))
    assert result["games"] == 10
    assert len(result["matches"]) == 10
    assert result["wins_a"] + result["wins_b"] + result["draws"] == 10
    assert 0 <= result["win_rate_a"] <= 1
    assert all(match["trajectory"] for match in result["matches"])


def test_split_connects_rows_by_both_match_and_deck_id():
    rows = [
        {"match_id": "m1", "deck_id": "d1"},
        {"match_id": "m2", "deck_id": "d1"},
        {"match_id": "m3", "deck_id": "d3"},
        {"match_id": "m4", "deck_id": "d4"},
    ]
    split = split_by_group(rows, train_ratio=0.5, val_ratio=0.25)
    groups = [set(split.train), set(split.val), set(split.test)]
    assert sum("match_id=m1" in group for group in groups) == 1
    assert sum("match_id=m2" in group for group in groups) == 1
    assert next(group for group in groups if "match_id=m1" in group) == next(
        group for group in groups if "match_id=m2" in group)


def test_multitask_build_merges_and_materializes_leakage_safe_splits(tmp_path):
    actions = [{"match_id": f"m{i}", "deck_id": f"d{i}", "state": {"turn": 1},
                "legal_actions": [{"kind": "pass"}], "action_index": 0,
                "action": {"kind": "pass"}} for i in range(12)]
    decks = [{"match_id": f"m{i}", "deck_id": f"d{i}", "deck": ["card"] * 30,
              "won": bool(i % 2)} for i in range(12)]
    result = build_multi_task_dataset(actions, decks, tmp_path / "all.jsonl",
                                      split_output_dir=tmp_path / "splits")
    assert result["records"] == 24
    assert result["actions"] == result["decks"] == 12
    assert sum(result["split_counts"].values()) == 24
    partitions = {}
    for name, filename in result["split_files"].items():
        records = [json.loads(line) for line in (tmp_path / "splits" / f"{name}.jsonl").read_text().splitlines()]
        for record in records:
            partitions.setdefault(record["deck_id"], set()).add(name)
    assert all(len(split_names) == 1 for split_names in partitions.values())


def test_evaluation_uses_only_labeled_action_examples_for_top1():
    metrics = evaluate_predictions([
        {"task": "action", "legal_actions": [{"kind": "pass"}],
         "prediction": 0, "action_index": 0},
        {"task": "action", "legal_actions": [{"kind": "pass"}], "prediction": 99},
    ])
    assert metrics["action_legal_rate"] == 0.5
    assert metrics["action_top1_accuracy"] == 1.0
    assert metrics["labeled_action_examples"] == 1


def test_deck_legality_and_4bit_backend_configs():
    metrics = evaluate_predictions([{"task": "deck", "deck": ["a", "a", "b"]}],
                                   valid_card_ids={"a", "b"}, max_deck_size=3)
    assert metrics["deck_legality_rate"] == 1.0
    assert qlora_config("unsloth")["load_in_4bit"] is True
    assert qlora_config("transformers")["quantization"]["bnb_4bit_quant_type"] == "nf4"


def test_training_dry_run_does_not_import_optional_training_stack(tmp_path, monkeypatch):
    dataset = tmp_path / "train.jsonl"
    dataset.write_text('{"task":"action"}\n', encoding="utf-8")
    original_import = __import__

    def guarded_import(name, *args, **kwargs):
        if name.split(".")[0] in {"unsloth", "transformers", "peft", "bitsandbytes", "trl", "datasets", "torch"}:
            raise AssertionError(f"dry-run imported optional dependency {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", guarded_import)
    summary = train(dataset, tmp_path / "model", backend="transformers", dry_run=True)
    assert summary["dry_run"] is True
    assert summary["dataset_sha256"]


def test_training_export_and_registry_refuse_silent_overwrite(tmp_path):
    dataset = tmp_path / "data.jsonl"
    dataset.write_text("{}\n", encoding="utf-8")
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    with pytest.raises(FileExistsError, match="training output"):
        train(dataset, model_dir, dry_run=False)
    gguf = tmp_path / "out.gguf"
    gguf.write_text("existing", encoding="utf-8")
    with pytest.raises(FileExistsError, match="GGUF artifact"):
        export_gguf(model_dir, gguf, converter="convert.py")

    artifact = tmp_path / "adapter"
    artifact.mkdir()
    registry = tmp_path / "registry.json"
    register_model("adapter", artifact, registry)
    with pytest.raises(FileExistsError, match="already registered"):
        register_model("adapter", model_dir, registry)
    assert json.loads(registry.read_text(encoding="utf-8"))["adapter"]["path"] == str(artifact)


def test_multitask_source_must_have_split_identity(tmp_path):
    with pytest.raises(ValueError, match="grouping fields"):
        build_multi_task_dataset(
            [{"state": {}, "action": {"kind": "pass"}}],
            [], tmp_path / "output.jsonl", split_output_dir=tmp_path / "split")
