from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence


@dataclass(slots=True)
class SplitManifest:
    train: list[str]
    val: list[str]
    test: list[str]
    split_hash: str
    group_fields: tuple[str, ...] = ("match_id", "deck_id")
    source_hashes: dict[str, str] = field(default_factory=dict)
    manifest_hash: str = ""


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _group_tokens(row: dict[str, Any], fields: Sequence[str]) -> list[str]:
    return [f"{field}={row[field]}" for field in fields if row.get(field) not in (None, "")]


def split_by_group(
    rows: list[dict[str, Any]],
    train_ratio: float = 0.8,
    val_ratio: float = 0.1,
    group_fields: Sequence[str] = ("match_id", "deck_id"),
) -> SplitManifest:
    """Split connected match/deck groups so neither identity crosses partitions."""
    if not 0 <= train_ratio <= 1 or not 0 <= val_ratio <= 1 or train_ratio + val_ratio > 1:
        raise ValueError("train_ratio and val_ratio must be in [0, 1] and sum to at most 1")
    fields = tuple(group_fields)
    if not fields:
        raise ValueError("At least one grouping field is required")
    parents = list(range(len(rows)))

    def root(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = root(left), root(right)
        if left_root != right_root:
            parents[right_root] = left_root

    owner: dict[str, int] = {}
    for index, row in enumerate(rows):
        tokens = _group_tokens(row, fields)
        if not tokens:
            raise ValueError(f"Row {index} has no non-empty grouping fields among {fields}")
        for token in tokens:
            if token in owner:
                union(index, owner[token])
            else:
                owner[token] = index

    components: dict[int, set[str]] = defaultdict(set)
    for index, row in enumerate(rows):
        components[root(index)].update(_group_tokens(row, fields))
    groups = sorted(tuple(sorted(tokens)) for tokens in components.values())
    group_count = len(groups)
    train_end = int(group_count * train_ratio)
    val_end = train_end + int(group_count * val_ratio)
    partitions = {"train": groups[:train_end], "val": groups[train_end:val_end], "test": groups[val_end:]}
    flattened = {name: [token for group in values for token in group] for name, values in partitions.items()}
    payload = {"train": flattened["train"], "val": flattened["val"], "test": flattened["test"], "group_fields": fields}
    digest = hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()
    return SplitManifest(flattened["train"], flattened["val"], flattened["test"], digest, fields)


def _read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    records = []
    with Path(path).open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"{path}:{line_number} must contain a JSON object")
            records.append(item)
    return records


def _rows(source: str | Path | Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return _read_jsonl(source) if isinstance(source, (str, Path)) else [dict(row) for row in source]


def _write_jsonl(records: Iterable[dict[str, Any]], output_path: str | Path, *, force: bool = False) -> Path:
    path = Path(output_path)
    if path.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing dataset: {path}; pass force=True")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for record in records:
            stream.write(_stable_json(record) + "\n")
    return path


def build_action_dataset(source: str | Path | Iterable[dict[str, Any]], output_path: str | Path,
                         *, force: bool = False) -> dict[str, Any]:
    records = []
    for row in _rows(source):
        state = row.get("state", row.get("observation"))
        action = row.get("action", row.get("chosen_action"))
        if state is None or action is None:
            continue
        legal = row.get("legal_actions", row.get("actions", []))
        target = row.get("action_index")
        if target is None and isinstance(action, dict):
            target = next((i for i, candidate in enumerate(legal) if candidate == action), None)
        records.append({"task": "action", "match_id": row.get("match_id"),
                        "deck_id": row.get("deck_id", row.get("ranked_deck_id")),
                        "state": state, "legal_actions": legal, "action": action, "action_index": target})
    path = _write_jsonl(records, output_path, force=force)
    return {"path": str(path), "records": len(records), "sha256": sha256_file(path)}


def build_deck_dataset(source: str | Path | Iterable[dict[str, Any]], output_path: str | Path,
                       *, force: bool = False) -> dict[str, Any]:
    records = []
    for row in _rows(source):
        deck = row.get("deck", row.get("decklist", row.get("cards")))
        if deck is None:
            continue
        records.append({"task": "deck", "match_id": row.get("match_id"),
                        "deck_id": row.get("deck_id", row.get("ranked_deck_id")),
                        "format": row.get("format", row.get("game_mode")),
                        "class": row.get("class", row.get("hero_class")), "deck": deck,
                        "label": row.get("label", row.get("won", row.get("result")))})
    path = _write_jsonl(records, output_path, force=force)
    return {"path": str(path), "records": len(records), "sha256": sha256_file(path)}


def build_multi_task_dataset(
    action_source: str | Path | Iterable[dict[str, Any]],
    deck_source: str | Path | Iterable[dict[str, Any]],
    output_path: str | Path,
    *,
    split_output_dir: str | Path | None = None,
    train_ratio: float = 0.8,
    val_ratio: float = 0.1,
    force: bool = False,
) -> dict[str, Any]:
    """Merge action/deck records and optionally materialize leakage-safe splits."""
    action_rows = _rows(action_source)
    deck_rows = _rows(deck_source)
    action_records = []
    for row in action_rows:
        state = row.get("state", row.get("observation"))
        action = row.get("action", row.get("chosen_action"))
        if state is None or action is None:
            continue
        legal = row.get("legal_actions", row.get("actions", []))
        action_index = row.get("action_index")
        if action_index is None and isinstance(action, dict):
            action_index = next((index for index, candidate in enumerate(legal) if candidate == action), None)
        action_records.append({"task": "action", "match_id": row.get("match_id"),
                               "deck_id": row.get("deck_id", row.get("ranked_deck_id")),
                               "state": state, "legal_actions": legal, "action": action,
                               "action_index": action_index})
    deck_records = []
    for row in deck_rows:
        deck = row.get("deck", row.get("decklist", row.get("cards")))
        if deck is None:
            continue
        deck_records.append({"task": "deck", "match_id": row.get("match_id"),
                            "deck_id": row.get("deck_id", row.get("ranked_deck_id")),
                            "format": row.get("format", row.get("game_mode")),
                            "class": row.get("class", row.get("hero_class")), "deck": deck,
                            "label": row.get("label", row.get("won", row.get("result")))})
    records = action_records + deck_records
    path = _write_jsonl(records, output_path, force=force)
    result: dict[str, Any] = {"path": str(path), "records": len(records),
                              "actions": len(action_records), "decks": len(deck_records),
                              "sha256": sha256_file(path)}
    if split_output_dir is not None:
        split = split_by_group(records, train_ratio=train_ratio, val_ratio=val_ratio)
        # Each identity token belongs to exactly one connected-component split.
        token_to_split = {
            token: name
            for name in ("train", "val", "test")
            for token in getattr(split, name)
        }
        split_records: dict[str, list[dict[str, Any]]] = {"train": [], "val": [], "test": []}
        for row in records:
            partitions = {token_to_split[token] for token in _group_tokens(row, split.group_fields) if token in token_to_split}
            if len(partitions) != 1:
                raise ValueError("Could not map dataset row to exactly one split group")
            split_records[partitions.pop()].append(row)
        split_paths = {}
        for name, subset in split_records.items():
            target = Path(split_output_dir) / f"{name}.jsonl"
            _write_jsonl(subset, target, force=force)
            split_paths[name] = str(target)
        result["split_files"] = split_paths
        result["split_hash"] = split.split_hash
        result["split_counts"] = {name: len(subset) for name, subset in split_records.items()}
    return result


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def create_manifest(input_paths: Sequence[str | Path], output_path: str | Path, *,
                    rows: list[dict[str, Any]] | None = None, train_ratio: float = 0.8,
                    val_ratio: float = 0.1, force: bool = False) -> dict[str, Any]:
    sources = {str(Path(path)): sha256_file(path) for path in input_paths}
    records = rows if rows is not None else [row for path in input_paths for row in _read_jsonl(path)]
    split = split_by_group(records, train_ratio, val_ratio)
    split.source_hashes = sources
    payload = asdict(split)
    payload["manifest_hash"] = ""
    split.manifest_hash = hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()
    serialized = asdict(split)
    target = Path(output_path)
    if target.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing manifest: {target}; pass force=True")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_stable_json(serialized) + "\n", encoding="utf-8")
    return serialized


def qlora_config(backend: str = "transformers", *, base_model: str = "Qwen3.5-4B",
                 max_seq_length: int = 2048) -> dict[str, Any]:
    if backend not in {"unsloth", "transformers"}:
        raise ValueError("backend must be 'unsloth' or 'transformers'")
    config = {"backend": backend, "base_model": base_model, "load_in_4bit": True,
              "r": 16, "lora_alpha": 32, "lora_dropout": 0.05,
              "target_modules": ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
              "max_seq_length": max_seq_length, "per_device_train_batch_size": 1,
              "gradient_accumulation_steps": 8, "gradient_checkpointing": True,
              "learning_rate": 2e-4, "num_train_epochs": 1, "logging_steps": 10,
              "save_strategy": "epoch", "optim": "paged_adamw_8bit"}
    if backend == "unsloth":
        config["trainer"] = "unsloth.FastLanguageModel + trl.SFTTrainer"
    else:
        config.update({"quantization": {"load_in_4bit": True, "bnb_4bit_quant_type": "nf4",
                                        "bnb_4bit_compute_dtype": "bfloat16", "bnb_4bit_use_double_quant": True},
                       "trainer": "transformers.Trainer + peft + bitsandbytes + trl.SFTTrainer"})
    return config


def train(dataset_path: str | Path, output_dir: str | Path, *, backend: str = "transformers",
          base_model: str = "Qwen3.5-4B", dry_run: bool = False) -> dict[str, Any]:
    """Dry-run never imports the ML stack; actual training dependencies stay optional."""
    dataset = Path(dataset_path)
    if not dataset.is_file():
        raise FileNotFoundError(dataset)
    config = qlora_config(backend, base_model=base_model)
    summary = {"dataset": str(dataset), "dataset_sha256": sha256_file(dataset),
               "output_dir": str(output_dir), "config": config, "dry_run": dry_run}
    if dry_run:
        return summary
    if Path(output_dir).exists():
        raise FileExistsError(f"Refusing to overwrite existing training output: {output_dir}")
    if backend == "unsloth":
        from datasets import Dataset
        from trl import SFTConfig, SFTTrainer
        from unsloth import FastLanguageModel
        records = [line for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
        data = Dataset.from_list([{"text": line} for line in records])
        model, tokenizer = FastLanguageModel.from_pretrained(model_name=base_model,
                                                             max_seq_length=config["max_seq_length"], load_in_4bit=True)
        model = FastLanguageModel.get_peft_model(model, r=config["r"], lora_alpha=config["lora_alpha"],
                                                  lora_dropout=config["lora_dropout"],
                                                  target_modules=config["target_modules"],
                                                  use_gradient_checkpointing="unsloth")
        args = SFTConfig(output_dir=str(output_dir), max_seq_length=config["max_seq_length"],
                         per_device_train_batch_size=1, gradient_accumulation_steps=8,
                         learning_rate=2e-4, num_train_epochs=1)
        trainer = SFTTrainer(model=model, tokenizer=tokenizer, train_dataset=data, args=args)
    else:
        import torch
        from datasets import Dataset
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, TrainingArguments
        from trl import SFTTrainer
        records = [line for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
        data = Dataset.from_list([{"text": line} for line in records])
        tokenizer = AutoTokenizer.from_pretrained(base_model)
        quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                   bnb_4bit_compute_dtype=torch.bfloat16 if torch.cuda.is_available() else torch.float32,
                                   bnb_4bit_use_double_quant=True)
        model = AutoModelForCausalLM.from_pretrained(base_model, quantization_config=quant, device_map="auto")
        model = prepare_model_for_kbit_training(model)
        model = get_peft_model(model, LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05,
                                                  target_modules=config["target_modules"], task_type="CAUSAL_LM"))
        args = TrainingArguments(output_dir=str(output_dir), per_device_train_batch_size=1,
                                 gradient_accumulation_steps=8, learning_rate=2e-4,
                                 num_train_epochs=1, logging_steps=10, gradient_checkpointing=True,
                                 optim="paged_adamw_8bit")
        trainer = SFTTrainer(model=model, processing_class=tokenizer, train_dataset=data, args=args)
    trainer.train()
    trainer.save_model(str(output_dir))
    tokenizer.save_pretrained(str(output_dir))
    return {**summary, "trained": True}


def evaluate_predictions(rows: Iterable[dict[str, Any]], *, valid_card_ids: set[str] | None = None,
                         max_deck_size: int = 30, max_copies: int = 2) -> dict[str, Any]:
    action_total = action_legal = top1_correct = labeled_action_total = deck_total = deck_legal = 0
    for row in rows:
        if row.get("task") == "action" or "legal_actions" in row:
            legal = row.get("legal_actions", [])
            predicted = row.get("predicted_action_index", row.get("prediction"))
            expected = row.get("action_index", row.get("label_index"))
            action_total += 1
            valid = isinstance(predicted, int) and not isinstance(predicted, bool) and 0 <= predicted < len(legal)
            action_legal += int(valid)
            if expected is not None:
                labeled_action_total += 1
                top1_correct += int(valid and predicted == expected)
        if row.get("task") == "deck" or any(key in row for key in ("deck", "decklist", "predicted_deck")):
            deck = row.get("predicted_deck", row.get("deck", row.get("decklist", [])))
            deck_total += 1
            ids = [str(item.get("card_id", item.get("id", ""))) if isinstance(item, dict) else str(item) for item in deck]
            counts = Counter(ids)
            valid = (len(ids) == max_deck_size and all(ids) and
                     all(count <= max_copies for count in counts.values()) and
                     (valid_card_ids is None or all(card_id in valid_card_ids for card_id in ids)))
            deck_legal += int(valid)
    return {"action_legal_rate": action_legal / action_total if action_total else 0.0,
            "action_top1_accuracy": top1_correct / labeled_action_total if labeled_action_total else 0.0,
            "deck_legality_rate": deck_legal / deck_total if deck_total else 0.0,
            "action_examples": action_total, "labeled_action_examples": labeled_action_total,
            "deck_examples": deck_total}


def export_gguf(model_dir: str | Path, output_dir: str | Path, *, quantization: str = "q4_k_m",
                converter: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    source, destination = Path(model_dir), Path(output_dir)
    if not source.exists():
        raise FileNotFoundError(source)
    artifact = destination.with_suffix(".gguf") if converter else destination
    result = {"model_dir": str(source), "output_dir": str(destination),
              "quantization": quantization, "dry_run": dry_run}
    if dry_run:
        return result
    if artifact.exists():
        raise FileExistsError(f"Refusing to overwrite existing GGUF artifact: {artifact}")
    artifact.parent.mkdir(parents=True, exist_ok=True)
    if converter:
        subprocess.run([sys.executable, str(converter), str(source), "--outfile", str(artifact),
                        "--outtype", quantization], check=True)
        result["artifact"] = str(artifact)
        return result
    try:
        from unsloth import FastLanguageModel
    except ImportError as exc:
        raise RuntimeError("GGUF export requires Unsloth or an explicit llama.cpp converter path") from exc
    model, tokenizer = FastLanguageModel.from_pretrained(model_name=str(source), load_in_4bit=True)
    model.save_pretrained_gguf(str(destination), tokenizer, quantization_method=quantization)
    result["artifact"] = str(destination)
    return result


def register_model(name: str, artifact: str | Path, registry_path: str | Path,
                   *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    artifact_path, registry = Path(artifact), Path(registry_path)
    if not artifact_path.exists():
        raise FileNotFoundError(artifact_path)
    entries = json.loads(registry.read_text(encoding="utf-8")) if registry.exists() else {}
    if not isinstance(entries, dict):
        raise ValueError("Model registry must be a JSON object keyed by model name")
    if name in entries:
        raise FileExistsError(f"Model {name!r} is already registered; use a new name")
    entry = {"path": str(artifact_path), "metadata": metadata or {}}
    entries[name] = entry
    registry.parent.mkdir(parents=True, exist_ok=True)
    temporary = registry.with_name(registry.name + ".tmp")
    temporary.write_text(_stable_json(entries) + "\n", encoding="utf-8")
    os.replace(temporary, registry)
    return entry


def _cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CPU-safe Hearthstone training scaffolding")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build-actions", "build-decks"):
        command = commands.add_parser(name)
        command.add_argument("source")
        command.add_argument("output")
        command.add_argument("--force", action="store_true")
    multi = commands.add_parser("build-dataset")
    multi.add_argument("actions")
    multi.add_argument("decks")
    multi.add_argument("output")
    multi.add_argument("--split-dir")
    multi.add_argument("--train-ratio", type=float, default=0.8)
    multi.add_argument("--val-ratio", type=float, default=0.1)
    multi.add_argument("--force", action="store_true")
    split = commands.add_parser("split")
    split.add_argument("inputs", nargs="+")
    split.add_argument("--output", required=True)
    split.add_argument("--train-ratio", type=float, default=0.8)
    split.add_argument("--val-ratio", type=float, default=0.1)
    split.add_argument("--force", action="store_true")
    trainer = commands.add_parser("train")
    trainer.add_argument("dataset")
    trainer.add_argument("output_dir")
    trainer.add_argument("--backend", choices=("unsloth", "transformers"), default="transformers")
    trainer.add_argument("--base-model", default="Qwen3.5-4B")
    trainer.add_argument("--dry-run", action="store_true")
    evaluator = commands.add_parser("evaluate")
    evaluator.add_argument("predictions")
    exporter = commands.add_parser("export-gguf")
    exporter.add_argument("model_dir")
    exporter.add_argument("output_dir")
    exporter.add_argument("--quantization", default="q4_k_m")
    exporter.add_argument("--converter")
    exporter.add_argument("--dry-run", action="store_true")
    register = commands.add_parser("register")
    register.add_argument("name")
    register.add_argument("artifact")
    register.add_argument("--registry", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _cli().parse_args(argv)
    if args.command == "build-actions":
        result = build_action_dataset(args.source, args.output, force=args.force)
    elif args.command == "build-decks":
        result = build_deck_dataset(args.source, args.output, force=args.force)
    elif args.command == "build-dataset":
        result = build_multi_task_dataset(args.actions, args.decks, args.output,
                                          split_output_dir=args.split_dir,
                                          train_ratio=args.train_ratio,
                                          val_ratio=args.val_ratio, force=args.force)
    elif args.command == "split":
        result = create_manifest(args.inputs, args.output, train_ratio=args.train_ratio,
                                 val_ratio=args.val_ratio, force=args.force)
    elif args.command == "train":
        result = train(args.dataset, args.output_dir, backend=args.backend,
                       base_model=args.base_model, dry_run=args.dry_run)
    elif args.command == "evaluate":
        result = evaluate_predictions(_read_jsonl(args.predictions))
    elif args.command == "export-gguf":
        result = export_gguf(args.model_dir, args.output_dir, quantization=args.quantization,
                             converter=args.converter, dry_run=args.dry_run)
    else:
        result = register_model(args.name, args.artifact, args.registry)
    print(_stable_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
