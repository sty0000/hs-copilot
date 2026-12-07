from __future__ import annotations

import json

import pytest

from app.training.pipeline import (
    build_action_dataset,
    build_deck_dataset,
    evaluate_predictions,
    qlora_config,
    sha256_file,
    split_by_group,
    train,
)


def test_split_unions_shared_match_or_deck_across_partitions():
    rows = [
        {"match_id": "m1", "deck_id": "d1"},
        {"match_id": "m2", "deck_id": "d1"},
        {"match_id": "m3", "deck_id": "d3"},
        {"match_id": "m4", "deck_id": "d4"},
        {"match_id": "m5", "deck_id": "d5"},
    ]
    split = split_by_group(rows, train_ratio=.6, val_ratio=.2)
    memberships = {key: name for name, keys in (("train", split.train), ("val", split.val), ("test", split.test)) for key in keys}
    locations = {}
    for row in rows:
        partition = memberships[next(key for key in memberships if f"match_id={row['match_id']}" in key)]
        for field in ("match_id", "deck_id"):
            locations.setdefault(row[field], set()).add(partition)
    assert all(len(value) == 1 for value in locations.values())
    assert len(split.split_hash) == 64


def test_multitask_jsonl_and_manifest_hashes(tmp_path):
    source = [
        {"match_id": "m1", "deck_id": "d1", "state": {"turn": 1}, "action": {"kind": "pass"}, "legal_actions": [{"kind": "pass"}], "action_index": 0},
        {"match_id": "m2", "deck_id": "d2", "deck": [f"card-{index}" for index in range(30)]},
    ]
    actions = build_action_dataset(source, tmp_path / "actions.jsonl")
    decks = build_deck_dataset(source, tmp_path / "decks.jsonl")
    assert actions["records"] == decks["records"] == 1
    assert actions["sha256"] == sha256_file(actions["path"])
    assert json.loads((tmp_path / "actions.jsonl").read_text(encoding="utf-8"))["task"] == "action"
    assert json.loads((tmp_path / "decks.jsonl").read_text(encoding="utf-8"))["task"] == "deck"


def test_dry_run_validates_q_lora_without_importing_training_stack(tmp_path, monkeypatch):
    dataset = tmp_path / "data.jsonl"
    dataset.write_text('{"task":"action"}\n', encoding="utf-8")
    monkeypatch.setitem(__import__("sys").modules, "torch", None)
    result = train(dataset, tmp_path / "model", backend="unsloth", dry_run=True)
    assert result["dry_run"] is True
    assert result["config"]["base_model"] == "Qwen3.5-4B"
    assert qlora_config("transformers")["load_in_4bit"] is True


def test_validation_metrics_check_legal_index_top1_and_deck_legality():
    result = evaluate_predictions([
        {"task": "action", "legal_actions": [{}, {}], "predicted_action_index": 1, "action_index": 1},
        {"task": "action", "legal_actions": [{}], "predicted_action_index": 9, "action_index": 0},
        {"task": "deck", "predicted_deck": [f"card-{index}" for index in range(30)]},
    ])
    assert result["action_legal_rate"] == .5
    assert result["action_top1_accuracy"] == .5
    assert result["deck_legality_rate"] == 1.0


def test_split_rejects_leaky_or_invalid_ratios():
    with pytest.raises(ValueError):
        split_by_group([{"match_id": "m"}], train_ratio=1.1)
    with pytest.raises(ValueError):
        split_by_group([{"match_id": "m"}], group_fields=())
