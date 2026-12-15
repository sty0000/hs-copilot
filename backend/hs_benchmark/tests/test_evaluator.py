from hs_benchmark.cards import CardLibrary, default_cards_path
from hs_benchmark.evaluator import evaluate
from hs_benchmark.schema import BenchmarkScenario, CardRef, CompletionLedger


def test_evaluator_accepts_legal_alternative_solution_and_rejects_invalid_responses():
    from pathlib import Path
    path = default_cards_path()
    if not path.is_file():
        path = Path(__file__).resolve().parent / "fixtures" / "classic_v1_cards.json"
    cards = CardLibrary(path)
    scenario = BenchmarkScenario(
        scenario_id="alternative", category="strict_json", prompt="json", mana=5, opponent_health=3,
        hand=(CardRef("CS2_093"), CardRef("CS2_171"), CardRef("CS2_101t")), expected_min_solutions=2,
    )
    boar_then_aoe = CompletionLedger(
        "alternative", "ok", 1, 1, 0,
        content='{"actions":[{"kind":"play","card_id":"CS2_171"},{"kind":"attack","card_id":"CS2_171","target":"enemy_hero"},{"kind":"play","card_id":"CS2_093","target":"enemy_board"}]}'
    )
    assert evaluate(scenario, boar_then_aoe, cards).correct
    for entry in (
        CompletionLedger("alternative", "ok", 1, 1, 0, content=None),
        CompletionLedger("alternative", "ok", 1, 1, 0, content="{}", finish_reason="length"),
        CompletionLedger("alternative", "timeout", 1, 1, 0, content="{}"),
        CompletionLedger("alternative", "ok", 1, 1, 0, content="{}", http_status=500),
        CompletionLedger("alternative", "ok", 1, 1, 0, content="{}"),
    ):
        assert not evaluate(scenario, entry, cards).correct
