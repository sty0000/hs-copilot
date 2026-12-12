from __future__ import annotations

from .cards import CardLibrary
from .schema import BenchmarkScenario


_ACTION_PROTOCOL = (
    '仅输出 JSON：{"actions":[{"kind":"play"|"attack"|"hero_power",'
    '"card_id":"题面给出的 card_id（hero_power 时省略）",'
    '"target":"enemy_hero 或题面给出的目标 card_id"}]}。'
    '无解时输出 {"actions":[]}。'
)


def render_prompt(
    scenario: BenchmarkScenario,
    cards: CardLibrary,
) -> str:
    zones = (("手牌", scenario.hand), ("己方场面", scenario.board), ("敌方场面", scenario.opponent_board), ("牌库顶", scenario.deck))
    lines = [scenario.prompt.strip(), f"法力值：{scenario.mana}；敌方英雄生命：{scenario.opponent_health}。"]
    for label, refs in zones:
        if refs:
            formatted = []
            for ref in refs:
                card = cards.get(ref.card_id)
                stats = f"{card.cost}费 {card.attack}/{card.health}" if card.card_type == "MINION" else f"{card.cost}费"
                formatted.append(f"{card.name}[{card.card_id}]（{stats}；{card.clean_text}）")
            lines.append(f"{label}：" + "；".join(formatted))
    if scenario.hero_power_available:
        lines.append(f"英雄技能：{scenario.hero_power_name}（{scenario.hero_power_cost}费，造成{scenario.hero_power_damage}点伤害；kind=hero_power，target=enemy_hero 或敌方随从 card_id）。")
    lines.append(_ACTION_PROTOCOL)
    return "\n".join(lines)
