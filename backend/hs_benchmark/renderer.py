from __future__ import annotations

import json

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
    visible = [ref for _, refs in zones[:3] for ref in refs]
    detailed = (any(ref.instance_id is not None for ref in visible)
                or len({ref.card_id for ref in visible}) < len(visible))
    lines = [scenario.prompt.strip(), f"法力值：{scenario.mana}；敌方英雄生命：{scenario.opponent_health}。"]
    for group, (label, refs) in enumerate(zones):
        if refs:
            formatted = []
            for position, ref in enumerate(refs, 1):
                card = cards.get(ref.card_id)
                stats = f"{card.cost}费 {card.attack}/{card.health}" if card.card_type == "MINION" else f"{card.cost}费"
                if detailed and group < 3:
                    location = {"instance_id": ref.instance_id, "controller": "opponent" if group == 2 else "me",
                                "zone": "HAND" if group == 0 else "PLAY", "position": position}
                    stats += " " + json.dumps(location, ensure_ascii=False, separators=(",", ":"))
                    if group == 1:
                        stats += " 可攻击" if ref.can_attack else " 已耗尽"
                formatted.append(f"{card.name}[{card.card_id}]（{stats}；{card.clean_text}）")
            lines.append(f"{label}：" + "；".join(formatted))
    if scenario.hero_power_available:
        lines.append(f"英雄技能：{scenario.hero_power_name}（{scenario.hero_power_cost}费，造成{scenario.hero_power_damage}点伤害；kind=hero_power，target=enemy_hero 或敌方随从 card_id）。")
    if detailed:
        lines.append("同名牌需附来源 source_ref 和随从目标 target_ref，使用对应位置对象。每步按动作前区域从 1 重新计位，保持 instance_id 不变。")
    lines.append(_ACTION_PROTOCOL)
    return "\n".join(lines)
