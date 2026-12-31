"""Regression tests covering Stages 1-3 (2025-2026 Standard & Wild mechanics and KB-001..KB-105)."""
from __future__ import annotations

import json
from pathlib import Path

from hearthstone.deckstrings import write_deckstring
from hearthstone.enums import FormatType
import pytest

from app import main
from app.deck.preview import preview_deck
from app.game import StreamingStateAdapter
from app.game.engine import is_coin_card_id
from app.game.mechanics import AZALINA_DBF_ID, BEATRIX_DBF_ID
from app.game.secrets import load_secret_catalog, resolve_secret_slot
from app.knowledge import KnowledgeStore
from app.logs import LogModeAdapter
from app.logs.live import LiveLogs
from app.logs.parsers import DecksLogParser
from app.logs.watcher import HearthstoneLogWatcher
from app.routes_phase3a import state_snapshot


def record(body: str, method: str = "DebugPrintPower", ts: str = "10:00:00.0000000") -> str:
    return f"D {ts} GameState.{method}() - {body}"


def entity(eid: int, card_id: str, **tags) -> list[str]:
    lines = [record(f"FULL_ENTITY - Creating ID={eid} CardID={card_id}")]
    for k, v in tags.items():
        lines.append(record(f"    tag={k} value={v}"))
    return lines


def show(eid: int, card_id: str, **tags) -> list[str]:
    lines = [record(f"SHOW_ENTITY - Updating Entity={eid} CardID={card_id}")]
    for k, v in tags.items():
        lines.append(record(f"    tag={k} value={v}"))
    return lines


def change_ent(eid: int, card_id: str, **tags) -> list[str]:
    lines = [record(f"CHANGE_ENTITY - Updating Entity={eid} CardID={card_id}")]
    for k, v in tags.items():
        lines.append(record(f"    tag={k} value={v}"))
    return lines


def change(eid: int, tag: str, value) -> str:
    return record(f"TAG_CHANGE Entity={eid} tag={tag} value={value}")


def feed(adapter: StreamingStateAdapter, *lines: str) -> None:
    for line in lines:
        adapter.apply(line)
        assert not adapter.parse_error, f"parse_error on: {line}"


def opening(own_player_id: int = 1) -> list[str]:
    p1_lo, p2_lo = (111, 0) if own_player_id == 1 else (0, 222)
    return [
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=1"),
        record("    tag=STEP value=MAIN_READY"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=%d]" % p1_lo),
        record("    tag=FIRST_PLAYER value=1"),
        record("    tag=MULLIGAN_STATE value=DONE"),
        record("    tag=CURRENT_PLAYER value=1"),
        record("    tag=RESOURCES value=5"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=%d]" % p2_lo),
        record("    tag=MULLIGAN_STATE value=DONE"),
        record("    tag=RESOURCES value=5"),
        *entity(20, "HERO_11", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="DEATHKNIGHT", HEALTH=30),
        change(2, "HERO_ENTITY", 20),
        *entity(21, "HERO_09", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="PRIEST", HEALTH=30),
        change(3, "HERO_ENTITY", 21),
    ]


def local_ready(main_entity: int = 20) -> list[str]:
    return [
        record("id=1", "DebugPrintOptions"),
        record(f"option 1 type=POWER mainEntity={main_entity}", "DebugPrintOptions"),
    ]


def make_mode_adapter(card_ids: list[str], *, sideboard_dbfs=None, sideboard_cards=None, deck_format="standard"):
    modes = LogModeAdapter()
    modes.state.decks.card_ids = list(card_ids)
    modes.state.decks.complete = True
    modes.state.decks.expected_size = len(card_ids)
    modes.state.decks.deck_format = deck_format
    if sideboard_dbfs:
        modes.state.decks.sideboard_dbfs = list(sideboard_dbfs)
    if sideboard_cards:
        modes.state.decks.sideboard_cards = dict(sideboard_cards)
    return modes


# ---------------------------------------------------------------------------
# KB-001: Azalina Soulsever (JAIL_430) 20-card Standard deck + 20 enemy copies
# ---------------------------------------------------------------------------
def test_kb001_azalina_20_card_deckstring_and_hidden_enemy_copies(tmp_path):
    store = KnowledgeStore(tmp_path / "az.db")
    az_code = "AAECAYfhBgjDgwfAhAf8qQeAqgeEqgevyQfn2Aey3wcGvp8EoPsGhYYH0q8HsMkHrNkHAAA="
    # 1. Real 20-card Azalina deckstring accepted by DecksLogParser and preview_deck
    dlp = DecksLogParser()
    for line in [
        "D 10:00:00.0000000 Finding Game With Deck:",
        "D 10:00:00.0000001 Thief Priest",
        "D 10:00:00.0000002 Deck ID: 9001",
        f"D 10:00:00.0000003 {az_code}",
    ]:
        dlp.parse(line)
    assert len(dlp.state.dbf_ids) == 20 and dlp.state.expected_size == 20 and dlp.state.deck_format == "standard"
    assert AZALINA_DBF_ID in dlp.state.dbf_ids

    store.import_cards([{"id": f"AZ_{d}", "dbfId": d, "name": f"Card {d}", "cost": 2} for d in set(dlp.state.dbf_ids)])
    res = preview_deck(az_code, store)
    assert res["format"] == "standard" and res["size"] == 20 and res["mapped"] == 20 and res["missing"] == 0

    # 2. A 20-card deck WITHOUT Azalina must STILL be rejected!
    non_az_20 = write_deckstring([(i, 2) for i in range(1, 11)], [637], FormatType.FT_STANDARD)
    with pytest.raises(ValueError, match="20"):
        preview_deck(non_az_20, store)

    # 3. Live match: 20 own cards + 20 hidden copies created by Azalina -> exact=True & opponent hidden-invariance!
    own_20 = ["JAIL_430"] + [f"PRI_{i}" for i in range(19)]
    snapshots = []
    for opp_hidden in ("", "PRIVATE_ENEMY_CARD"):
        adapter = StreamingStateAdapter()
        adapter.tracker_only = True
        modes = make_mode_adapter(own_20)
        lines = [*opening()]
        # 20 original deck entities (100..119)
        for idx in range(20):
            lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
        # Opponent deck entities (200..219) carry hidden card IDs that must never leak
        for idx in range(20):
            lines.extend(entity(200 + idx, opp_hidden, CONTROLLER=2, ZONE="DECK"))
        # Start-of-Game Azalina creates 20 hidden enemy copies (CardID="") into our DECK
        lines.extend(entity(90, "JAIL_430", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"))
        for idx in range(20):
            lines.extend(entity(300 + idx, "", CONTROLLER=1, ZONE="DECK", CREATOR=90))
        # Draw 1 known own card (entity 100 -> PRI_0)
        lines.extend(show(100, "PRI_0", CONTROLLER=1, ZONE="HAND"))
        lines.extend(local_ready())
        feed(adapter, *lines)
        snap = state_snapshot(adapter, modes)["live_tracker"]
        snap.pop("elapsed_seconds", None)
        rem = snap["remaining_deck"]
        assert rem["exact"] is True
        assert rem["deck_size"] == 39  # 19 own + 20 hidden enemy copies
        assert rem["known_remaining"] == 19
        assert rem["depleted"] == ["PRI_0"]
        assert rem["unknown_additions"] == [{"creator_card_id": "JAIL_430", "count": 20}]
        # Draw odds use denominator 39 (1/39 for single copy)
        single_row = next(r for r in rem["cards"] if r["card_id"] == "PRI_1")
        assert abs(single_row["next_draw"] - (1 / 39)) < 1e-6
        assert "PRIVATE_ENEMY_CARD" not in json.dumps(snap)
        snapshots.append(snap)
    assert snapshots[0] == snapshots[1]


# ---------------------------------------------------------------------------
# KB-002: Commander Beatrix (JAIL_397) 30 main + 1 sideboard -> 40-card start
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_kb002_commander_beatrix_sideboard_expands_10_copies(tmp_path):
    beatrix_code = "AAECAdHnBwjw/gbuqAfvqAfwqAflwQfowQerxged3QcLyaAEupYHy6kHxK4HvrIH4sEH6sEHg8IH3NUHmd0H1+IHAAEBmt0Hnd0HAAA="
    dlp = DecksLogParser()
    for line in [
        "D 10:00:00.0000000 Finding Game With Deck:",
        "D 10:00:00.0000001 Beatrix Aura",
        "D 10:00:00.0000002 Deck ID: 9002",
        f"D 10:00:00.0000003 {beatrix_code}",
    ]:
        dlp.parse(line)
    assert len(dlp.state.dbf_ids) == 30
    assert dlp.state.sideboard_dbfs == [(BEATRIX_DBF_ID, 126618)]

    store = KnowledgeStore(tmp_path / "bt.db")
    cards_to_import = [
        {"id": "JAIL_397" if d == BEATRIX_DBF_ID else ("JAIL_328" if d == 126618 else f"PAL_{d}"),
         "dbfId": d, "name": f"Card {d}", "cost": 2}
        for d in (set(dlp.state.dbf_ids) | {126618})
    ]
    store.import_cards(cards_to_import)

    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = LogModeAdapter()
    modes.adopt_queue(dlp)

    # Simulate 40 opening deck entities (30 main + 10 Beatrix copies of JAIL_328)
    lines = [*opening()]
    for idx in range(40):
        lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    # Draw 1 copy of JAIL_328
    lines.extend(show(100, "JAIL_328", CONTROLLER=1, ZONE="HAND"))
    lines.extend(local_ready())
    feed(adapter, *lines)

    logs = LiveLogs(HearthstoneLogWatcher(), adapter, modes, store.resolve_deck_ids)
    logs.refresh_deck()

    rem = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert rem["exact"] is True
    assert rem["deck_size"] == 39
    by_id = {r["card_id"]: r["remaining"] for r in rem["cards"]}
    # Original deck had 0 or 2 copies of 126618; Beatrix adds 10, minus 1 drawn
    base_copies = dlp.state.dbf_ids.count(126618)
    assert by_id["JAIL_328"] == base_copies + 10 - 1


# ---------------------------------------------------------------------------
# KB-004: Deathwing shuffles 5 hidden created dragons -> keeps exact original deck!
#         + FullEntity known shuffle TIME_025t keeps card_id in shuffle_history!
# ---------------------------------------------------------------------------
def test_kb004_deathwing_unknown_generated_shuffle_preserves_exact_deck_and_odds():
    own_30 = ["CATA_190h"] + [f"DK_{i}" for i in range(29)]
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(own_30)

    lines = [*opening()]
    for idx in range(30):
        lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    lines.extend(local_ready())
    # Draw and play Deathwing (entity 100)
    lines.extend(show(100, "CATA_190h", CONTROLLER=1, ZONE="HAND", CARDTYPE="HERO"))
    lines.append(record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"))
    lines.append(change(100, "ZONE", "PLAY"))
    # Deathwing shuffles 5 hidden 1-cost Legendary Dragons (CardID="" with CREATOR=100) into own DECK
    for i in range(5):
        lines.extend(entity(400 + i, "", CONTROLLER=1, ZONE="DECK", CREATOR=100))
    # Also simulate a known FullEntity shuffle (TIME_025t 时空撕裂) into own DECK
    lines.extend(entity(410, "TIME_025t", CONTROLLER=1, ZONE="DECK", CREATOR=100))
    lines.append(record("BLOCK_END"))
    feed(adapter, *lines)

    lt = state_snapshot(adapter, modes)["live_tracker"]
    rem = lt["remaining_deck"]
    assert rem["exact"] is True
    assert rem["deck_size"] == 35  # 29 remaining original + 5 hidden dragons + 1 known TIME_025t
    assert rem["known_remaining"] == 30  # 29 original + 1 TIME_025t
    assert rem["depleted"] == ["CATA_190h"]
    assert rem["unknown_additions"] == [{"creator_card_id": "CATA_190h", "count": 5}]
    by_id = {r["card_id"]: r for r in rem["cards"]}
    assert by_id["TIME_025t"]["remaining"] == 1
    assert abs(by_id["DK_0"]["next_draw"] - (1 / 35)) < 1e-6
    assert any(s["card_id"] == "TIME_025t" and s["source"] == "CREATED" for s in lt["shuffle_history"])


# ---------------------------------------------------------------------------
# KB-003: Rewind (REWIND + GAME_RESET / USED_REWIND) prevents double counting!
# ---------------------------------------------------------------------------
def test_kb003_rewind_game_reset_prevents_double_counting():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter([f"C_{i}" for i in range(30)])
    lines = [
        *opening(),
        *entity(50, "TIME_003", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=3, CARDRACE=24, REWIND=1),
        *entity(60, "OPP_M", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
        *local_ready(),
        # Initial timeline: play Portal Vanguard (entity 50) & enemy minion dies
        record("BLOCK_START BlockType=PLAY Entity=50 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(50, "ZONE", "PLAY"),
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(60, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
        record("BLOCK_END"),
        # Player chooses Rewind -> GAME_RESET rolls back the timeline!
        record("BLOCK_START BlockType=GAME_RESET Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(50, "USED_REWIND", 1),
        change(50, "ZONE", "HAND"),
        change(60, "ZONE", "PLAY"),
        record("BLOCK_END"),
        # Final locked-in timeline: Portal Vanguard plays again and resolves cleanly
        record("BLOCK_START BlockType=PLAY Entity=50 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(50, "ZONE", "PLAY"),
        record("BLOCK_END"),
    ]
    feed(adapter, *lines)
    lt = state_snapshot(adapter, modes)["live_tracker"]
    assert lt["own_played_counts"] == {"TIME_003": 1}
    assert len(lt["play_history"]) == 1
    assert lt["death_history"] == []  # Rewound death was discarded!
    assert lt["mechanic_counters"]["me"]["minion_mana_spent"] == 3  # Not 6!


# ---------------------------------------------------------------------------
# KB-005 & KB-006 & KB-007 & KB-009: Prepare, Disguised cross-side, Shatter, Aya Coins
# ---------------------------------------------------------------------------
def test_kb005_kb006_kb007_kb009_prepare_disguised_shatter_and_aya_coins():
    assert is_coin_card_id("JAIL_504t")
    assert is_coin_card_id("JAIL_504t2")
    assert is_coin_card_id("JAIL_504t3")

    own_30 = ["JAIL_407", "JAIL_442", "CATA_134"] + [f"C_{i}" for i in range(27)]
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(own_30)
    lines = [*opening()]
    for idx in range(30):
        lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    # Opponent has an active secret + a card in hand that becomes PREPARED / ASSEMBLED / SHATTERED / HAS_DARK_GIFT
    lines.extend(entity(70, "", CONTROLLER=2, ZONE="SECRET", SECRET=1))
    lines.extend(entity(71, "", CONTROLLER=2, ZONE="HAND", ZONE_POSITION=1, PREPARE_REVEALED=1, ASSEMBLED_MINION=1, HAS_DARK_GIFT=1, SHATTERED=1))
    lines.extend(local_ready())
    # 1. Own Prepare action (DECK_ACTION): entity 100 (JAIL_407) dragged HAND -> DECK -> HAND
    lines.extend(show(100, "JAIL_407", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", PREPARE=1))
    lines.append(record("BLOCK_START BlockType=DECK_ACTION Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"))
    lines.append(change(100, "IS_USING_PREPARE_OPTION", 1))
    lines.append(change(100, "ZONE", "DECK"))
    lines.append(change(100, "PREPARED", 1))
    lines.append(change(100, "ZONE", "HAND"))
    lines.append(change(100, "IS_USING_PREPARE_OPTION", 0))
    lines.append(record("BLOCK_END"))
    # 2. Own Disguised minion (JAIL_442, entity 101) played from own HAND onto OPPONENT'S PLAY side!
    lines.extend(show(101, "JAIL_442", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=2, DISGUISED=1))
    lines.append(record("BLOCK_START BlockType=PLAY Entity=101 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"))
    lines.append(change(101, "CONTROLLER", 2))
    lines.append(change(101, "ZONE", "PLAY"))
    lines.append(record("BLOCK_END"))
    # 3. Own Shatter spell (CATA_134, entity 102) drawn from DECK to HAND, transforms to CATA_134t + spawns CATA_134t2
    lines.extend(show(102, "CATA_134", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL", SHATTER=1))
    lines.extend(change_ent(102, "CATA_134t", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL", SHATTERED=1))
    lines.extend(entity(500, "CATA_134t2", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL", CREATOR=102, SHATTERED=1))
    feed(adapter, *lines)

    lt = state_snapshot(adapter, modes)["live_tracker"]
    # Prepare did NOT create a bogus shuffle or play!
    assert lt["shuffle_history"] == []
    assert "JAIL_407" not in lt["own_played_counts"]
    # Disguised minion WAS recorded under own_played_counts (NOT opponent!), and exact deck stays True!
    assert lt["own_played_counts"].get("JAIL_442") == 1
    assert "JAIL_442" not in lt["opponent_played_counts"]
    assert lt["remaining_deck"]["exact"] is True
    assert set(lt["remaining_deck"]["depleted"]) == {"JAIL_407", "JAIL_442", "CATA_134"}
    # Opponent hand slot displays all public state flags
    assert len(lt["held_cards"]) == 1
    slot = lt["held_cards"][0]
    assert slot["prepared"] and slot["assembled"] and slot["dark_gift"] and slot["shattered"]


# ---------------------------------------------------------------------------
# KB-008: Standard empty-pool secret fix & FIXED_CLASS / OFF_CLASS secret creators
# ---------------------------------------------------------------------------
def test_kb008_standard_empty_secret_pool_does_not_leak_wild_and_fixed_creators(tmp_path):
    store = KnowledgeStore(tmp_path / "sec.db")
    store.import_cards([
        {"id": "CORE_EX1_287", "dbfId": 1, "name": "法术反制", "cardClass": "MAGE", "cost": 3,
         "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "EX1_130", "dbfId": 2, "name": "崇高牺牲", "cardClass": "PALADIN", "cost": 1,
         "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "BT_709", "dbfId": 3, "name": "邪恶计谋", "cardClass": "ROGUE", "cost": 2,
         "set": "BLACK_TEMPLE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
    ])
    cat = load_secret_catalog(store)

    # Standard Paladin & Rogue have 0 Standard secrets -> must return unknown_pool, NOT Wild!
    res_pal = resolve_secret_slot(cat, opponent_class="PALADIN", format_type="standard")
    assert res_pal["pool_scope"] == "unknown_pool" and res_pal["named_candidates"] == []
    res_rog = resolve_secret_slot(cat, opponent_class="ROGUE", format_type="standard")
    assert res_rog["pool_scope"] == "unknown_pool" and res_rog["named_candidates"] == []

    # Wild Paladin still resolves Wild Paladin secrets cleanly
    res_pal_wild = resolve_secret_slot(cat, opponent_class="PALADIN", format_type="wild")
    assert res_pal_wild["pool_scope"] == "class_format"
    assert [c["card_id"] for c in res_pal_wild["named_candidates"]] == ["EX1_130"]

    # JAIL_321 (机灵的即兴舞者) played by a Rogue still resolves Mage Standard secrets!
    res_dancer = resolve_secret_slot(cat, opponent_class="ROGUE", format_type="standard", creator_card_id="JAIL_321")
    assert res_dancer["pool_scope"] == "class_format" and res_dancer["secret_class"] == "MAGE"
    assert [c["card_id"] for c in res_dancer["named_candidates"]] == ["CORE_EX1_287"]

    # TOY_520 (秘迹观测者) -> unknown_pool
    res_obs = resolve_secret_slot(cat, opponent_class="MAGE", format_type="standard", creator_card_id="TOY_520")
    assert res_obs["pool_scope"] == "unknown_pool" and res_obs["named_candidates"] == []


# ---------------------------------------------------------------------------
# Stages 2 & 3: Counters, Active Effects, Opponent Known Deck, Starship, Deck Order & /api/state
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_stages_2_and_3_counters_effects_known_opp_deck_starship_order_and_api(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "full.db")
    store.import_cards([
        {"id": "BE_287", "dbfId": 130341, "name": "戈霍恩", "cost": 8, "type": "MINION", "runeCost": {"blood": 3}},
        {"id": "BE_283", "dbfId": 130395, "name": "鲜血邪魔", "cost": 4, "type": "MINION", "runeCost": {"blood": 2}},
        {"id": "BE_784", "dbfId": 131851, "name": "亚煞极，泰坦杀神", "cost": 9, "type": "MINION"},
        {"id": "BE_017", "dbfId": 128389, "name": "恩佐斯，梦境之末", "cost": 15, "type": "MINION"},
        {"id": "TIME_005t1", "dbfId": 119433, "name": "小小拉法姆", "cost": 1, "type": "MINION"},
        {"id": "TLC_817t", "dbfId": 117545, "name": "荡除暗影", "cost": 1, "type": "SPELL"},
        {"id": "TLC_817t3", "dbfId": 118551, "name": "索利托斯，生命之息", "cost": 5, "type": "MINION"},
        {"id": "JAIL_941", "dbfId": 126896, "name": "神圣之拥", "cost": 2, "type": "SPELL"},
        {"id": "JAIL_941t", "dbfId": 126897, "name": "黑暗之拥", "cost": 2, "type": "SPELL"},
        {"id": "CATA_301", "dbfId": 122757, "name": "红玉圣殿", "cost": 1, "type": "LOCATION"},
        {"id": "BE_146", "dbfId": 130673, "name": "誓缚光环", "cost": 3, "type": "SPELL"},
        {"id": "EDR_000", "dbfId": 113321, "name": "伊瑟拉，翡翠守护巨龙", "cost": 9, "type": "MINION"},
        {"id": "BE_150", "dbfId": 130670, "name": "线圈携载机", "cost": 3, "type": "MINION"},
        {"id": "EDR_978", "dbfId": 115200, "name": "踏青驼鹿", "cost": 4, "type": "MINION"},
        {"id": "GDB_100", "dbfId": 111001, "name": "阿肯尼特防护水晶", "cost": 4, "type": "MINION"},
        {"id": "TLC_816", "dbfId": 117317, "name": "墓晨太阳花", "cost": 4, "type": "SPELL", "text": "<b>延系：</b>减费"},
    ])
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(["BE_287", "BE_283", "BE_784", "BE_017", "TLC_816"] + [f"C_{i}" for i in range(25)])

    lines = [
        *opening(),
        change(2, "MAXRESOURCES", 15),
        change(3, "MAXRESOURCES", 15),
        change(2, "HERALD_COLOSSAL_AMOUNT", 2),
        change(2, "IMBUE", 3),
        # Opponent Start-of-Game reveals Ysera (EDR_000) in opponent's DECK
        record("BLOCK_START BlockType=REVEAL_CARD Entity=21 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(201, "EDR_000", CONTROLLER=2, ZONE="DECK", START_OF_GAME_KEYWORD=1),
        record("BLOCK_END"),
        # Opponent plays public Quest (荡除暗影 4/6 -> reward 索利托斯，生命之息) & Aura (誓缚光环 2 turns) via SHOW_ENTITY
        *entity(301, "", CONTROLLER=2, ZONE="HAND"),
        record("BLOCK_START BlockType=PLAY Entity=301 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(301, "TLC_817t", CONTROLLER=2, ZONE="SECRET", QUEST=1, QUEST_PROGRESS=4, QUEST_PROGRESS_TOTAL=6, QUEST_REWARD_DATABASE_ID=118551),
        record("BLOCK_END"),
        *entity(302, "", CONTROLLER=2, ZONE="HAND"),
        record("BLOCK_START BlockType=PLAY Entity=302 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(302, "BE_146", CONTROLLER=2, ZONE="SECRET", PALADIN_AURA=1, OBJECTIVE_COUNTDOWN=2),
        record("BLOCK_END"),
        *entity(303, "CATA_301", CONTROLLER=2, ZONE="PLAY", CARDTYPE="LOCATION", HEALTH=2, LOCATION_ACTION_COOLDOWN=0),
        # Own Old God on board (1 of 4 abilities used -> 3 left) + Dormant minion (2 turns left)
        *entity(304, "BE_784", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", OLD_GOD=1, TITAN_ABILITY_USED_1=1),
        *entity(305, "TIME_063", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", DORMANT=1, TAG_SCRIPT_DATA_NUM_1=2),
        # Opponent hand has a hidden card created by JAIL_941 (神圣之拥) -> deterministic known_card_id JAIL_941t!
        *entity(310, "JAIL_941", CONTROLLER=2, ZONE="GRAVEYARD", CARDTYPE="SPELL"),
        *entity(311, "", CONTROLLER=2, ZONE="HAND", ZONE_POSITION=1, CREATOR=310),
        # Own Blood-rune Dragon minion (BE_283) + Deathrattle + Rafaam + Starship piece
        *entity(320, "BE_283", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=4, CARDRACE=24, DEATHRATTLE=1, HAS_DARK_GIFT=1),
        *entity(321, "TIME_005t1", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=1),
        *entity(322, "GDB_100", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=3, HEALTH=4, STARSHIP_PIECE=1),
        # Opponent casts 2 Holy spells + 1 Shadow spell
        *entity(330, "HOLY_1", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL", SPELL_SCHOOL=5),
        *entity(331, "HOLY_2", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL", SPELL_SCHOOL=5),
        *entity(332, "SHAD_1", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL", SPELL_SCHOOL=6),
        *local_ready(),
        # Play own BE_283 (4 mana, Dragon, Deathrattle) and TIME_005t1 (Rafaam)
        record("BLOCK_START BlockType=PLAY Entity=320 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(320, "ZONE", "PLAY"),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=PLAY Entity=321 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(321, "ZONE", "PLAY"),
        record("BLOCK_END"),
        # Starship piece dies -> enters Starship pool
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(322, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
        # Top-deck creator (BE_150) puts known card on top; Bottom-deck creator (EDR_978) puts known card on bottom
        *entity(340, "BE_150", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"),
        *entity(341, "TLC_816", CONTROLLER=1, ZONE="DECK", CREATOR=340),
        *entity(342, "EDR_978", CONTROLLER=1, ZONE="GRAVEYARD", CARDTYPE="MINION"),
        *entity(343, "EDR_978", CONTROLLER=1, ZONE="DECK", CREATOR=342),
        # Switch to opponent turn & play 2 Holy + 1 Shadow spells, then switch back to own turn (rotates Kindred!)
        change(2, "CURRENT_PLAYER", 0),
        change(3, "CURRENT_PLAYER", 1),
        record("BLOCK_START BlockType=PLAY Entity=330 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(330, "HOLY_1", CONTROLLER=2, ZONE="GRAVEYARD", CARDTYPE="SPELL", SPELL_SCHOOL=5),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=PLAY Entity=331 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(331, "HOLY_2", CONTROLLER=2, ZONE="GRAVEYARD", CARDTYPE="SPELL", SPELL_SCHOOL=5),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=PLAY Entity=332 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(332, "SHAD_1", CONTROLLER=2, ZONE="GRAVEYARD", CARDTYPE="SPELL", SPELL_SCHOOL=6),
        record("BLOCK_END"),
        change(3, "CURRENT_PLAYER", 0),
        change(2, "CURRENT_PLAYER", 1),
    ]
    feed(adapter, *lines)

    monkeypatch.setattr(main, "adapter", adapter)
    monkeypatch.setattr(main, "mode_adapter", modes)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main.app.state, "service_id", "test-svc", raising=False)
    monkeypatch.setattr(main.app.state, "logs", type("L", (), {"status": lambda self: {"connected": True, "status": "live"}})(), raising=False)

    payload = await main.current_state()
    lt = payload["live_tracker"]

    mc_me = lt["mechanic_counters"]["me"]
    mc_opp = lt["mechanic_counters"]["opponent"]
    assert mc_me["herald"] == 2
    assert mc_me["imbue"] == 3
    assert mc_me["max_mana_cap"] == 15
    assert mc_me["dark_gifts"] == 1
    assert mc_me["minion_mana_spent"] == 5  # 4 (BE_283) + 1 (TIME_005t1)
    assert mc_me["deathrattles_summoned"] == 1
    assert mc_me["rafaam_played"] == 1
    assert mc_me["blood_runes_played"] == 2  # BE_283 has 2 Blood runes & BE_287 is in deck!
    assert "DRAGON" in mc_me["kindred_tribes"]
    assert set(mc_me["active_payoffs"]) >= {"yshaarj", "nzoth", "ghuun", "kindred"}
    assert mc_me["starship"] == {"count": 1, "attack": 3, "health": 4, "pieces": ["GDB_100"]}
    assert mc_opp["spell_school_counts"] == {"HOLY": 2, "SHADOW": 1}

    # Active effects: Quest (with resolved reward_card_id!), Aura, Location, Old God, Dormant
    eff_me = {e["kind"]: e for e in lt["active_effects"]["me"]}
    eff_opp = {e["kind"]: e for e in lt["active_effects"]["opponent"]}
    assert eff_me["old_god"]["remaining_abilities"] == 3 and eff_me["old_god"]["total_abilities"] == 4
    assert eff_me["dormant"]["turns_left"] == 2
    assert eff_opp["quest"] == {
        "kind": "quest", "card_id": "TLC_817t", "progress": 4, "total": 6, "reward_card_id": "TLC_817t3",
    }
    assert eff_opp["aura"] == {"kind": "aura", "card_id": "BE_146", "turns_left": 2}
    assert eff_opp["location"] == {"kind": "location", "card_id": "CATA_301", "durability": 2, "cooldown": 0}

    # Opponent known deck & deterministic generated hand card (JAIL_941 -> JAIL_941t)
    assert lt["opponent_known_deck"] == [{"card_id": "EDR_000", "count": 1}]
    assert lt["held_cards"][0]["known_card_id"] == "JAIL_941t"
    assert lt["deck_order"]["me"] == {"top": ["TLC_816"], "bottom": ["EDR_978"]}
    assert "EDR_000" in lt["faces"] and "JAIL_941t" in lt["faces"] and "TLC_817t3" in lt["faces"]

    # Starship launch clears current piece pool; drawing top card consumes deck_order.me.top
    feed(
        adapter,
        *entity(390, "GDB_905", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", STARSHIP=1),
        *show(341, "TLC_816", CONTROLLER=1, ZONE="HAND"),
        change(201, "ZONE", "HAND"),  # Opponent draws Ysera -> leaves opponent_known_deck!
    )
    lt2 = state_snapshot(adapter, modes)["live_tracker"]
    assert "starship" not in lt2["mechanic_counters"]["me"]
    assert lt2["deck_order"]["me"]["top"] == []
    assert lt2["opponent_known_deck"] == []


# ---------------------------------------------------------------------------
# Reviewer regression tests (Findings #1-#7 + Extra-Turn Kindred + English hints)
# ---------------------------------------------------------------------------
def test_prepare_vs_tradeable_and_hand_metadata_preservation():
    """Finding #1: Tradeable inside DECK_ACTION still shuffles/draws; Prepare preserves turns/source & emits no bogus draw."""
    own_30 = ["JAIL_407", "TRD_1", "TRD_2"] + [f"C_{i}" for i in range(27)]
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(own_30)

    lines = [*opening()]
    for idx in range(30):
        lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    lines.extend(local_ready())
    # Turn 2: both players draw a card; own puts a known card on top via BE_150
    lines.append(change(1, "TURN", 2))
    lines.extend(show(100, "JAIL_407", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", PREPARE=1))
    lines.extend(show(101, "TRD_1", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", TRADEABLE=1))
    lines.append(change(200, "ZONE", "HAND"))
    lines.append(change(200, "ZONE_POSITION", 1))
    lines.extend(entity(340, "BE_150", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"))
    lines.extend(entity(341, "TLC_816", CONTROLLER=1, ZONE="DECK", CREATOR=340))
    # Turn 5: own prepares 100 (T2 -> T5), opponent prepares 200 (T2 -> T5)
    lines.append(change(1, "TURN", 5))
    lines.extend([
        record("BLOCK_START BlockType=DECK_ACTION Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "IS_USING_PREPARE_OPTION", 1),
        change(100, "ZONE", "DECK"),
        change(100, "PREPARED", 1),
        change(100, "ZONE", "HAND"),
        change(100, "IS_USING_PREPARE_OPTION", 0),
        record("BLOCK_END"),
        # Opponent prepares hidden card 200 (PREPARED=1 arrives AFTER HAND->DECK)
        record("BLOCK_START BlockType=DECK_ACTION Entity=200 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(200, "ZONE", "DECK"),
        change(200, "PREPARED", 1),
        change(200, "ZONE", "HAND"),
        change(200, "ZONE_POSITION", 1),
        record("BLOCK_END"),
    ])
    feed(adapter, *lines)
    lt_prep = state_snapshot(adapter, modes)["live_tracker"]
    # Prepare produced NO bogus shuffle, NO cleared deck_order, NO duplicate recent_draws / own_drawn_cards!
    assert lt_prep["shuffle_history"] == [
        {"turn": 2, "side": "me", "card_id": "TLC_816", "source": "CREATED"}
    ]
    assert lt_prep["deck_order"]["me"]["top"] == ["TLC_816"]
    assert "shuffles_in" not in lt_prep["mechanic_counters"]["me"]
    assert adapter.state.own_drawn_cards.count("JAIL_407") == 1
    assert sum(1 for d in adapter.recent_draws if d["card_id"] == "JAIL_407") == 1
    # Opponent prepared card preserved its T2 arrival & 3 turns in hand!
    assert lt_prep["held_cards"] == [{"turns": 3, "source": "deck", "arrival": 2, "prepared": True}]

    # Now own Trades TRD_1 (entity 101) inside BlockType.DECK_ACTION and draws replacement 102!
    feed(
        adapter,
        record("BLOCK_START BlockType=DECK_ACTION Entity=101 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(101, "IS_USING_TRADE_OPTION", 1),
        change(101, "ZONE", "DECK"),
        *show(102, "TRD_2", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        change(101, "IS_USING_TRADE_OPTION", 0),
        record("BLOCK_END"),
    )
    lt_trd = state_snapshot(adapter, modes)["live_tracker"]
    assert any(s["card_id"] == "TRD_1" and s["source"] == "HAND" for s in lt_trd["shuffle_history"])
    assert lt_trd["mechanic_counters"]["me"]["shuffles_in"] == 1
    assert lt_trd["deck_order"]["me"]["top"] == []  # Trade shuffled deck!
    assert "TRD_2" in adapter.state.own_drawn_cards


def test_starship_launchpad_and_relaunch_lifecycle():
    """Finding #2: Unlaunched Launchpad (LAUNCHPAD=1) and relaunched Starships (IS_RELAUNCHED_STARSHIP=1) must not clear pieces."""
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter([f"C_{i}" for i in range(30)])
    feed(
        adapter,
        *opening(),
        *entity(322, "GDB_100", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=3, HEALTH=4, STARSHIP_PIECE=1),
        *entity(323, "GDB_101", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=3, STARSHIP_PIECE=1),
        *local_ready(),
        # Piece #1 dies -> server spawns unlaunched Launchpad (STARSHIP=1 BEFORE LAUNCHPAD=1 in tag order!)
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(322, "ZONE", "GRAVEYARD"),
        *entity(400, "GDB_905", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", STARSHIP=1, LAUNCHPAD=1),
        record("BLOCK_END"),
        # Piece #2 dies -> adds to same launchpad pool
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(323, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
        # Jim Raynor relaunches an old starship (IS_RELAUNCHED_STARSHIP=1) -> must NOT wipe active pool!
        record("BLOCK_START BlockType=POWER Entity=20 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *entity(401, "GDB_905", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", STARSHIP=1, IS_RELAUNCHED_STARSHIP=1),
        record("BLOCK_END"),
    )
    lt1 = state_snapshot(adapter, modes)["live_tracker"]
    assert lt1["mechanic_counters"]["me"]["starship"] == {
        "count": 2, "attack": 5, "health": 7, "pieces": ["GDB_100", "GDB_101"],
    }
    # Player actually launches Launchpad (LAUNCHPAD 1 -> 0) -> clears piece pool!
    feed(adapter, change(400, "LAUNCHPAD", 0))
    lt2 = state_snapshot(adapter, modes)["live_tracker"]
    assert "starship" not in lt2["mechanic_counters"]["me"]


def test_rewind_opponent_keep_no_bogus_return_and_rewound_draw_exact():
    """Finding #3: Rewind covers opponent cards, emits zero bogus return/shuffle, Keep doesn't wipe plays, rewound draw keeps exact."""
    own_30 = ["TIME_003"] + [f"C_{i}" for i in range(29)]
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(own_30)
    lines = [*opening()]
    for idx in range(30):
        lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    lines.extend(local_ready())
    epoch_before_rewind = adapter.draw_epoch
    # Draw TIME_003 (100), play it, draw C_0 (101) during initial timeline, then GAME_RESET rewinds both (101 hidden back to DECK)!
    lines.extend(show(100, "TIME_003", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=3, REWIND=1))
    lines.extend([
        record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "ZONE", "PLAY"),
        *show(101, "C_0", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=GAME_RESET Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "USED_REWIND", 1),
        change(100, "ZONE", "HAND"),
        record("HIDE_ENTITY - Entity=101 tag=ZONE value=DECK"),
        record("BLOCK_END"),
        # Final locked-in timeline: replay TIME_003 (no draw this time)
        record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "ZONE", "PLAY"),
        record("BLOCK_END"),
        # Even if USED_REWIND is re-emitted or Keep happens later, valid play must stay intact!
        change(100, "USED_REWIND", 1),
    ])
    # Opponent plays a hidden Rewind card (200) -> SHOW_ENTITY reveals REWIND=1 inside PLAY -> GAME_RESET -> replay!
    lines.extend([
        change(200, "ZONE", "HAND"),
        record("BLOCK_START BlockType=PLAY Entity=200 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(200, "TIME_003", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", COST=3, REWIND=1),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=GAME_RESET Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(200, "USED_REWIND", 1),
        record("HIDE_ENTITY - Entity=200 tag=ZONE value=HAND"),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=PLAY Entity=200 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(200, "TIME_003", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", COST=3, REWIND=1, USED_REWIND=1),
        record("BLOCK_END"),
    ])
    feed(adapter, *lines)
    lt = state_snapshot(adapter, modes)["live_tracker"]
    assert lt["own_played_counts"] == {"TIME_003": 1}
    assert lt["opponent_played_counts"] == {"TIME_003": 1}
    assert lt["return_history"] == []
    assert lt["shuffle_history"] == []
    assert lt["remaining_deck"]["exact"] is True
    assert lt["remaining_deck"]["deck_size"] == 29
    assert lt["remaining_deck"]["depleted"] == ["TIME_003"]
    assert adapter.draw_epoch > epoch_before_rewind


@pytest.mark.asyncio
async def test_beatrix_persists_across_subsequent_power_only_polls(tmp_path, monkeypatch):
    """Finding #4: Subsequent Power.log-only polls must not overwrite Beatrix's 40-card expanded deck back to 30."""
    root = tmp_path / "Logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    session = root / "Hearthstone_2026_12_31_10_00_00"
    session.mkdir(parents=True)
    deck_code = (
        "AAECAdHnBwjw/gbuqAfvqAfwqAflwQfowQerxged3QcLyaAEupYHy6kHxK4HvrIH4sEH6sEHg8IH3NUHmd0H1+IH"
        "AAEBmt0Hnd0HAAA="
    )
    from hearthstone.deckstrings import parse_deckstring
    cards_parsed, _, _, sb_parsed = parse_deckstring(deck_code)
    all_dbfs = {d for d, _ in cards_parsed} | {d for d, _, _ in sb_parsed}
    dbf_map = {d: ("JAIL_397" if d == BEATRIX_DBF_ID else "JAIL_328" if d == 126618 else f"C_{d}") for d in all_dbfs}

    decks_file = session / "Decks.log"
    power_file = session / "Power.log"
    decks_file.write_text(
        f"D 09:59:58.0000000 Finding Game With Deck:\n"
        f"D 09:59:58.1000000 ### Beatrix\n"
        f"D 09:59:58.1500000 # Deck ID: 999\n"
        f"D 09:59:58.2000000 {deck_code}\n",
        encoding="utf-8",
    )
    init_lines = [*opening()]
    for idx in range(40):
        init_lines.extend(entity(100 + idx, "", CONTROLLER=1, ZONE="DECK"))
    for idx in range(30):
        init_lines.extend(entity(200 + idx, "", CONTROLLER=2, ZONE="DECK"))
    init_lines.extend(local_ready())
    power_file.write_text("\n".join(init_lines) + "\n", encoding="utf-8")

    logs = LiveLogs(
        HearthstoneLogWatcher(),
        StreamingStateAdapter(),
        LogModeAdapter(),
        resolve_deck=lambda dbfs: [dbf_map[d] for d in dbfs if d in dbf_map],
    )
    logs.adapter.tracker_only = True
    await logs.poll()
    assert len(logs.adapter._loaded_ids) == 40
    # Second poll: Power.log-only event (draw 1 card) with NO new Decks.log lines!
    with power_file.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(show(100, "JAIL_328", CONTROLLER=1, ZONE="HAND")) + "\n")
    await logs.poll()
    assert len(logs.adapter._loaded_ids) == 40
    rem = state_snapshot(logs.adapter, logs.modes)["live_tracker"]["remaining_deck"]
    assert rem["exact"] is True and rem["deck_size"] == 39


def test_opponent_known_deck_privacy_and_transform_cleanup():
    """Finding #5: No poll-boundary leak before ZONE=DECK or under SUPPRESS_MILL_ANIMATION, and stale names clear on transform."""
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter([f"C_{i}" for i in range(30)])
    feed(
        adapter,
        *opening(),
        *entity(201, "", CONTROLLER=2, ZONE="DECK"),
        *entity(202, "", CONTROLLER=2, ZONE="DECK"),
        *entity(203, "", CONTROLLER=2, ZONE="DECK"),
        *local_ready(),
        # 201: SHOW_ENTITY inside REVEAL_CARD with START_OF_GAME_KEYWORD BEFORE ZONE=HAND -> must NOT leak at poll boundary!
        record("BLOCK_START BlockType=REVEAL_CARD Entity=21 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("SHOW_ENTITY - Updating Entity=201 CardID=PRIVATE_LEAK"),
        record("    tag=START_OF_GAME_KEYWORD value=1"),
    )
    snap_mid = state_snapshot(adapter, modes)["live_tracker"]
    assert snap_mid["opponent_known_deck"] == []
    assert "PRIVATE_LEAK" not in json.dumps(snap_mid)
    feed(adapter, record("    tag=ZONE value=HAND"), record("BLOCK_END"))

    # 202: SHOW_ENTITY split across poll right after ZONE=DECK + REVEALED=1 BEFORE SUPPRESS_MILL_ANIMATION=1!
    feed(
        adapter,
        record("SHOW_ENTITY - Updating Entity=202 CardID=SUPPRESSED_CARD"),
        record("    tag=CONTROLLER value=2"),
        record("    tag=ZONE value=DECK"),
        record("    tag=REVEALED value=1"),
    )
    snap_mid_suppressed = state_snapshot(adapter, modes)
    assert snap_mid_suppressed["live_tracker"]["opponent_known_deck"] == []
    assert "SUPPRESSED_CARD" not in json.dumps(snap_mid_suppressed)
    feed(adapter, record("    tag=SUPPRESS_MILL_ANIMATION value=1"), record("BLOCK_END"))
    assert state_snapshot(adapter, modes)["live_tracker"]["opponent_known_deck"] == []

    # 203: Legitimate Start-of-Game reveal in DECK, then transformed via CHANGE_ENTITY -> clears stale name!
    feed(
        adapter,
        record("BLOCK_START BlockType=REVEAL_CARD Entity=21 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(203, "EDR_000", CONTROLLER=2, ZONE="DECK", START_OF_GAME_KEYWORD=1),
        record("BLOCK_END"),
    )
    assert state_snapshot(adapter, modes)["live_tracker"]["opponent_known_deck"] == [{"card_id": "EDR_000", "count": 1}]
    feed(adapter, record("CHANGE_ENTITY - Updating Entity=203 CardID="))
    assert state_snapshot(adapter, modes)["live_tracker"]["opponent_known_deck"] == []


def test_deck_order_setaside_unknown_draw_bottom_and_empty_cleanup():
    """Finding #6: SETASIDE->DECK keeps card_id, unknown "" draw pops top, bottom clears on draw/empty deck."""
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter(["C_0", "C_1"])
    feed(
        adapter,
        *opening(),
        *entity(100, "", CONTROLLER=1, ZONE="DECK"),
        *entity(101, "", CONTROLLER=1, ZONE="DECK"),
        *local_ready(),
        # Discover-to-top creates entity 341 in SETASIDE then TAG_CHANGE moves ZONE->DECK
        *entity(340, "BE_150", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"),
        *entity(341, "TLC_816", CONTROLLER=1, ZONE="SETASIDE", CREATOR=340),
        change(341, "ZONE", "DECK"),
        *entity(342, "EDR_978", CONTROLLER=1, ZONE="GRAVEYARD", CARDTYPE="MINION"),
        *entity(343, "EDR_978", CONTROLLER=1, ZONE="DECK", CREATOR=342),
    )
    lt1 = state_snapshot(adapter, modes)["live_tracker"]
    assert lt1["deck_order"]["me"] == {"top": ["TLC_816"], "bottom": ["EDR_978"]}
    assert "shuffles_in" not in lt1["mechanic_counters"]["me"]  # Top/bottom placements don't count as shuffles!

    # Non-top retrieval (entity 100 != top entity 341) must NOT pop TLC_816 from top!
    feed(adapter, change(100, "ZONE", "HAND"))
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"] == {"top": ["TLC_816"], "bottom": ["EDR_978"]}
    # Drawing the actual top entity (341, even anonymously without SHOW_ENTITY) consumes top; drawing bottom consumes bottom!
    feed(adapter, change(341, "ZONE", "HAND"))
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"] == {"top": [], "bottom": ["EDR_978"]}
    feed(adapter, *show(343, "EDR_978", CONTROLLER=1, ZONE="HAND"))
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"] == {"top": [], "bottom": []}

    # Re-add a bottom card, then empty the deck completely -> deck_order clears cleanly!
    feed(
        adapter,
        *entity(344, "EDR_978", CONTROLLER=1, ZONE="DECK", CREATOR=342),
        change(101, "ZONE", "GRAVEYARD"),
        change(344, "ZONE", "GRAVEYARD"),
    )
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"] == {"top": [], "bottom": []}


def test_opponent_disguised_cross_side_play_and_extra_turn_kindred(tmp_path):
    """Finding #7 + Minor #1/#3: Opponent Disguised plays attribute to opponent; extra turn rotates Kindred; English Kindred hint."""
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter([f"C_{i}" for i in range(30)])
    feed(
        adapter,
        *opening(),
        *entity(200, "", CONTROLLER=2, ZONE="HAND"),
        *entity(201, "", CONTROLLER=2, ZONE="HAND"),
        *entity(202, "", CONTROLLER=2, ZONE="HAND"),
        *entity(100, "DRAG_1", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=2, CARDRACE=24),
        *local_ready(),
        # Case A: Opponent Disguised minion flips CONTROLLER via TAG_CHANGE BEFORE SHOW_ENTITY!
        record("BLOCK_START BlockType=PLAY Entity=200 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(200, "CONTROLLER", 1),
        *show(200, "JAIL_442", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", COST=2, DISGUISED=1),
        record("BLOCK_END"),
        # Case B: Opponent Disguised minion flips CONTROLLER INLINE inside SHOW_ENTITY before DISGUISED=1!
        record("BLOCK_START BlockType=PLAY Entity=201 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(201, "JAIL_443", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", COST=3, DISGUISED=1),
        record("BLOCK_END"),
        # Case C: Non-Disguised SHOW_ENTITY with CONTROLLER flip inside PLAY must NEVER leak mid-packet or after BLOCK_END!
        record("BLOCK_START BlockType=PLAY Entity=202 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        *show(202, "BOGUS_STEAL", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", COST=3),
    )
    snap_mid_case_c = state_snapshot(adapter, modes)
    assert "BOGUS_STEAL" not in json.dumps(snap_mid_case_c)
    feed(
        adapter,
        record("BLOCK_END"),
        # Extra turn for same player (turn 1 -> turn 2, same CURRENT_PLAYER=1) rotates Kindred!
        record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "ZONE", "PLAY"),
        record("BLOCK_END"),
        change(1, "TURN", 2),
        change(2, "CURRENT_PLAYER", 1),
    )
    full_snap = state_snapshot(adapter, modes)
    lt = full_snap["live_tracker"]
    assert lt["opponent_played_counts"] == {"JAIL_442": 1, "JAIL_443": 1}
    assert "BOGUS_STEAL" not in json.dumps(full_snap)
    assert "DRAGON" in lt["mechanic_counters"]["me"]["kindred_tribes"]

    # English Kindred text + malformed runeCost safety
    store = KnowledgeStore(tmp_path / "en.db")
    store.import_cards([
        {"id": "EN_KIN", "dbfId": 1, "name": "Sunbloom", "text": "<b>Kindred:</b> Costs (2) less.",
         "runeCost": {"blood": "invalid"}},
    ])
    hints = store.get_card_mechanic_hints(["EN_KIN"])
    assert hints["EN_KIN"] == {"blood_runes": 0, "is_kindred": True}


def test_codex_review_p2_fixes_flag_ahead_kindred_dr_summons_and_shuffles():
    """Verify all 4 Codex PR #118 review findings:
    1. Flag-ahead CURRENT_PLAYER before TURN does not double-rotate Kindred.
    2. Deathrattle summons count replay after bounce, and ignore post-entry buff/steal.
    3. Re-shuffling a card previously created by a top-deck creator does not misclassify as top-deck placement.
    4. Board-to-deck (PLAY -> DECK) shuffles increment shuffles_in.
    """
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    modes = make_mode_adapter([f"C_{i}" for i in range(30)])
    feed(
        adapter,
        *opening(),
        *entity(100, "DR_MINION", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=2, CARDRACE=24, DEATHRATTLE=1),
        *entity(101, "VANILLA", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", COST=2),
        *entity(200, "OPP_DR", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", COST=3, DEATHRATTLE=1),
        *entity(340, "BE_150", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION"),
        *local_ready(),
        # 1) Play DR_MINION (Dragon + Deathrattle) -> summons = 1; bounce to HAND & replay -> summons = 2!
        record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "ZONE", "PLAY"),
        record("BLOCK_END"),
        change(100, "ZONE", "HAND"),
        record("BLOCK_START BlockType=PLAY Entity=100 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(100, "ZONE", "PLAY"),
        record("BLOCK_END"),
        # Granting DEATHRATTLE to VANILLA already in PLAY & stealing OPP_DR already in PLAY must NOT count as summons!
        change(101, "DEATHRATTLE", 1),
        change(200, "CONTROLLER", 1),
        # 2) BE_150 creates TLC_816 on top -> draw TLC_816 -> later randomly shuffle TLC_816 back HAND -> DECK!
        *entity(341, "TLC_816", CONTROLLER=1, ZONE="DECK", CREATOR=340),
        *show(341, "TLC_816", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL"),
        *entity(342, "OTHER_TOP", CONTROLLER=1, ZONE="DECK", CREATOR=340),
        change(341, "ZONE", "DECK"),  # Random shuffle from HAND (not BE_150!) -> clears deck_order & increments shuffles_in!
        # 3) Shuffle VANILLA directly PLAY -> DECK -> also increments shuffles_in!
        change(101, "ZONE", "DECK"),
        # 4) Flag-ahead turn transition: CURRENT_PLAYER flips BEFORE TURN increments -> Kindred must rotate ONLY ONCE!
        # First switch to opponent (flag-ahead TURN 2), then back to me (flag-ahead TURN 3) so Dragon is in last_turn_tribes!
        change(2, "CURRENT_PLAYER", 0),
        change(3, "CURRENT_PLAYER", 1),
        change(1, "TURN", 2),
        change(3, "RESOURCES", 2),
        change(3, "CURRENT_PLAYER", 0),
        change(2, "CURRENT_PLAYER", 1),
        change(1, "TURN", 3),
        change(2, "RESOURCES", 3),  # Second player-entity update AFTER TURN must NOT double-rotate Kindred!
    )
    lt = state_snapshot(adapter, modes)["live_tracker"]
    mc = lt["mechanic_counters"]["me"]
    assert mc["deathrattles_summoned"] == 2
    assert mc["shuffles_in"] == 2
    assert lt["deck_order"]["me"]["top"] == []
    assert "DRAGON" in mc["kindred_tribes"]

    # 5) Unknown top-deck placement above a known top card invalidates known-top order (no false next-draw claim)
    # 6) Buffed Starship piece stats frozen before graveyard cleanup inside DEATHS block!
    feed(
        adapter,
        *entity(343, "KNOWN_TOP", CONTROLLER=1, ZONE="DECK", CREATOR=340),
        *entity(344, "", CONTROLLER=1, ZONE="DECK", CREATOR=340),  # Hidden top placement -> invalidates top!
        *entity(350, "GDB_100", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=6, HEALTH=8, STARSHIP_PIECE=1),
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(350, "ZONE", "GRAVEYARD"),
        # Server resets buffed stats & clears STARSHIP_PIECE in GRAVEYARD before DEATHS BLOCK_END!
        change(350, "ATK", 3),
        change(350, "HEALTH", 4),
        change(350, "STARSHIP_PIECE", 0),
        record("BLOCK_END"),
    )
    lt2 = state_snapshot(adapter, modes)["live_tracker"]
    assert lt2["deck_order"]["me"]["top"] == []
    assert lt2["mechanic_counters"]["me"]["starship"] == {
        "count": 1, "attack": 6, "health": 8, "pieces": ["GDB_100"],
    }

    # 7) Late-recognized opponent Prepare preserves opponent's known deck_order!
    # 8) Discounted minion whose COST resets after entering PLAY freezes its paid hand cost for Y'Shaarj!
    adapter.counters.push_deck_order("opponent", "top", "EDR_000")
    feed(
        adapter,
        *entity(210, "", CONTROLLER=2, ZONE="HAND", ZONE_POSITION=1),
        record("BLOCK_START BlockType=DECK_ACTION Entity=210 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(210, "ZONE", "DECK"),
        change(210, "PREPARED", 1),
        change(210, "ZONE", "HAND"),
        record("BLOCK_END"),
        # Own 5-cost minion discounted to 2 in hand; COST resets back to 5 once it enters PLAY before BLOCK_END
        *entity(120, "DISCOUNTED_M", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION", COST=2),
        record("BLOCK_START BlockType=PLAY Entity=120 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(120, "ZONE", "PLAY"),
        change(120, "COST", 5),
        record("BLOCK_END"),
    )
    lt3 = state_snapshot(adapter, modes)["live_tracker"]
    assert lt3["deck_order"]["opponent"]["top"] == ["EDR_000"]
    # Prior minion_mana_spent was 4 (DR_MINION played twice at cost 2); DISCOUNTED_M adds 2 (not 5) -> 6!
    assert lt3["mechanic_counters"]["me"]["minion_mana_spent"] == 6

    # 9) Generated FULL_ENTITY with inline tags arriving ZONE=DECK, CREATOR=..., CONTROLLER=... (controller last!)
    adapter.counters.push_deck_order("me", "top", "SHOULD_CLEAR")
    feed(
        adapter,
        *entity(360, "TIME_025t", ZONE="DECK", CREATOR=120, CONTROLLER=1),
    )
    lt4 = state_snapshot(adapter, modes)["live_tracker"]
    assert lt4["deck_order"]["me"]["top"] == []
    assert lt4["mechanic_counters"]["me"]["shuffles_in"] == 3
    assert any(s["card_id"] == "TIME_025t" and s["source"] == "CREATED" for s in lt4["shuffle_history"])

    # 10) Transforming a card while in DECK invalidates stale deck_order markers!
    feed(
        adapter,
        *entity(361, "TLC_816", CONTROLLER=1, ZONE="DECK", CREATOR=340),
    )
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"]["top"] == ["TLC_816"]
    feed(adapter, record("CHANGE_ENTITY - Updating Entity=361 CardID=TRANSFORMED_SPELL"))
    assert state_snapshot(adapter, modes)["live_tracker"]["deck_order"]["me"]["top"] == []

    # 11) Anonymous draws reaching known bottom entries trim bottom to remaining deck size!
    a2 = StreamingStateAdapter()
    a2.tracker_only = True
    feed(
        a2,
        *opening(),
        *entity(200, "", CONTROLLER=2, ZONE="DECK"),
        *entity(201, "", CONTROLLER=2, ZONE="DECK"),
        *local_ready(),
    )
    a2.counters.push_deck_order("opponent", "bottom", "BOT_A")
    a2.counters.push_deck_order("opponent", "bottom", "BOT_B")
    assert state_snapshot(a2, modes)["live_tracker"]["deck_order"]["opponent"]["bottom"] == ["BOT_A", "BOT_B"]
    feed(a2, change(200, "ZONE", "HAND"))  # Opponent deck shrinks from 2 -> 1 -> BOT_A consumed, only BOT_B remains!
    assert state_snapshot(a2, modes)["live_tracker"]["deck_order"]["opponent"]["bottom"] == ["BOT_B"]

    # 12) Bottom marker cap keeps the true bottommost 6 entries (last 6), not the oldest 6!
    a2.counters.clear_deck_order("opponent")
    for ch in "ABCDEFG":
        a2.counters.push_deck_order("opponent", "bottom", f"BOT_{ch}")
    assert [cid for _, cid in a2.counters.deck_order["opponent"]["bottom"]] == [f"BOT_{ch}" for ch in "BCDEFG"]
