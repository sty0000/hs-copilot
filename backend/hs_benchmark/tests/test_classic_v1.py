import json
from pathlib import Path

import pytest

from hs_benchmark.cards import CardLibrary, default_cards_path
from hs_benchmark.engine_adapter import solve
from hs_benchmark.renderer import render_prompt
from hs_benchmark.schema import BenchmarkScenario, CompletionLedger
from hs_benchmark.validator import validate_scenario


@pytest.fixture(scope="module")
def cards() -> CardLibrary:
    path = default_cards_path()
    if not path.is_file():
        path = Path(__file__).resolve().parent / "fixtures" / "classic_v1_cards.json"
    return CardLibrary(path)


@pytest.fixture(scope="module")
def scenarios() -> list[BenchmarkScenario]:
    source = Path(__file__).resolve().parents[1] / "puzzles" / "classic_v1.json"
    return [BenchmarkScenario.from_dict(row) for row in json.loads(source.read_text(encoding="utf-8"))]


def test_classic_v1_covers_every_required_category_and_validates(cards, scenarios):
    assert {scenario.category for scenario in scenarios} == {
        "spellpower_taunt", "divine_shield_charge", "draw_order", "spell_trigger_trap", "strict_json",
    }
    for scenario in scenarios:
        validate_scenario(scenario, cards)
        assert solve(scenario, cards).feasible == scenario.expected_feasible


def test_rendered_prompts_use_real_cards_and_strip_markup(cards, scenarios):
    prompts = {scenario.category: render_prompt(scenario, cards) for scenario in scenarios}
    assert "火球术[CS2_029]（4费；造成6点伤害。）" in prompts["spellpower_taunt"]
    assert "狗头人地卜师[CS2_142]（2费 2/2；法术伤害+1）" in prompts["spellpower_taunt"]
    assert "森金持盾卫士[CS2_179]（4费 3/5；嘲讽）" in prompts["spellpower_taunt"]
    assert "石牙野猪[CS2_171]（1费 1/1；冲锋）" in prompts["divine_shield_charge"]
    assert "侏儒发明家[CS2_147]（4费 2/4；战吼：抽一张牌。）" in prompts["draw_order"]
    assert "神圣惩击[CS1_130]（1费；对一个随从造成3点伤害。）" in prompts["spell_trigger_trap"]
    assert "奉献[CS2_093]（3费；对所有敌人造成2点伤害。）" in prompts["strict_json"]
    assert '"kind":"play"|"attack"|"hero_power"' in prompts["spellpower_taunt"]
    assert '无解时输出 {"actions":[]}' in prompts["spellpower_taunt"]
    assert all("$" not in prompt and "&" not in prompt and "<b>" not in prompt and "<i>" not in prompt for prompt in prompts.values())


def test_completion_ledger_requires_integer_token_counts():
    entry = CompletionLedger("strict_json", "ok", 10, 4, 2, content="{}")
    assert entry.input_tokens == 10
    with pytest.raises(ValueError):
        CompletionLedger("strict_json", "ok", 1.0, 4, 2)


def test_spell_damage_minion_is_not_tagged_direct_damage(cards):
    from hs_benchmark.engine_adapter import _effects

    kobold = cards.get("CS2_142")
    assert "direct_damage" not in _effects(kobold)
    fireball = cards.get("CS2_029")
    assert "direct_damage" in _effects(fireball)
