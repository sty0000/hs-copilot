"""Tests for Step 1 & Step 2 constructed ladder parity (accuracy, named secrets, counters, resurrect, shuffle)."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from hearthstone import deckstrings
from hearthstone.enums import FormatType

from app import main
from app.game import StreamingStateAdapter
from app.game.secrets import classify_secret_trigger, load_secret_catalog, resolve_secret_slot
from app.knowledge import KnowledgeStore
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs, STALE_AFTER_SECONDS
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, opening, power, record
from test_live_outcomes import COMPLETE, consumer, tag


def change(eid, tag_name, value):
    return record(f"TAG_CHANGE Entity={eid} tag={tag_name} value={value}")


def feed(adapter: StreamingStateAdapter, *lines: str) -> None:
    for line in lines:
        adapter.apply(line)
        assert not adapter.parse_error


def make_catalog_db(tmp_path):
    store = KnowledgeStore(tmp_path / "cards.db")
    store.import_cards([
        {"id": "CORE_EX1_287", "name": "法术反制", "cardClass": "MAGE", "cost": 3, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当你的对手施放一个法术时，反制该法术。"},
        {"id": "CORE_LOOT_101", "name": "爆炸符文", "cardClass": "MAGE", "cost": 3, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>在你的对手使用一张随从牌后，对该随从造成6点伤害。"},
        {"id": "CORE_EX1_289", "name": "寒冰护体", "cardClass": "MAGE", "cost": 3, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当你的英雄受到攻击时，获得8点护甲值。"},
        {"id": "CORE_BAR_812", "name": "绿洲盟军", "cardClass": "MAGE", "cost": 3, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当一个友方随从受到攻击时，召唤一个3/6的水元素。"},
        {"id": "EX1_295", "name": "寒冰屏障", "cardClass": "MAGE", "cost": 3, "set": "EXPERT1",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当你的英雄将要承受致命伤害时，防止这些伤害。"},
        {"id": "EX1_594", "name": "蒸发", "cardClass": "MAGE", "cost": 3, "set": "EXPERT1",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当一个随从攻击你的英雄，将其消灭。"},
        {"id": "CORE_EX1_610", "name": "爆炸陷阱", "cardClass": "HUNTER", "cost": 2, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当你的英雄受到攻击，对所有敌人造成2点伤害。"},
        {"id": "CORE_GIL_577", "name": "捕鼠陷阱", "cardClass": "HUNTER", "cost": 2, "set": "CORE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>当你的对手在一回合中使用三张牌后，召唤一只6/6的老鼠。"},
        {"id": "LOE_021", "name": "毒镖陷阱", "cardClass": "HUNTER", "cost": 2, "set": "LOE",
         "type": "SPELL", "collectible": True, "mechanics": ["SECRET"],
         "text": "<b>奥秘：</b>在对方使用英雄技能后，随机对一个敌人造成5点伤害。"},
        {"id": "ETC_080", "name": "乐队经理精英牛头人酋长", "cardClass": "NEUTRAL", "cost": 4, "dbfId": 90749,
         "set": "BATTLE_OF_THE_BANDS", "type": "MINION", "collectible": True, "text": "战吼：备牌"},
        {"id": "CS2_029", "name": "火球术", "cardClass": "MAGE", "cost": 4, "dbfId": 315,
         "set": "CORE", "type": "SPELL", "collectible": True, "text": "造成6点伤害。"},
        {"id": "CS2_189", "name": "精灵弓箭手", "cardClass": "NEUTRAL", "cost": 1, "dbfId": 389,
         "set": "CORE", "type": "MINION", "collectible": True, "text": "战吼：造成1点伤害。"},
        {"id": "CS2_231", "name": "小精灵", "cardClass": "NEUTRAL", "cost": 0, "dbfId": 179,
         "set": "CORE", "type": "MINION", "collectible": True, "text": ""},
    ], patch="test-31.0")
    return store


def test_late_creator_on_opening_deck_card_preserves_exact_deck_odds():
    """Real Power.log bug: Fabled/C'Thun starting deck card gaining CREATOR on draw."""
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.state.decks.card_ids = ["OWN", "BE_013", "A", "B"]
    lines = [
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        *entity(4, "", CONTROLLER=1, ZONE="DECK"),
        *entity(5, "", CONTROLLER=2, ZONE="DECK"),
        *entity(6, "OWN", CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION"),
        *entity(16, "", CONTROLLER=2, ZONE="DECK"),
        *entity(17, "", CONTROLLER=2, ZONE="DECK"),
        *local_action(),
        record("SHOW_ENTITY - Updating Entity=16 CardID=BE_013"),
        record("    tag=CONTROLLER value=2"),
        record("    tag=CARDTYPE value=MINION"),
        record("    tag=ZONE value=HAND"),
        record("    tag=CREATOR value=36"),
    ]
    feed(adapter, *lines)
    adapter.sync_deck_size(modes.state.decks.card_ids)
    assert adapter.instances.cards[16].origin == "deck"
    assert adapter.instances.cards[16].original_id == "BE_013"
    rem = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert rem["exact"] is True
    assert rem["deck_size"] == 2
    assert {row["card_id"] for row in rem["cards"]} == {"A", "B"}


@pytest.mark.asyncio
async def test_reconnect_localized_you_resolves_victory_from_root_play_battletag(power):
    """Real Power.log bug: Chinese reconnect PlayerName=你 + BattleTag PLAYSTATE=WON."""
    results = []
    logs = consumer(results)
    lines = [
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=19"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        *entity(6, "OWN", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        *entity(7, "", CONTROLLER=2, ZONE="DECK"),
        record("BuildNumber=258741", "DebugPrintGame"),
        record("GameType=GT_RANKED", "DebugPrintGame"),
        record("FormatType=FT_STANDARD", "DebugPrintGame"),
        record("PlayerID=1, PlayerName=你", "DebugPrintGame"),
        record("PlayerID=2, PlayerName=UNKNOWN HUMAN PLAYER", "DebugPrintGame"),
        *local_action(),
        record("BLOCK_START BlockType=PLAY Entity=6 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("    TAG_CHANGE Entity=PlayerOne#1234 tag=RESOURCES_USED value=3"),
        record("    TAG_CHANGE Entity=PlayerOne#1234 tag=NUM_CARDS_PLAYED_THIS_TURN value=1"),
        record("    TAG_CHANGE Entity=6 tag=ZONE value=PLAY"),
        record("BLOCK_END"),
        tag("PlayerOne#1234", "WON"),
        tag("UNKNOWN HUMAN PLAYER", "LOST"),
        COMPLETE,
    ]
    power.write_text("".join(lines), encoding="utf8")
    await logs.poll()
    assert [outcome for _, outcome in results] == ["win"]
    assert logs.adapter.format_type == "standard"
    assert logs.adapter.game_type == "ranked"
    assert logs.adapter.build_number == 258741


@pytest.mark.asyncio
async def test_reconnect_conflicting_play_battletags_remain_unknown(power):
    results = []
    logs = consumer(results)
    lines = [
        *opening()[:5],
        *entity(6, "OWN", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        *entity(7, "OWN2", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        record("PlayerID=1, PlayerName=你", "DebugPrintGame"),
        *local_action(),
        record("BLOCK_START BlockType=PLAY Entity=6 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("    TAG_CHANGE Entity=Alpha#1111 tag=RESOURCES_USED value=1"),
        record("BLOCK_END"),
        record("BLOCK_START BlockType=PLAY Entity=7 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("    TAG_CHANGE Entity=Beta#2222 tag=RESOURCES_USED value=2"),
        record("BLOCK_END"),
        tag("Alpha#1111", "WON"),
        COMPLETE,
    ]
    power.write_text("".join(lines), encoding="utf8")
    await logs.poll()
    assert [outcome for _, outcome in results] == ["unknown"]


@pytest.mark.asyncio
async def test_active_turn_timeout_prevents_false_stale_while_thinking(power, monkeypatch):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    lines = [
        *opening(),
        change(3, "TIMEOUT", 75),
        change(3, "CURRENT_PLAYER", 1),
        *local_action(),
    ]
    power.write_text("".join(lines), encoding="utf8")
    await logs.poll()
    base = logs.last_event_at
    assert logs.status()["stale_after_seconds"] == 105
    # Thinking for 60s inside a 75s Hearthstone turn must stay live!
    monkeypatch.setattr("app.logs.live.time.time", lambda: base + 60)
    assert logs.status()["status"] == "live"
    # Exceeding timeout + 30s grace (105s) marks stale.
    monkeypatch.setattr("app.logs.live.time.time", lambda: base + 106)
    assert logs.status()["status"] == "stale"
    # Once game finishes, threshold returns to STALE_AFTER_SECONDS.
    monkeypatch.setattr("app.logs.live.time.time", lambda: base + 1)
    with power.open("a", encoding="utf8") as handle:
        handle.write(COMPLETE)
    await logs.poll()
    assert logs.status()["stale_after_seconds"] == STALE_AFTER_SECONDS


def test_public_opponent_coin_and_modern_coin_skins():
    adapter = StreamingStateAdapter()
    lines = [
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("    tag=FIRST_PLAYER value=1"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        *entity(10, "", CONTROLLER=1, ZONE="DECK"),
        *entity(11, "", CONTROLLER=2, ZONE="DECK"),
        *entity(12, "", CONTROLLER=2, ZONE="DECK"),
        *entity(13, "", CONTROLLER=2, ZONE="DECK"),
        *entity(14, "", CONTROLLER=2, ZONE="DECK"),
        *entity(6, "OWN", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        change(11, "ZONE", "HAND"), change(11, "ZONE_POSITION", 1),
        change(12, "ZONE", "HAND"), change(12, "ZONE_POSITION", 2),
        change(13, "ZONE", "HAND"), change(13, "ZONE_POSITION", 3),
        change(14, "ZONE", "HAND"), change(14, "ZONE_POSITION", 4),
        # Opponent Coin created directly in HAND pos 5 with NO CardID exposed
        *entity(78, "", CONTROLLER=2, ZONE="HAND", ZONE_POSITION=5),
        *local_action(),
    ]
    feed(adapter, *lines)
    held = state_snapshot(adapter, LogModeAdapter())["live_tracker"]["held_cards"]
    assert [h["source"] for h in held] == ["deck", "deck", "deck", "deck", "coin"]


def test_named_secrets_multi_secret_probes_and_hidden_invariance(tmp_path):
    store = make_catalog_db(tmp_path)
    catalog = load_secret_catalog(store)

    # Standard Mage: 4 secrets in CORE (Counterspell, Explosive Runes, Ice Barrier, Oasis Ally)
    res0 = resolve_secret_slot(catalog, opponent_class="MAGE", format_type="standard", probes=[])
    assert res0["pool_scope"] == "class_format"
    assert {c["card_id"] for c in res0["named_candidates"]} == {
        "CORE_EX1_287", "CORE_LOOT_101", "CORE_EX1_289", "CORE_BAR_812",
    }

    # Probe 1: spell cast did not trigger -> eliminates Counterspell
    # Probe 2: hero attacked by minion did not trigger -> eliminates Ice Barrier
    probes = [
        {"action": "spell", "turn": 3, "opp_board_space": True, "own_has_minion": True},
        {"action": "attack_hero_minion", "turn": 4, "opp_board_space": True, "own_has_minion": True, "attacker_is_minion": True},
    ]
    res1 = resolve_secret_slot(catalog, opponent_class="MAGE", format_type="standard", probes=probes)
    assert {c["card_id"] for c in res1["named_candidates"]} == {"CORE_LOOT_101", "CORE_BAR_812"}
    elim = {e["card_id"]: e for e in res1["eliminated_cards"]}
    assert elim["CORE_EX1_287"]["turn"] == 3 and elim["CORE_EX1_287"]["reason"] == "施法未触发"
    assert elim["CORE_EX1_289"]["turn"] == 4 and elim["CORE_EX1_289"]["reason"] == "随从攻脸未触发"

    # Wild Mage includes Ice Block which is conditional ("other") and NEVER falsely eliminated
    res_wild = resolve_secret_slot(catalog, opponent_class="MAGE", format_type="wild", probes=probes)
    wild_cands = {c["card_id"] for c in res_wild["named_candidates"]}
    assert "EX1_295" in wild_cands  # Ice Block preserved
    assert "EX1_594" not in wild_cands  # Vaporize eliminated by attack_hero_minion

    # Off-class creator (Perjury / Hanar) -> unknown_pool
    res_uncertain = resolve_secret_slot(catalog, opponent_class="ROGUE", format_type="wild",
                                        creator_card_id="MAW_018", probes=probes)
    assert res_uncertain["pool_scope"] == "unknown_pool" and res_uncertain["named_candidates"] == []

    # Live multi-secret attack + hero-power + spell probes with hidden-identity substitution invariance
    def run_multi(hidden_a: str, hidden_b: str):
        a = StreamingStateAdapter()
        a.tracker_only = True
        feed(
            a,
            *opening(),
            record("FormatType=FT_STANDARD", "DebugPrintGame"),
            *entity(20, "HERO_08", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
            change(2, "HERO_ENTITY", 20),
            *entity(21, "HERO_05", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="HUNTER", HEALTH=30),
            change(3, "HERO_ENTITY", 21),
            *entity(22, "HERO_05bp", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO_POWER", COST=2),
            *entity(23, "CS2_189", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
            *local_action(),
            change(3, "CURRENT_PLAYER", 1),
            *entity(30, hidden_a, CONTROLLER=1, ZONE="SECRET", SECRET=1),
            *entity(31, hidden_b, CONTROLLER=1, ZONE="SECRET", SECRET=1),
            # Attack opponent hero with minion -> neither triggers
            record("BLOCK_START BlockType=ATTACK Entity=23 EffectCardId= EffectIndex=-1 Target=20 SubOption=-1"),
            record("BLOCK_END"),
            # Cast a spell -> neither triggers
            *entity(40, "CS2_029", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL", SPELL_SCHOOL=2),
            record("BLOCK_START BlockType=PLAY Entity=40 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
            change(40, "ZONE", "GRAVEYARD"),
            record("BLOCK_END"),
        )
        snap = state_snapshot(a, LogModeAdapter())
        assert hidden_a not in json.dumps(snap) and hidden_b not in json.dumps(snap)
        snap["live_tracker"].pop("elapsed_seconds")
        return snap

    s1 = run_multi("SECRET_ALPHA", "SECRET_BETA")
    s2 = run_multi("SECRET_GAMMA", "SECRET_DELTA")
    assert s1 == s2
    slots = s1["live_tracker"]["secret_slots"]
    assert len(slots) == 2
    for slot in slots:
        actions = {p["action"] for p in slot["probes"]}
        assert actions == {"attack_hero_minion", "spell"}
    # Also verify spell counter & FIRE school tracked
    assert s1["live_tracker"]["mechanic_counters"]["me"]["spells_played"] == 1
    assert s1["live_tracker"]["mechanic_counters"]["me"]["spell_schools"] == ["FIRE"]


def test_mechanic_counters_resurrect_pool_effective_attack_and_shuffle():
    a = StreamingStateAdapter()
    feed(
        a,
        *opening(),
        change(2, "CORPSES", 10), change(2, "CORPSES_SPENT_THIS_GAME", 3),
        change(3, "CORPSES", 5), change(3, "EXCAVATE_COUNTER", 2),
        change(3, "NUM_CARDS_PLAYED_THIS_TURN", 3), change(3, "ELEMENTAL_POWERED_UP", 1),
        change(3, "CURRENT_PLAYER", 1),
        # Own board: 4/4 Windfury (ready -> 8 atk), 5/5 Frozen (0 ready), Hero + 3/2 weapon (3 ready)
        *entity(50, "M_WIND", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=4, HEALTH=4, WINDFURY=1),
        *entity(51, "M_FROZ", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=5, HEALTH=5, FROZEN=1),
        *entity(52, "HERO_01", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", ATK=3, HEALTH=30),
        *entity(53, "WPN_1", CONTROLLER=2, ZONE="PLAY", CARDTYPE="WEAPON", ATK=3, DURABILITY=2),
        *local_action(),
        change(2, "MULLIGAN_STATE", "DONE"), change(3, "MULLIGAN_STATE", "DONE"),
        # Shuffle own hand card back to deck (Tradeable)
        *entity(60, "TRADE_CARD", CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION"),
        change(60, "ZONE", "DECK"),
        # Opponent minion dies -> resurrect pool
        *entity(61, "OPP_MINION", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
        record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(61, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
        # Opponent minion bounced PLAY -> HAND -> public known_card_id
        *entity(62, "BOUNCED_MINION", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=3, HEALTH=3),
        change(62, "ZONE", "HAND"),
    )
    lt = state_snapshot(a, LogModeAdapter())["live_tracker"]
    assert lt["effective_attack"][0] == 11  # 4*2 windfury + 3 hero
    assert lt["weapons"][0] == {"card_id": "WPN_1", "attack": 3, "durability": 2}
    mc_me = lt["mechanic_counters"]["me"]
    assert mc_me["corpses"] == 5 and mc_me["excavate"] == 2 and mc_me["cards_played_this_turn"] == 3
    assert mc_me["elemental_active"] is True
    assert lt["mechanic_counters"]["opponent"]["corpses"] == 7
    assert lt["resurrect_pool"]["opponent"]["total"] == 1
    assert lt["resurrect_pool"]["opponent"]["minions"][0]["card_id"] == "OPP_MINION"
    assert lt["shuffle_history"] == [{"turn": 3, "side": "me", "card_id": "TRADE_CARD", "source": "HAND"}]
    bounced = [h for h in lt["held_cards"] if h.get("known_card_id") == "BOUNCED_MINION"]
    assert len(bounced) == 1 and bounced[0]["source"] == "returned"
    # HideEntity clears public known_card_id
    feed(a, record("HIDE_ENTITY - Entity=62 tag=ZONE value=HAND"))
    lt2 = state_snapshot(a, LogModeAdapter())["live_tracker"]
    assert not any(h.get("known_card_id") == "BOUNCED_MINION" for h in lt2["held_cards"])


def test_decks_log_sideboards_resolved_in_api_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path / "logs"))
    code = deckstrings.write_deckstring(
        [(90749, 1), (315, 2), (389, 2), (179, 25)],
        [637],
        FormatType.FT_STANDARD,
        [(315, 1, 90749), (389, 1, 90749)],
    )
    with TestClient(main.app) as client:
        main.store.import_cards([
            {"id": "ETC_080", "name": "乐队经理精英牛头人酋长", "cardClass": "NEUTRAL", "cost": 4, "dbfId": 90749, "type": "MINION", "collectible": True},
            {"id": "CS2_029", "name": "火球术", "cardClass": "MAGE", "cost": 4, "dbfId": 315, "type": "SPELL", "collectible": True},
            {"id": "CS2_189", "name": "精灵弓箭手", "cardClass": "NEUTRAL", "cost": 1, "dbfId": 389, "type": "MINION", "collectible": True},
            {"id": "CS2_231", "name": "小精灵", "cardClass": "NEUTRAL", "cost": 0, "dbfId": 179, "type": "MINION", "collectible": True},
        ])
        for line in [
            "D 01:00:00.0000000 Finding Game With Deck:",
            "D 01:00:00.0000001 My ETC Deck",
            "D 01:00:00.0000002 Deck ID: 42",
            f"D 01:00:00.0000003 {code}",
        ]:
            main.mode_adapter.apply("Decks.log", line)
        resp = client.get("/api/state").json()
        sb = resp["live_tracker"]["sideboard"]
        assert {(row["owner_card_id"], row["card_id"], row["count"]) for row in sb} == {
            ("ETC_080", "CS2_029", 1),
            ("ETC_080", "CS2_189", 1),
        }
        assert resp["live_tracker"]["faces"]["ETC_080"]["name"] == "乐队经理精英牛头人酋长"


def test_log_config_inspection_reports_missing_incomplete_ok_and_override(tmp_path, monkeypatch):
    from app.logs.watcher import LOG_CONFIG_SNIPPET, LOG_NAMES, inspect_log_config

    assert "Zone.log" not in LOG_NAMES
    monkeypatch.delenv("HS_LOGS_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    missing = inspect_log_config()
    assert missing["status"] == "missing" and "Power.Verbose" in missing["missing"]

    cfg = tmp_path / "Blizzard" / "Hearthstone" / "log.config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("[Power]\nFilePrinting=True\nVerbose=False\n", encoding="utf8")
    incomplete = inspect_log_config()
    assert incomplete["status"] == "incomplete"
    assert set(incomplete["missing"]) == {"Power.Verbose", "Decks.FilePrinting"}

    cfg.write_text(LOG_CONFIG_SNIPPET, encoding="utf8")
    assert inspect_log_config() == {"status": "ok", "missing": []}

    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path))
    assert inspect_log_config() == {"status": "override", "missing": []}


def test_import_local_cards_replace_resolves_cross_patch_dbf_conflicts(tmp_path):
    from app.knowledge.import_cards import import_local_cards

    store = KnowledgeStore(tmp_path / "catalog.db")
    import_local_cards(store, {"cards": [
        {"id": "OLD_ID", "dbfId": 1001, "name": "旧卡", "cost": 2, "attack": 2, "health": 3},
    ], "patch": "30.0"})
    with pytest.raises(ValueError, match="dbfId"):
        import_local_cards(store, {"cards": [
            {"id": "NEW_ID", "dbfId": 1001, "name": "新卡", "cost": 2, "attack": 2, "health": 3},
        ], "patch": "31.0"})
    res = import_local_cards(store, {"cards": [
        {"id": "NEW_ID", "dbfId": 1001, "name": "新卡", "cost": 2, "attack": 2, "health": 3},
    ], "patch": "31.0", "replace": True})
    assert res == {"imported": 1, "patch": "31.0"}
    assert store.get_card_face("OLD_ID") is None
    assert store.get_card_face("NEW_ID")["name"] == "新卡"


def test_match_history_separates_format_and_game_type():
    from app.game.matchup import OpeningMatchup
    from app.match_history import MatchHistory

    conn = sqlite3.connect(":memory:")
    try:
        hist = MatchHistory(conn)
        hist.configure(True)
        hist.configure(True, matchups=True)
        hist.configure(True, times=True)
        hist.record("1" * 64, "win", OpeningMatchup("MAGE", "WARRIOR", True),
                    timing=("2026-12-30", 2), format_type="standard", game_type="ranked")
        hist.record("2" * 64, "loss", OpeningMatchup("MAGE", "HUNTER", False),
                    timing=("2026-12-30", 2), format_type="wild", game_type="ranked")
        hist.record("3" * 64, "win", OpeningMatchup("MAGE", "WARRIOR", True),
                    timing=("2026-12-30", 2), format_type="standard", game_type="casual")

        ranked_std = hist.filtered({"format": "standard", "game_type": "ranked"})
        assert len(ranked_std["recent"]) == 1 and ranked_std["groups"][0]["win"] == 1
        ranked_all = hist.filtered({"game_type": "ranked"})
        assert len(ranked_all["recent"]) == 2
        casual = hist.filtered({"game_type": "casual"})
        assert len(casual["recent"]) == 1 and casual["groups"][0]["opponent"] == "WARRIOR"
        with pytest.raises(ValueError):
            hist.filtered({"format": "invalid"})
        with pytest.raises(ValueError):
            hist.filtered({"game_type": "invalid"})
    finally:
        conn.close()


def test_constructed_card_search_filters_out_battlegrounds_and_tokens(tmp_path):
    store = KnowledgeStore(tmp_path / "search.db")
    store.import_cards([
        {"id": "CS2_029", "name": "火球术", "text": "造成6点伤害", "cardClass": "MAGE", "cost": 4,
         "set": "CORE", "type": "SPELL", "collectible": True},
        {"id": "BG_029", "name": "火球术", "text": "酒馆战棋法术", "cardClass": "MAGE", "cost": 4,
         "set": "BATTLEGROUNDS", "type": "SPELL", "collectible": False},
        {"id": "TOK_029", "name": "火球术", "text": "衍生", "cardClass": "MAGE", "cost": 4,
         "set": "CORE", "type": "SPELL", "collectible": False},
        {"id": "EX1_289", "name": "寒冰护体", "text": "奥秘", "cardClass": "MAGE", "cost": 3,
         "set": "EXPERT1", "type": "SPELL", "collectible": True},
    ])
    all_hits = store.search_cards("火球术", 10)
    assert len(all_hits) == 3
    constructed = store.search_cards("火球术", 10, collectible=True, constructed_only=True, card_class="MAGE", cost=4)
    assert [c["card_id"] for c in constructed] == ["CS2_029"]
    cost3 = store.search_cards("", 10, collectible=True, constructed_only=True, card_type="SPELL", cost=3)
    assert [c["card_id"] for c in cost3] == ["EX1_289"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
async def test_live_logs_consistent_across_delivery_modes_for_new_features(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True
    lines = [
        *opening(),
        record("FormatType=FT_STANDARD", "DebugPrintGame"),
        record("GameType=GT_RANKED", "DebugPrintGame"),
        change(3, "TIMEOUT", 75),
        change(3, "CORPSES", 4),
        *entity(20, "HERO_08", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
        change(2, "HERO_ENTITY", 20),
        *entity(23, "CS2_189", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
        *local_action(),
        change(3, "CURRENT_PLAYER", 1),
        *entity(30, "PRIVATE_SECRET", CONTROLLER=1, ZONE="SECRET", SECRET=1),
        record("BLOCK_START BlockType=ATTACK Entity=23 EffectCardId= EffectIndex=-1 Target=20 SubOption=-1"),
        record("BLOCK_END"),
    ]
    if delivery == "batch":
        chunks = ["".join(lines)]
    elif delivery == "line":
        chunks = lines
    elif delivery == "partial":
        raw = "".join(lines)
        chunks = [raw[:120], raw[120:420], raw[420:]]
    else:
        chunks = lines
    for chunk in chunks:
        with power.open("ab") as handle:
            handle.write(chunk.encode("utf8"))
        await logs.poll()
        if delivery == "repeat":
            assert await logs.poll() == 0
    lt = state_snapshot(logs.adapter, logs.modes)["live_tracker"]
    assert lt["format_type"] == "standard" and lt["game_type"] == "ranked"
    assert lt["turn_timeout"] == 75
    assert lt["mechanic_counters"]["me"]["corpses"] == 4
    assert lt["secret_slots"][0]["probes"] == [
        {"action": "attack_hero_minion", "turn": 3, "opp_board_space": True, "own_has_minion": True, "attacker_is_minion": True}
    ]
    assert "PRIVATE_SECRET" not in json.dumps(lt)


def test_public_class_unknown_perspective_and_post_death_reconnect():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    for line in [
        *opening(),
        *entity(74, "HERO_06ag", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="DRUID", HEALTH=30),
        *entity(76, "HERO_01bn", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="WARRIOR", HEALTH=30),
        change(2, "HERO_ENTITY", 74),
        change(3, "HERO_ENTITY", 76),
    ]:
        adapter.consume_power_line(line)
    # Perspective not yet resolved: must not misassign player 1 as opponent_class.
    before = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert before["own_class"] is None
    assert before["opponent_class"] is None
    # Resolve perspective and then defeat opponent hero (moves to GRAVEYARD).
    for line in [
        *local_action(),
        change(76, "ZONE", "GRAVEYARD"),
        change(3, "PLAYSTATE", "LOST"),
        change(2, "PLAYSTATE", "WON"),
    ]:
        adapter.consume_power_line(line)
    after = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert after["own_class"] == "WARRIOR"
    assert after["opponent_class"] == "DRUID"


def test_third_card_probe_only_fires_on_exact_third_card():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        *opening(),
        *entity(20, "HERO_05", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="HUNTER", HEALTH=30),
        change(2, "HERO_ENTITY", 20),
        *local_action(),
        change(1, "TURN", 5),
        change(3, "CURRENT_PLAYER", 1),
        # Fill opponent board to 7 so 3rd card cannot trigger Rat Trap (space-dependent)
        *[line for eid in range(50, 57) for line in entity(eid, "CS2_182", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=1, HEALTH=1)],
        *entity(30, "PRIVATE_RAT", CONTROLLER=1, ZONE="SECRET", SECRET=1),
        *entity(40, "CS2_029", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
        *entity(41, "CS2_029", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
    )
    # 3rd card played while opponent board is full (opp_board_space=False)
    feed(
        adapter,
        record("BLOCK_START BlockType=PLAY Entity=40 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(3, "NUM_CARDS_PLAYED_THIS_TURN", 3),
        change(40, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
    )
    # Free one board slot on opponent's board, then play 4th card -> must NOT emit third_card!
    feed(
        adapter,
        change(50, "ZONE", "GRAVEYARD"),
        record("BLOCK_START BlockType=PLAY Entity=41 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(3, "NUM_CARDS_PLAYED_THIS_TURN", 4),
        change(41, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
    )
    probes = state_snapshot(adapter, LogModeAdapter())["live_tracker"]["secret_slots"][0]["probes"]
    third_probes = [p for p in probes if p["action"] == "third_card"]
    assert len(third_probes) == 1
    assert third_probes[0]["opp_board_space"] is False


def test_midgame_reconnect_generated_deck_card_not_locked_as_original_deck():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    # Reconnect at TURN=10 before first local option (_zone_snapshot_ready is False).
    feed(
        adapter,
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=10"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        *entity(6, "OWN", ZONE="HAND", CARDTYPE="MINION", CONTROLLER=2, COST=0, ATK=0, HEALTH=4),
        *entity(60, "", CONTROLLER=2, ZONE="DECK"),
        *local_action(),
        record("SHOW_ENTITY - Updating Entity=60 CardID=TTN_450t"),
        record("    tag=ZONE value=HAND"),
        record("    tag=CONTROLLER value=2"),
        record("    tag=CREATOR value=99"),
    )
    assert adapter.instances.cards[60].origin == "generated"
    assert 60 not in adapter._opening_deck_entities


def test_public_creator_frozen_on_bounce_and_never_retroactively_leaks_hidden_zone():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        *opening(),
        *local_action(),
        # Hanar in PLAY creates secret 80, then Hanar bounces to HAND and gets polymorphed.
        *entity(70, "BT_188", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=1, HEALTH=4),
        *entity(80, "PRIVATE_SEC", CONTROLLER=1, ZONE="SECRET", SECRET=1, CREATOR=70),
        record("HIDE_ENTITY - Entity=70 tag=ZONE value=HAND"),
        record("CHANGE_ENTITY - Updating Entity=70 CardID=CS2_tk1"),
        # Hidden opponent card 71 in HAND creates hidden card 81 in HAND, then 71 later enters PLAY.
        *entity(71, "", CONTROLLER=1, ZONE="HAND"),
        *entity(81, "", CONTROLLER=1, ZONE="HAND", CREATOR=71),
        record("SHOW_ENTITY - Updating Entity=71 CardID=CS2_182"),
        record("    tag=ZONE value=PLAY"),
        record("    tag=CONTROLLER value=1"),
        record("    tag=CARDTYPE value=MINION"),
    )
    assert adapter.public_creator(80) == ("BT_188", None)
    assert adapter.public_creator(81) == (None, None)


def test_hide_entity_keeps_slot_anonymous_while_revealed_hand_clears_on_change():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        *opening(),
        *local_action(),
        *entity(75, "FP1_030", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=5, HEALTH=5),
        record("HIDE_ENTITY - Entity=75 tag=ZONE value=HAND"),
    )
    lt = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    # HIDE_ENTITY records public name in return_history while keeping the concealed hand slot anonymous.
    assert any(r["card_id"] == "FP1_030" and r["destination"] == "HAND" for r in lt["return_history"])
    assert all("known_card_id" not in slot for slot in lt["held_cards"])
    # Explicitly revealed hand card sets known_card_id, and CHANGE_ENTITY clears it immediately.
    feed(
        adapter,
        record("SHOW_ENTITY - Updating Entity=75 CardID=FP1_030"),
        record("    tag=ZONE value=HAND"),
        record("    tag=CONTROLLER value=1"),
        record("    tag=REVEALED value=1"),
    )
    lt_rev = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert any(slot.get("known_card_id") == "FP1_030" for slot in lt_rev["held_cards"])
    feed(adapter, record("CHANGE_ENTITY - Updating Entity=75 CardID="))
    lt_after = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert all("known_card_id" not in slot for slot in lt_after["held_cards"])


def test_api_state_secret_format_falls_back_to_decks_log_and_propagates_format_type(tmp_path, monkeypatch):
    store = make_catalog_db(tmp_path)
    # Add a Wild-only mage secret (EX1_294 Mirror Entity in EXPERT1, not in STANDARD_SETS)
    store.import_cards([
        {"id": "EX1_294", "name": "镜像实体", "text": "奥秘：在你的对手使用一张随从牌后，召唤一个该随从的复制。",
         "cardClass": "MAGE", "cost": 3, "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
    ])
    deck = deckstrings.Deck()
    deck.format = FormatType.FT_STANDARD
    deck.heroes = [637]
    deck.cards = [(315, 30)]
    code = deck.as_deckstring
    with TestClient(main.app) as client:
        monkeypatch.setattr(main, "_require_store", lambda: store)
        main.adapter.reset("fallback-fmt")
        main.adapter.tracker_only = True
        main.mode_adapter.reset()
        main.mode_adapter.apply("Decks.log", "D 12:00:00.0000000 Finding Game With Deck:")
        main.mode_adapter.apply("Decks.log", "D 12:00:00.0000001 ### Standard Deck")
        main.mode_adapter.apply("Decks.log", "D 12:00:00.0000002 # Deck ID: 42")
        main.mode_adapter.apply("Decks.log", f"D 12:00:00.0000003 {code}")
        feed(
            main.adapter,
            *opening(),
            *entity(20, "HERO_08", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
            change(2, "HERO_ENTITY", 20),
            *local_action(),
            *entity(30, "PRIVATE_SEC", CONTROLLER=1, ZONE="SECRET", SECRET=1),
        )
        assert main.adapter.format_type == "unknown"
        data = client.get("/api/state").json()
    lt = data["live_tracker"]
    assert lt["format_type"] == "standard"
    slot = lt["secret_slots"][0]
    assert slot["pool_scope"] == "class_format"
    ids = {c["card_id"] for c in slot["named_candidates"]}
    assert "CORE_EX1_287" in ids
    assert "EX1_294" not in ids


def test_decks_log_rejects_oversized_sideboard_counts(monkeypatch):
    from app.logs import parsers as parsers_mod

    monkeypatch.setattr(
        parsers_mod,
        "parse_deckstring",
        lambda _body: ([(315, 30)], [637], 2, [(1001, 2**20, 90001)]),
    )
    modes = LogModeAdapter()
    modes.apply("Decks.log", "D 12:00:00.0000000 Finding Game With Deck:")
    modes.apply("Decks.log", "D 12:00:00.0000001 ### Evil Deck")
    modes.apply("Decks.log", "D 12:00:00.0000002 # Deck ID: 99")
    modes.apply("Decks.log", "D 12:00:00.0000003 AAECAQcAAAA=")
    assert modes.state.decks.sideboard_dbfs == []


def test_inspect_log_config_handles_duplicates_and_percent_signs(tmp_path, monkeypatch):
    from app.logs.watcher import inspect_log_config

    monkeypatch.delenv("HS_LOGS_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cfg = tmp_path / "Blizzard" / "Hearthstone" / "log.config"
    cfg.parent.mkdir(parents=True)
    # Duplicate [Power] sections and stray '%' must never crash with InterpolationSyntaxError
    cfg.write_text(
        "[Power]\nFilePrinting=True\n[Power]\nVerbose=True\nNote=100%safe\n[Decks]\nFilePrinting=True\n",
        encoding="utf-8",
    )
    assert inspect_log_config() == {"status": "ok", "missing": []}


def test_secret_dormant_pressure_plate_misdirection_empty_board_and_summon_space(tmp_path):
    store = KnowledgeStore(tmp_path / "sec_edge.db")
    store.import_cards([
        {"id": "CORE_ULD_152", "name": "压感陷阱", "text": "奥秘", "cardClass": "HUNTER", "cost": 2,
         "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "EX1_533", "name": "误导", "text": "奥秘", "cardClass": "HUNTER", "cost": 2,
         "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "REV_516", "name": "复仇之像", "text": "奥秘", "cardClass": "MAGE", "cost": 3,
         "set": "REVENDRETH", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "EX1_609", "name": "狙击", "text": "奥秘", "cardClass": "HUNTER", "cost": 2,
         "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
        {"id": "WON_018", "name": "狙击", "text": "奥秘", "cardClass": "HUNTER", "cost": 2,
         "set": "WONDERS", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
    ])
    cat = load_secret_catalog(store)
    # 1. Dormant minion on board -> own_has_minion is False -> Pressure Plate preserved!
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        *opening(),
        *entity(20, "HERO_05", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="HUNTER", HEALTH=30),
        change(2, "HERO_ENTITY", 20),
        *entity(21, "HERO_08", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
        change(3, "HERO_ENTITY", 21),
        *entity(25, "DORMANT_M", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=4, HEALTH=4, DORMANT=1),
        *local_action(),
        change(1, "TURN", 4),
        change(3, "CURRENT_PLAYER", 1),
        *entity(30, "PRIVATE_H", CONTROLLER=1, ZONE="SECRET", SECRET=1),
        *entity(40, "CS2_029", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
        record("BLOCK_START BlockType=PLAY Entity=40 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        change(40, "ZONE", "GRAVEYARD"),
        record("BLOCK_END"),
        # Hero attacks opponent hero on empty active board (only Dormant minion) -> Misdirection preserved!
        record("BLOCK_START BlockType=ATTACK Entity=21 EffectCardId= EffectIndex=-1 Target=20 SubOption=-1"),
        record("BLOCK_END"),
    )
    probes = state_snapshot(adapter, LogModeAdapter())["live_tracker"]["secret_slots"][0]["probes"]
    res = resolve_secret_slot(cat, opponent_class="HUNTER", format_type="wild", probes=probes)
    cand_ids = [c["card_id"] for c in res["named_candidates"]]
    assert "CORE_ULD_152" in cand_ids
    assert "EX1_533" in cand_ids
    # Snipe deduplicated: EX1_609 kept, WON_018 collapsed.
    assert "EX1_609" in cand_ids and "WON_018" not in cand_ids
    # 2. Vengeful Visage (REV_516) preserved when opponent board is full (opp_board_space=False)
    res_mage = resolve_secret_slot(
        cat, opponent_class="MAGE", format_type="wild",
        probes=[{"action": "attack_hero_minion", "turn": 5, "opp_board_space": False}],
    )
    assert [c["card_id"] for c in res_mage["named_candidates"]] == ["REV_516"]


def test_same_count_replace_import_invalidates_secret_catalog_cache(tmp_path):
    from app.knowledge.import_cards import import_local_cards

    store = KnowledgeStore(tmp_path / "cache.db")
    import_local_cards(store, {
        "cards": [{"id": "CORE_EX1_287", "dbfId": 69607, "name": "Counterspell", "cardClass": "MAGE", "cost": 3,
                   "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]}],
    })
    first = main._cached_secret_catalog(store)
    assert [c.name for c in first] == ["Counterspell"]
    # Replace with same row count (1 -> 1) in Chinese
    import_local_cards(store, {
        "replace": True,
        "cards": [{"id": "CORE_EX1_287", "dbfId": 69607, "name": "法术反制", "cardClass": "MAGE", "cost": 3,
                   "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]}],
    })
    second = main._cached_secret_catalog(store)
    assert [c.name for c in second] == ["法术反制"]


def test_opponent_coin_after_send_choices_event_skin_and_en_you_reconnect():
    from app.game.engine import is_coin_card_id

    assert is_coin_card_id("TIME_EVENT_COIN")
    assert is_coin_card_id("JAIL_EVENT_COIN")
    assert is_coin_card_id("DFT_ALEX_COIN1")
    # English "You" placeholder on reconnect must not poison BattleTag resolution
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=15"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        record("PlayerID=1, PlayerName=You", "DebugPrintGame"),
        record("PlayerID=2, PlayerName=Rival#9999", "DebugPrintGame"),
        *entity(10, "CS2_029", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL"),
        record("BLOCK_START BlockType=PLAY Entity=10 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        record("TAG_CHANGE Entity=Alice#1234 tag=NUM_CARDS_PLAYED_THIS_TURN value=1"),
        record("BLOCK_END"),
        record("TAG_CHANGE Entity=Alice#1234 tag=PLAYSTATE value=WON"),
        record("TAG_CHANGE Entity=Rival#9999 tag=PLAYSTATE value=LOST"),
    )
    assert adapter._players.resolve("Alice#1234") == 2
    # Opponent Coin created AFTER local SendChoices mulligan (turn 1) still detected as 'coin'
    from test_mulligan_tracking import offer, send

    adapter2 = StreamingStateAdapter()
    adapter2.tracker_only = True
    feed(
        adapter2,
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("    tag=FIRST_PLAYER value=1"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        *[line for eid in range(4, 34) for line in entity(eid, "", CONTROLLER=1, ZONE="DECK")],
        *[line for eid in range(34, 64) for line in entity(eid, "", CONTROLLER=2, ZONE="DECK")],
        # Local player (player 1) goes first and receives 3 cards, then submits SendChoices
        *[change(eid, "ZONE", "HAND") for eid in (4, 5, 6)],
        *offer(1, 2, (4, 5, 6), 3),
        send(1),
        # Opponent draws 4 + gets Coin created directly in HAND AFTER SendChoices
        *[change(eid, "ZONE", "HAND") for eid in (34, 35, 36, 37)],
        *entity(68, "", CONTROLLER=2, ZONE="HAND"),
    )
    lt = state_snapshot(adapter2, LogModeAdapter())["live_tracker"]
    assert any(slot["source"] == "coin" for slot in lt["held_cards"])


def test_weapon_health_fallback_mega_windfury_3_and_timeout_reset_to_zero():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    feed(
        adapter,
        *opening(),
        *local_action(),
        change(3, "CURRENT_PLAYER", 1),
        change(3, "TIMEOUT", 15),
        # Weapon with DURABILITY=0 and HEALTH=3 (modern Hearthstone tag layout)
        *entity(80, "WPN_MOD", CONTROLLER=2, ZONE="PLAY", CARDTYPE="WEAPON", ATK=4, DURABILITY=0, HEALTH=3, DAMAGE=1),
        # Minion with WINDFURY=3 (Mega-Windfury representation)
        *entity(81, "GVG_111t", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=4, HEALTH=8, WINDFURY=3, EXHAUSTED=0),
    )
    lt1 = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert lt1["weapons"][0] == {"card_id": "WPN_MOD", "attack": 4, "durability": 2}
    assert lt1["effective_attack"][0] == 16  # 4 * 4 attacks
    assert lt1["turn_timeout"] == 15
    # TIMEOUT resets to 0 -> must clear stale 15s timeout
    feed(adapter, change(3, "TIMEOUT", 0))
    lt2 = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert lt2["turn_timeout"] is None

