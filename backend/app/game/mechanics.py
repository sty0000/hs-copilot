"""Public declarative registries for 2025-2026 constructed Standard & Wild mechanics.

Strictly static public card/enum facts from the printed Hearthstone rules.
Never reads process memory or inspects hidden private entity identities.
"""
from __future__ import annotations

from hearthstone.enums import Race

# Escape from Violet Hold Rulebreaker deckbuilding cards (verified against local catalog).
AZALINA_CARD_ID = "JAIL_430"
AZALINA_DBF_ID = 126055       # 裂魂者阿扎莉娜: 20-card main deck + 20 copies of opponent's deck
BEATRIX_CARD_ID = "JAIL_397"
BEATRIX_DBF_ID = 126621       # 指挥官碧阿崔克丝: 30-card main deck + 1 sideboard card -> +10 copies at Start of Game
BEATRIX_EXTRA_COPIES = 10

# Aya Blackpaw (JAIL_504) upgraded Forged Coins do not end with "_COIN".
AYA_COIN_IDS = frozenset({"JAIL_504T", "JAIL_504T2", "JAIL_504T3"})

# Timethief Rafaam (Fabled+ 40-card Warlock package: 10 unique Rafaam cards).
RAFAAM_CARD_IDS = frozenset({
    "TIME_005",
    "TIME_005t1", "TIME_005t2", "TIME_005t3", "TIME_005t4",
    "TIME_005t5", "TIME_005t6", "TIME_005t7", "TIME_005t8", "TIME_005t9",
})

# Reign of the Black Empire Old Gods (4-ability Titan-like minions).
OLD_GOD_CARD_IDS = frozenset({"BE_009", "BE_013", "BE_017", "BE_784"})
YSHAARJ_CARD_ID = "BE_784"    # 亚煞极，泰坦杀神: 30 mana spent on minions
NZOTH_CARD_ID = "BE_017"      # 恩佐斯，梦境之末: Deathrattle minions summoned
GHUUN_CARD_ID = "BE_287"      # 戈霍恩: Blood runes played

# Shuffle-into-deck payoff cards (The Lost City Rogue package).
SHUFFLE_PAYOFF_IDS = frozenset({"TLC_513", "TLC_517", "TLC_520"})

# Public single-output deterministic card generators (strictly public creator -> guaranteed created card).
DETERMINISTIC_CREATED_CARDS: dict[str, str] = {
    # Standard Priest / Lost City & Violet Hold deterministic generators & Quest rewards
    "JAIL_941": "JAIL_941t",      # 神圣之拥 -> 黑暗之拥
    "TLC_817t": "TLC_817t3",      # 荡除暗影 -> 索利托斯，生命之息
    "TLC_817t2": "TLC_817t4",     # 污染光明 -> 索利托斯，死亡之触
    "TLC_433": "TLC_433t",        # 恐怖再起 -> 泰拉克斯，魔骸暴龙
    "TLC_460": "TLC_460t",        # 禁忌序列 -> 源生之石
    "TLC_602": "TLC_602t",        # 走进失落之城 -> 拉特维厄斯，城市之眼
    "TLC_631": "TLC_631t",        # 放出巨虫 -> 格里什巨虫
    "TLC_830": "TLC_830t",        # 食物链 -> 绍克，丛林暴君
    "TLC_229": "TLC_229t14",      # 群山之灵 -> 阿沙隆，山巅守卫
    "TLC_239": "TLC_239t",        # 治愈荒野 -> 永茂之花
    "TLC_513": "TLC_513t",        # 暗中设伏 -> 暮影大师
    "END_017": "END_017t",        # 征战时光之末 -> 提克和托克
}

# Public cards whose effect deterministically places a created/chosen card on TOP or BOTTOM of deck.
TOP_DECK_CREATORS = frozenset({
    "BE_150",        # 线圈携载机
    "CORE_ETC_111",  # 商品卖家
    "EDR_517",       # 亢祖
    "CAP_401",       # 腐败警员
    "CAP_403",       # 陷害
    "TLC_521",       # 高空眼线
})
BOTTOM_DECK_CREATORS = frozenset({
    "EDR_978",       # 踏青驼鹿
    "JAIL_399",      # 小鬼马仔
    "TIME_701",      # 波涛形塑
    "TIME_730",      # 卡多雷培育师
})

# Constructed minion tribes relevant to Kindred (延系) & tribal synergies.
CONSTRUCTED_RACES: dict[int, str] = {
    int(Race.UNDEAD): "UNDEAD",
    int(Race.MURLOC): "MURLOC",
    int(Race.DEMON): "DEMON",
    int(Race.MECHANICAL): "MECHANICAL",
    int(Race.ELEMENTAL): "ELEMENTAL",
    int(Race.BEAST): "BEAST",
    int(Race.TOTEM): "TOTEM",
    int(Race.PIRATE): "PIRATE",
    int(Race.DRAGON): "DRAGON",
    int(Race.NAGA): "NAGA",
    int(Race.QUILBOAR): "QUILBOAR",
    int(Race.DRAENEI): "DRAENEI",
    int(Race.ALL): "ALL",
}


def expand_effective_deck(
    card_ids: list[str],
    sideboard_dbfs: list[tuple[int, int]],
    resolved_sideboard_cards: dict[int, str] | None = None,
    *,
    live_deck_hint: int | None = None,
) -> list[str]:
    """Expand deterministic Start-of-Game deckbuilding rules (e.g. Commander Beatrix +10 copies).

    Only expands when the queued deck explicitly includes Commander Beatrix (JAIL_397)
    and her single sideboard 2-cost minion, and the live deck count is consistent with
    the expanded 40-card start (or before live entities arrive).
    """
    if not card_ids:
        return []
    if BEATRIX_CARD_ID not in card_ids or not sideboard_dbfs:
        return card_ids
    beatrix_cards = [card_dbf for owner_dbf, card_dbf in sideboard_dbfs if owner_dbf == BEATRIX_DBF_ID]
    if len(beatrix_cards) != 1:
        return card_ids
    target_cid = (resolved_sideboard_cards or {}).get(beatrix_cards[0])
    if not target_cid:
        return card_ids
    # Guard: if a synthetic/pre-expansion log explicitly deals only 30 cards total, keep 30.
    if live_deck_hint is not None and live_deck_hint <= len(card_ids):
        return card_ids
    return [*card_ids, *([target_cid] * BEATRIX_EXTRA_COPIES)]
