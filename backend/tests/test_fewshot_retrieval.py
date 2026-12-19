import json
import sqlite3

import pytest

from app.core.contracts import FewShotExample
from app.llm.fewshot import FewShotIndex, FewShotQuery, structured_tags
from scripts.generate_patch_day_rules import generate_patch_day_index


def example(example_id, *, weight=1.0, profession="mage", cost=3, mechanics=("damage",)):
    return FewShotExample(
        example_id=example_id,
        task="choose_line",
        prompt=f"prompt {example_id}",
        completion=f"completion {example_id}",
        weight=weight,
        tags=structured_tags(profession=profession, cost=cost, mechanics=mechanics),
    )


def test_query_normalizes_tags_and_retrieval_is_bounded_and_deterministic():
    query = FewShotQuery(" Mage ", 3, ("Damage",))
    index = FewShotIndex([
        example("z", weight=0.8),
        example("b", weight=0.8),
        example("a", weight=0.9),
        example("wrong-cost", cost=4),
        example("wrong-mechanic", mechanics=("heal",)),
        example("wrong-profession", profession="warrior"),
    ])

    assert query.profession == "mage"
    assert query.mechanics == ("damage",)
    assert [item.example_id for item in index.retrieve(query)] == ["a", "b"]
    assert [item.example_id for item in index.retrieve(query, limit=1)] == ["a"]
    assert index.retrieve(None) == ()


@pytest.mark.parametrize("query", [
    {"profession": "", "cost": 1, "mechanics": ("damage",)},
    {"profession": "mage", "cost": True, "mechanics": ("damage",)},
    {"profession": "mage", "cost": -1, "mechanics": ("damage",)},
    {"profession": "mage", "cost": 1, "mechanics": ()},
])
def test_query_rejects_invalid_dimensions(query):
    with pytest.raises((TypeError, ValueError)):
        FewShotQuery(**query)


@pytest.mark.parametrize("limit", [0, 3, True, 1.5])
def test_retrieval_rejects_limits_outside_one_or_two(limit):
    with pytest.raises(ValueError):
        FewShotIndex([example("one")]).retrieve(FewShotQuery("mage", 3, ("damage",)), limit=limit)


def test_json_round_trip_and_invalid_index_are_explicit(tmp_path):
    path = tmp_path / "examples.json"
    path.write_text(json.dumps({
        "version": 1,
        "examples": [example("sample").to_dict()],
    }), encoding="utf-8")

    loaded = FewShotIndex.from_json(path)
    assert [item.example_id for item in loaded.retrieve(FewShotQuery("mage", 3, ("damage",)))] == ["sample"]

    path.write_text('{"version": 99, "examples": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported"):
        FewShotIndex.from_json(path)
    path.write_text('{"version": 1, "examples": [NaN]}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-finite"):
        FewShotIndex.from_json(path)
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError, match="valid JSON"):
        FewShotIndex.from_json(path)


def test_sqlite_index_is_loaded_read_only(tmp_path):
    path = tmp_path / "fewshot.sqlite"
    item = example("sql")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE few_shot_examples (example_id TEXT, task TEXT, prompt TEXT, completion TEXT, weight REAL, tags_json TEXT)"
        )
        connection.execute(
            "INSERT INTO few_shot_examples VALUES (?, ?, ?, ?, ?, ?)",
            (item.example_id, item.task, item.prompt, item.completion, item.weight, json.dumps(item.tags)),
        )

    before = path.read_bytes()
    loaded = FewShotIndex.from_sqlite(path)
    assert loaded.examples == (item,)
    assert path.read_bytes() == before


def test_patch_day_generator_creates_new_index_and_refuses_overwrite(tmp_path):
    source = tmp_path / "rules.json"
    output = tmp_path / "generated.json"
    source.write_text(json.dumps([{
        "example_id": "patch-rule",
        "task": "choose_line",
        "prompt": "A board has a small threat.",
        "completion": "Trade safely.",
        "weight": 0.75,
        "profession": "mage",
        "cost": 2,
        "mechanics": ["damage"],
    }]), encoding="utf-8")

    assert generate_patch_day_index(source, output) == output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["examples"][0]["tags"] == ["cost:2", "mechanic:damage", "profession:mage"]
    original = output.read_bytes()
    with pytest.raises(FileExistsError):
        generate_patch_day_index(source, output)
    assert output.read_bytes() == original


def test_patch_day_generator_rejects_invalid_input_before_creating_output(tmp_path):
    source = tmp_path / "invalid.json"
    output = tmp_path / "must-not-exist.json"
    source.write_text("[NaN]", encoding="utf-8")

    with pytest.raises(ValueError, match="non-finite"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_few_shot_index_rejects_duplicate_ids_and_unknown_tags():
    with pytest.raises(ValueError, match="unique"):
        FewShotIndex([example("duplicate"), example("duplicate")])
    bad = FewShotExample(
        example_id="bad",
        task="choose_line",
        prompt="p",
        completion="c",
        weight=1.0,
        tags=("cost:3", "mechanic:damage", "profession:mage", "private:extra"),
    )
    with pytest.raises(ValueError, match="only profession"):
        FewShotIndex([bad])


def test_malformed_patch_day_schema_does_not_create_output(tmp_path):
    source = tmp_path / "malformed.json"
    output = tmp_path / "out.json"
    source.write_text(json.dumps([{"example_id": "too-few-fields"}]), encoding="utf-8")

    with pytest.raises(ValueError, match="exactly the documented fields"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_patch_day_generator_rejects_non_array_source(tmp_path):
    source = tmp_path / "object.json"
    output = tmp_path / "out.json"
    source.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="JSON array"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_empty_index_has_no_matches():
    query = FewShotQuery("mage", 3, ("damage",))
    assert FewShotIndex([]).retrieve(query) == ()
    assert FewShotIndex([example("other", mechanics=("heal",))]).retrieve(query) == ()


def test_example_contract_serializes_only_supported_fields():
    item = example("serialize")
    assert set(item.to_dict()) == {"example_id", "task", "prompt", "completion", "weight", "tags"}
    assert isinstance(item.to_dict()["tags"], list)


def test_bad_json_source_for_patch_day_generator_is_rejected(tmp_path):
    source = tmp_path / "bad.json"
    output = tmp_path / "out.json"
    source.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="valid JSON"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_patch_day_generator_rejects_duplicate_ids(tmp_path):
    source = tmp_path / "duplicates.json"
    output = tmp_path / "out.json"
    record = {
        "example_id": "same", "task": "choose_line", "prompt": "p", "completion": "c",
        "weight": 1.0, "profession": "mage", "cost": 1, "mechanics": ["damage"],
    }
    source.write_text(json.dumps([record, record]), encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_generator_write_failure_leaves_partial_file_for_manual_recovery(tmp_path, monkeypatch):
    """The generator never deletes a file automatically after a failed write."""
    source = tmp_path / "rules.json"
    output = tmp_path / "output.json"
    source.write_text("[]", encoding="utf-8")
    original_open = type(output).open

    class FailingWriterProxy:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self.handle.__exit__(exc_type, exc, tb)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def write(self, _value):
            raise OSError("simulated disk failure")

    def fail_after_create(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path == output and args and args[0] == "x":
            return FailingWriterProxy(handle)
        return handle

    monkeypatch.setattr(type(output), "open", fail_after_create)
    with pytest.raises(OSError, match="simulated disk failure"):
        generate_patch_day_index(source, output)
    assert output.exists()
    assert output.read_text(encoding="utf-8") == ""


def test_sqlite_missing_table_is_a_clear_validation_error(tmp_path):
    path = tmp_path / "empty.sqlite"
    sqlite3.connect(path).close()
    with pytest.raises(ValueError, match="no readable"):
        FewShotIndex.from_sqlite(path)


def test_generator_rejects_boolean_and_invalid_cost_values(tmp_path):
    source = tmp_path / "invalid-cost.json"
    output = tmp_path / "out.json"
    record = {
        "example_id": "bad-cost", "task": "choose_line", "prompt": "p", "completion": "c",
        "weight": 1.0, "profession": "mage", "cost": True, "mechanics": ["damage"],
    }
    source.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(ValueError, match="cost"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_wrong_query_type_is_rejected():
    with pytest.raises(TypeError, match="FewShotQuery"):
        FewShotIndex([]).retrieve("mage")


def test_generator_rejects_mechanics_as_string(tmp_path):
    source = tmp_path / "bad-mechanics.json"
    output = tmp_path / "out.json"
    record = {
        "example_id": "bad", "task": "choose_line", "prompt": "p", "completion": "c",
        "weight": 1.0, "profession": "mage", "cost": 1, "mechanics": "damage",
    }
    source.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(TypeError, match="mechanics"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_patch_day_source_rejects_non_object_records(tmp_path):
    source = tmp_path / "rules.json"
    output = tmp_path / "out.json"
    source.write_text("[1]", encoding="utf-8")
    with pytest.raises(ValueError, match="entries must be objects"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_query_mechanics_must_be_unique(tmp_path):
    with pytest.raises(ValueError, match="unique"):
        FewShotQuery("mage", 1, ("damage", "Damage"))


def test_index_does_not_accept_non_example_values():
    with pytest.raises(TypeError, match="FewShotExample"):
        FewShotIndex([object()])


def test_generator_rejects_non_finite_weight(tmp_path):
    source = tmp_path / "bad-weight.json"
    output = tmp_path / "out.json"
    record = {
        "example_id": "bad", "task": "choose_line", "prompt": "p", "completion": "c",
        "weight": float("nan"), "profession": "mage", "cost": 1, "mechanics": ["damage"],
    }
    source.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(ValueError):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_generator_existing_output_is_not_modified(tmp_path):
    source = tmp_path / "rules.json"
    output = tmp_path / "existing.json"
    source.write_text("[]", encoding="utf-8")
    output.write_text("keep me", encoding="utf-8")
    with pytest.raises(FileExistsError):
        generate_patch_day_index(source, output)
    assert output.read_text(encoding="utf-8") == "keep me"


def test_json_loader_rejects_duplicate_entry_ids(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text(json.dumps({"version": 1, "examples": [example("same").to_dict(), example("same").to_dict()]}), encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        FewShotIndex.from_json(path)


def test_json_loader_rejects_malformed_example_record(tmp_path):
    path = tmp_path / "bad-record.json"
    path.write_text(json.dumps({"version": 1, "examples": [{"example_id": "missing-fields"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="FewShotExample fields"):
        FewShotIndex.from_json(path)


def test_index_does_not_mutate_input_sequence():
    original = [example("one")]
    index = FewShotIndex(original)
    original.clear()
    assert len(index.examples) == 1


def test_from_json_rejects_non_array_examples(tmp_path):
    path = tmp_path / "wrong-examples.json"
    path.write_text('{"version": 1, "examples": {}}', encoding="utf-8")
    with pytest.raises(TypeError, match="must be an array"):
        FewShotIndex.from_json(path)


def test_sqlite_rejects_malformed_tags_json(tmp_path):
    path = tmp_path / "malformed.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE few_shot_examples (example_id TEXT, task TEXT, prompt TEXT, completion TEXT, weight REAL, tags_json TEXT)"
        )
        connection.execute("INSERT INTO few_shot_examples VALUES ('x', 't', 'p', 'c', 1, '{')")
    with pytest.raises(ValueError, match="malformed tags_json"):
        FewShotIndex.from_sqlite(path)


def test_tags_require_exactly_one_profession_and_cost():
    wrong = FewShotExample(
        example_id="ambiguous", task="choose_line", prompt="p", completion="c", weight=1.0,
        tags=("cost:1", "cost:2", "mechanic:damage", "profession:mage"),
    )
    with pytest.raises(ValueError, match="one profession"):
        FewShotIndex([wrong])


def test_json_loader_rejects_non_finite_weight(tmp_path):
    path = tmp_path / "nan-weight.json"
    path.write_text('{"version":1,"examples":[{"example_id":"x","task":"t","prompt":"p","completion":"c","weight":NaN,"tags":["cost:1","mechanic:damage","profession:mage"]}]}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-finite"):
        FewShotIndex.from_json(path)


def test_sqlite_rejects_non_array_tags(tmp_path):
    path = tmp_path / "bad-tags.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE few_shot_examples (example_id TEXT, task TEXT, prompt TEXT, completion TEXT, weight REAL, tags_json TEXT)"
        )
        connection.execute("INSERT INTO few_shot_examples VALUES ('x', 't', 'p', 'c', 1, '{}')")
    with pytest.raises(TypeError, match="tags must be a JSON array"):
        FewShotIndex.from_sqlite(path)


def test_json_version_boolean_is_not_accepted(tmp_path):
    path = tmp_path / "bool-version.json"
    path.write_text('{"version":true,"examples":[]}', encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported"):
        FewShotIndex.from_json(path)


def test_generate_patch_day_index_rejects_empty_mechanics(tmp_path):
    source = tmp_path / "empty-mechanics.json"
    output = tmp_path / "out.json"
    record = {
        "example_id": "bad", "task": "choose_line", "prompt": "p", "completion": "c",
        "weight": 1.0, "profession": "mage", "cost": 1, "mechanics": [],
    }
    source.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(ValueError, match="at least one"):
        generate_patch_day_index(source, output)
    assert not output.exists()


def test_query_and_index_are_immutable_views():
    item = example("immutable")
    index = FewShotIndex([item])
    assert isinstance(index.examples, tuple)
    assert isinstance(FewShotQuery("mage", 1, ("damage",)).required_tags, frozenset)
