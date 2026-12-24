"""Synthetic Power.log lines, the installed hslog parser and real engine transitions."""
import json

import pytest
from hearthstone.enums import GameTag as T
from hslog.export import EntityTreeExporter

from app.game.replay_diff import ShadowExporter, parse_powerlog, verify_powerlog, verify_replay
from scripts import diagnose_replay_coverage as coverage
from scripts import verify_powerlog_diff as cli


def record(body, method="DebugPrintPower", stream="GameState"):
    return f"D 01:02:03.0000000 {stream}.{method}() - {body}\n"


def tags(**values):
    return [record(f"    tag={key} value={value}") for key, value in values.items()]


def entity(eid, cid, owner=1, kind="MINION", zone="PLAY", **values):
    return [record(f"FULL_ENTITY - Creating ID={eid} CardID={cid}"),
            *tags(CONTROLLER=owner, CARDTYPE=kind, ZONE=zone, **values)]


def change(eid, tag, value):
    return record(f"TAG_CHANGE Entity={eid} tag={tag} value={value}")


def block(kind, source, target, *children):
    return [record(f"BLOCK_START BlockType={kind} Entity={source} EffectCardId= EffectIndex=-1 Target={target} SubOption=-1"),
            *children, record("BLOCK_END")]


def opening():
    return [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), *tags(TURN=3),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=11 lo=111]"),
        *tags(HERO_ENTITY=4, RESOURCES=6, RESOURCES_USED=1, CURRENT_PLAYER=1),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=22 lo=222]"),
        *tags(HERO_ENTITY=5, RESOURCES=4),
        *entity(4, "HERO_08", 1, "HERO", HEALTH=30, DAMAGE=2),
        *entity(5, "HERO_01", 2, "HERO", HEALTH=30, DAMAGE=1),
    ]


def strike(damage=4):
    return [*entity(6, "SOLDIER", ATK=3, HEALTH=5, DAMAGE=1, ZONE_POSITION=1),
            *block("ATTACK", 6, 5, change(5, "DAMAGE", damage))]


def result(lines):
    report = verify_replay(parse_powerlog(lines))
    assert report["errors"] == []
    assert report["total_checkpoints"] == report["in_scope"] + sum(report["skipped_out_of_scope"].values())
    assert report["in_scope"] == sum(report["in_scope_by_kind"].values())
    assert report["total_checkpoints"] == report["skipped_count"] + report["in_scope"]
    return report


def test_strict_stream_filter_and_immutable_normalized_pre_state():
    assert issubclass(ShadowExporter, EntityTreeExporter)
    fake = [line.replace("GameState.", "PowerTaskList.") for line in strike(22)]
    lines = opening() + fake + strike() + [change(5, "DAMAGE", 18), record("CREATE_GAME", stream="NotGameState")]
    replay = parse_powerlog(lines)
    assert replay.ignored_power_task_list == len(fake)
    cp, = replay.checkpoints
    assert cp.pre.hero(1).hp == 28 and cp.pre.hero(2).hp == 29 and cp.post.hero(2).hp == 26
    assert cp.pre.player(1).mana == 5
    soldier, = cp.pre.board(1)
    assert soldier.position == 0 and soldier.hp == 4 and not soldier.keywords
    with pytest.raises(TypeError):
        soldier.tags[1] = 0
    report = result(lines)
    assert report["matched"] == report["consistency_rate"] == 1


def test_one_hp_divergence_is_not_masked_or_carried_forward():
    lines = opening() + strike(5) + entity(7, "OTHER", ATK=1, HEALTH=2, ZONE_POSITION=2)
    lines += block("ATTACK", 7, 5, change(5, "DAMAGE", 6))
    report = result(lines)
    assert report["consistency_rate"] == 0.5 and report["divergence_count"] == 1
    assert report["divergences"][0]["fields"] == {"opponent.hp": {"predicted": 26, "actual": 25}}
    assert report["checkpoints"][1]["status"] == "MATCH"


def opposing_hoarder(*, spell=False, extra=(), draw=None, attack=2, flags=None, source=7):
    lines = opening() + entity(7, "CORE_EX1_096", 2, ATK=2, HEALTH=1, DEATHRATTLE=1, **(flags or {}))
    lines += entity(9, "PRIVATE_ID", 2, zone="DECK")
    if spell:
        lines += entity(6, "CORE_CS1_130", kind="SPELL", zone="HAND", COST=1)
        hit = [change(6, "ZONE", "GRAVEYARD"), change(2, "RESOURCES_USED", 2),
               *block("POWER", 6, 7, change(7, "DAMAGE", 3))]
    else:
        lines += entity(6, "SOLDIER", ATK=attack, HEALTH=4)
        hit = [change(7, "DAMAGE", attack), change(6, "DAMAGE", 2)]
    trigger = block("TRIGGER", source, 0, *(draw if draw is not None else [change(9, "ZONE", "HAND")]))
    return lines + block("PLAY" if spell else "ATTACK", 6, 7, *hit,
                         *block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD"), *trigger, *extra))


@pytest.mark.parametrize("spell", [True, False])
def test_opposing_hoarder_draw_counts_only(spell):
    lines = opposing_hoarder(spell=spell)
    report = result(lines)
    assert report["matched"] == 1
    assert "PRIVATE_ID" not in json.dumps(report)
    assert result([line.replace("PRIVATE_ID", "") for line in lines]) == report
    assert result(lines[:-1] + [change(5, "DAMAGE", 2), lines[-1]])["divergence_count"] == 1


@pytest.mark.parametrize("args", [
    {"draw": []}, {"draw": [change(9, "ZONE", "GRAVEYARD")]}, {"source": 6},
    {"extra": block("TRIGGER", 7, 0)}, {"flags": {"SILENCED": 1}},
    {"extra": [change(7, "CONTROLLER", 1), change(7, "CONTROLLER", 2)]},
    {"extra": [change(9, "ZONE", "DECK"), change(9, "ZONE", "HAND")]},
])
def test_unknown_or_repeated_hoarder_resolution_is_excluded(args):
    assert result(opposing_hoarder(**args))["in_scope"] == 0


@pytest.mark.parametrize("restriction", [
    "CANT_BE_TARGETED_BY_OPPONENTS", "CANT_BE_TARGETED_BY_ABILITIES", "UNTOUCHABLE",
    "ELUSIVE", "CANT_BE_TARGETED_BY_SPELLS", "CANT_BE_TARGETED",
])
def test_smite_cannot_target_restricted_hoarder(restriction):
    assert result(opposing_hoarder(spell=True, flags={restriction: 1}))["skipped_count"] == 1


def test_hoarder_without_keyword_cannot_bypass_draw_evidence():
    lines = opening() + entity(6, "SOLDIER", ATK=2, HEALTH=4)
    lines += entity(7, "CORE_EX1_096", 2, ATK=2, HEALTH=1)
    lines += block("ATTACK", 6, 7, change(6, "DAMAGE", 2), change(7, "ZONE", "GRAVEYARD"))
    assert result(lines)["skipped_count"] == 1


def test_core_smite_requires_legal_target_and_graveyard():
    lines = opening() + entity(6, "CORE_CS1_130", kind="SPELL", zone="HAND", COST=1)
    lines += entity(7, "ELUSIVE", 2, ATK=2, HEALTH=4, ELUSIVE=1)
    lines += block("PLAY", 6, 7, change(2, "RESOURCES_USED", 2), change(6, "ZONE", "GRAVEYARD"),
                   change(7, "DAMAGE", 3))
    assert result(lines)["skipped_count"] == 1
    lines = opposing_hoarder(spell=True)
    lines[lines.index(change(6, "ZONE", "GRAVEYARD"))] = change(6, "ZONE", "PLAY")
    assert result(lines)["skipped_count"] == 1


def test_deaths_and_chained_trigger_resolve_only_once_after_outer_end():
    lines = opening() + entity(6, "EX1_029", ATK=2, HEALTH=1, DEATHRATTLE=1)
    lines += entity(7, "WALL", 2, ATK=1, HEALTH=2, TAUNT=1)
    lines += block("ATTACK", 6, 7, change(7, "DAMAGE", 2), change(6, "DAMAGE", 1),
                   *block("DEATHS", 1, 0, change(6, "ZONE", "GRAVEYARD"), change(7, "ZONE", "GRAVEYARD"),
                          *block("TRIGGER", 6, 5, change(5, "DAMAGE", 3))))
    assert result(lines)["matched"] == 1
    lines[lines.index(change(7, "ZONE", "GRAVEYARD"))] = change(7, "ZONE", "SETASIDE")
    delta = result(lines)["divergences"][0]["fields"]
    assert delta == {"deaths": {"predicted": [6, 7], "actual": [6]}}


def test_play_requires_observed_actor_and_valid_pre_state_target():
    spell = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    spell += block("PLAY", 8, 0, change(8, "ZONE", "GRAVEYARD"), change(2, "RESOURCES_USED", 5))
    report = result(spell)
    assert report["skipped_out_of_scope"] == {"unsupported_target": 1}

    unknown_target = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    unknown_target += block("PLAY", 8, 999, change(8, "ZONE", "GRAVEYARD"), change(2, "RESOURCES_USED", 5))
    assert result(unknown_target)["skipped_out_of_scope"] == {"unsupported_target": 1}


def test_play_requires_card_to_leave_hand_and_minion_to_enter_play():
    spell = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    spell += block("PLAY", 8, 5, change(2, "RESOURCES_USED", 5))
    assert result(spell)["skipped_out_of_scope"] == {"incomplete_state": 1}

    minion = opening() + entity(8, "MINION", zone="HAND", ATK=2, HEALTH=2, COST=2)
    minion += block("PLAY", 8, 0, change(8, "ZONE", "GRAVEYARD"), change(2, "RESOURCES_USED", 2))
    assert result(minion)["skipped_out_of_scope"] == {"incomplete_state": 1}


def test_opponent_play_lookahead_only_recovers_block_local_card():
    lines = opening() + entity(8, "", 2, "SPELL", "HAND", COST=4)
    lines += block("PLAY", 8, 4, record("SHOW_ENTITY - Updating Entity=8 CardID=CS2_029"),
                   *tags(ZONE="PLAY", CARDTYPE="SPELL", CONTROLLER=2),
                   change(3, "RESOURCES_USED", 4), change(4, "DAMAGE", 8), change(8, "ZONE", "GRAVEYARD"))
    cp, = parse_powerlog(lines).checkpoints
    assert cp.pre.entities[8].card_id == "CS2_029" and cp.pre.entities[8].zone.name == "HAND"
    assert not cp.tape.draws and result(lines)["matched"] == 1
    hidden = opening() + entity(8, "", 2, "SPELL", "HAND")
    hidden += block("PLAY", 8, 4) + [record("SHOW_ENTITY - Updating Entity=8 CardID=CS2_029")]
    assert result(hidden)["skipped_out_of_scope"] == {"unrevealed_card": 1}


def test_combo_minion_play_is_out_of_scope():
    minion = opening() + entity(8, "", zone="HAND", ATK=2, HEALTH=2, COST=2)
    minion += [record("selectedOption=1 selectedSubOption=-1 selectedTarget=0 selectedPosition=1", "SendOption")]
    minion += block("PLAY", 8, 0,
                    record("SHOW_ENTITY - Updating Entity=8 CardID=COMBO_MINION"),
                    *tags(CARDTYPE="MINION", ATK=2, HEALTH=2, COST=2, CONTROLLER=1, COMBO=1),
                    change(8, "ZONE", "PLAY"), change(8, "ZONE_POSITION", 1),
                    change(2, "RESOURCES_USED", 3))
    cp, = parse_powerlog(minion).checkpoints
    assert cp.pre.entities[8].tag(T.COMBO) == 1
    assert result(minion)["skipped_out_of_scope"] == {"unsupported_trigger": 1}


def test_outcome_tape_draw_from_nested_battlecry_and_missing_reveal():
    lines = opening() + entity(8, "CS2_147", zone="HAND", ATK=2, HEALTH=4, COST=4, BATTLECRY=1)
    lines += entity(9, "", zone="DECK") + entity(10, "", zone="DECK")
    show = record("SHOW_ENTITY - Updating Entity=9 CardID=CS2_029")
    lines += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 5), change(8, "ZONE", "PLAY"),
                   *block("POWER", 8, 0, show, change(9, "ZONE", "HAND")))
    cp, = parse_powerlog(lines).checkpoints
    assert cp.tape.draws == ((9, "CS2_029"),)
    assert result(lines)["matched"] == 1
    lines.remove(show)
    assert result(lines)["skipped_out_of_scope"] == {"unobserved_draw": 1}


def test_same_card_copies_have_distinct_targets_and_order():
    lines = opening() + entity(6, "SAME", HEALTH=4, ATK=1, ZONE_POSITION=2)
    lines += entity(7, "SAME", HEALTH=2, ATK=2, ZONE_POSITION=1)
    lines += entity(8, "ENEMY", 2, ATK=1, HEALTH=3, DIVINE_SHIELD=1)
    lines += block("ATTACK", 7, 8, change(8, "DIVINE_SHIELD", 0), change(7, "DAMAGE", 1))
    cp, = parse_powerlog(lines).checkpoints
    assert [e.eid for e in cp.pre.board(1)] == [7, 6]
    assert result(lines)["matched"] == 1
    lines[-1:-1] = [change(6, "ZONE_POSITION", 1), change(7, "ZONE_POSITION", 2), change(8, "TAUNT", 1),
                    change(2, "RESOURCES_USED", 2)]
    assert set(result(lines)["divergences"][0]["fields"]) == {"actor.board", "opponent.board", "actor.mana"}


def test_play_ignores_static_enchantment_on_unrelated_minion():
    minion = opening() + entity(6, "BOARD", ATK=1, HEALTH=3, ZONE_POSITION=1)
    minion += entity(7, "BUFF", kind="ENCHANTMENT", ATTACHED=6)
    minion += entity(8, "MINION", zone="HAND", ATK=2, HEALTH=2, COST=2)
    minion += [record("selectedOption=1 selectedSubOption=-1 selectedTarget=0 selectedPosition=1", "SendOption")]
    minion += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 3),
                    change(8, "ZONE", "PLAY"), change(8, "ZONE_POSITION", 1),
                    change(6, "ZONE_POSITION", 2))
    assert result(minion)["matched"] == 1

    spell = opening() + entity(6, "BOARD", ATK=1, HEALTH=3, ZONE_POSITION=1)
    spell += entity(7, "BUFF", kind="ENCHANTMENT", ATTACHED=6)
    spell += entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    spell += entity(9, "ENEMY", 2, ATK=1, HEALTH=3, ZONE_POSITION=1)
    spell += block("PLAY", 8, 9, change(2, "RESOURCES_USED", 5),
                   change(9, "DAMAGE", 6), change(9, "ZONE", "GRAVEYARD"),
                   change(8, "ZONE", "GRAVEYARD"))
    assert result(spell)["matched"] == 1


@pytest.mark.parametrize("attached", [8, 9, 0])
def test_play_fails_closed_for_enchantment_attached_to_participants(attached):
    lines = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    lines += entity(9, "ENEMY", 2, ATK=1, HEALTH=3, ZONE_POSITION=1)
    lines += entity(10, "BUFF", kind="ENCHANTMENT", ATTACHED=attached)
    lines += block("PLAY", 8, 9, change(2, "RESOURCES_USED", 4),
                   change(9, "DAMAGE", 6), change(8, "ZONE", "GRAVEYARD"))
    assert result(lines)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}


def test_play_fails_closed_for_aura_and_aoe_hit_enchantment():
    aura = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    aura += entity(9, "ENEMY", 2, ATK=1, HEALTH=3, ZONE_POSITION=1)
    aura += entity(10, "AURA", kind="ENCHANTMENT", ATTACHED=7, AURA=1)
    aura += block("PLAY", 8, 9, change(2, "RESOURCES_USED", 4),
                  change(9, "DAMAGE", 6), change(8, "ZONE", "GRAVEYARD"))
    assert result(aura)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}

    aoe = opening() + entity(8, "CS2_093", kind="SPELL", zone="HAND", COST=3)
    aoe += entity(9, "ENEMY", 2, ATK=1, HEALTH=3, ZONE_POSITION=1)
    aoe += entity(10, "BUFF", kind="ENCHANTMENT", ATTACHED=9)
    aoe += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 3),
                 change(9, "DAMAGE", 2), change(8, "ZONE", "GRAVEYARD"))
    assert result(aoe)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}


@pytest.mark.parametrize(("kind", "values", "reason"), [
    ("SPELL", {"SECRET": 1}, "secret"), ("WEAPON", {}, "weapon"), ("LOCATION", {}, "location"),
    ("MINION", {"TITAN": 1}, "titan"), ("MINION", {"STARSHIP": 1}, "starship"),
    ("MINION", {"AURA": 1}, "aura_or_enchantment"), ("SPELL", {}, "unsupported_card"),
])
def test_scope_gate_resynchronizes_to_real_post_state(kind, values, reason):
    lines = opening() + entity(8, "UNSUPPORTED", kind=kind, zone="HAND", **values)
    lines += block("PLAY", 8, 0, change(5, "DAMAGE", 10), change(8, "ZONE", "GRAVEYARD"))
    lines += strike(13)
    report = result(lines)
    assert report["skipped_out_of_scope"] == {reason: 1}
    assert [r["status"] for r in report["checkpoints"]] == ["SKIPPED_OUT_OF_SCOPE", "MATCH"]
    assert report["consistency_rate"] == 1 and report["in_scope"] == 1
    assert report["coverage_rate"] == 0.5


def test_generated_entity_skipped_and_zero_coverage_is_not_a_pass():
    lines = opening() + entity(8, "RANDOM", kind="SPELL", zone="HAND")
    lines += block("PLAY", 8, 0, *entity(9, "TOKEN", ATK=3, HEALTH=3))
    report = result(lines)
    assert report["skipped_out_of_scope"] == {"generated_or_transformed": 1}
    assert report["consistency_rate"] is None and report["matched"] == 0


def test_turn_tags_options_and_fatigue_have_separate_boundaries():
    lines = opening() + [change(1, "TURN", 4), change(2, "CURRENT_PLAYER", 0),
                         change(3, "CURRENT_PLAYER", 1), change(3, "TURN", 2), change(3, "RESOURCES", 5),
                         record("id=1", "DebugPrintOptions")]
    lines += block("FATIGUE", 3, 5, change(3, "FATIGUE", 1), change(5, "DAMAGE", 2))
    lines += block("FATIGUE", 3, 5, change(3, "FATIGUE", 2), change(5, "DAMAGE", 4))
    report = result(lines)
    assert report["by_kind"] == {"TURN": 1, "FATIGUE": 2}
    assert report["skipped_out_of_scope"] == {"turn_transition": 1} and report["matched"] == 2


def test_fatigue_lethal_overkill_matches_clamped_prediction():
    lines = opening() + [change(5, "DAMAGE", 30)]
    lines += block("FATIGUE", 3, 5, change(3, "FATIGUE", 1), change(5, "DAMAGE", 31))
    report = result(lines)
    assert report["matched"] == 1 and report["divergence_count"] == 0


@pytest.mark.parametrize(("pre_damage", "post_damage", "predicted", "actual"), [
    (24, 26, 5, 4), (29, 29, 0, 1),
])
def test_fatigue_nonlethal_hp_differences_still_diverge(pre_damage, post_damage, predicted, actual):
    lines = opening() + [change(5, "DAMAGE", pre_damage)]
    lines += block("FATIGUE", 3, 5, change(3, "FATIGUE", 1), change(5, "DAMAGE", post_damage))
    report = result(lines)
    assert report["divergence_count"] == 1
    assert report["divergences"][0]["fields"]["actor.hp"] == {"predicted": predicted, "actual": actual}


def test_truncated_block_does_not_count_and_next_game_is_independent():
    report = result(opening() + strike()[:-1] + opening() + strike())
    assert report["games"] == 2 and report["skipped_out_of_scope"] == {"incomplete_block": 1}
    assert report["matched"] == 1


def test_cli_report_is_private_and_exclusive(tmp_path, capsys):
    source = tmp_path / "Power.log"
    out = tmp_path / "nested" / "report.json"
    source.write_text("".join(opening() + strike(5)), encoding="utf-8")
    args = ["--input", str(source), "--output", str(out)]
    assert cli.main(args) == 1
    body = out.read_text(encoding="utf-8")
    assert json.loads(body) == verify_powerlog(source)
    stdout = capsys.readouterr().out
    assert "DIVERGENCE" in stdout and "opponent.hp" in stdout
    assert "GameAccountId" not in body + stdout
    with pytest.raises(SystemExit):
        cli.main(args)
    assert out.read_text(encoding="utf-8") == body


def test_parse_error_is_explicit_and_private():
    report = verify_replay(parse_powerlog(opening() + [record("not-a-packet PRIVATE")] + opening() + strike()))
    assert report["errors"][0]["stage"] == "parse" and "PRIVATE" not in json.dumps(report)
    assert report["matched"] == 1 and report["games"] == 2


def test_sibling_deaths_and_trigger_are_part_of_attack_until_next_options():
    lines = opening() + entity(6, "EX1_029", ATK=2, HEALTH=1, DEATHRATTLE=1)
    lines += entity(7, "WALL", 2, ATK=1, HEALTH=3)
    lines += block("ATTACK", 6, 7, change(7, "DAMAGE", 2), change(6, "DAMAGE", 1))
    lines += [change(1, 4984, 0)] + block("DEATHS", 1, 0, change(6, "ZONE", "GRAVEYARD"))
    lines += block("TRIGGER", 6, 5, change(5, "DAMAGE", 3))
    lines += [record("id=1", "DebugPrintOptions")] + block("TRIGGER", 7, 5, change(5, "DAMAGE", 9))
    cp, = parse_powerlog(lines).checkpoints
    assert cp.post.hero(2).hp == 27 and cp.post.graveyard() == {6}
    assert result(lines)["matched"] == 1


def test_unbound_statistics_are_counted_but_unbound_mana_aborts_game():
    lines = opening() + [change("UNKNOWN HUMAN PLAYER", "CORPSES", 1)] + strike()
    report = result(lines)
    assert report["ignored_anonymous_tags"] == {"CORPSES": 1} and report["matched"] == 1
    lines = opening() + [change("UNKNOWN HUMAN PLAYER", "RESOURCES", 3)] + strike()
    report = verify_replay(parse_powerlog(lines + opening() + strike()))
    assert report["errors"] == [{"game": 1, "stage": "export", "error": "MissingPlayerData"}]
    assert report["matched"] == 1 and report["checkpoints"][0]["game"] == 2


def test_passive_equipment_vs_active_equipment_and_armor():
    lines = opening() + [change(4, "ARMOR", 3)] + entity(8, "BLADE", kind="WEAPON", ATK=2)
    assert result(lines + strike())["matched"] == 1
    active = lines + strike()
    active.insert(-1, change(8, "DURABILITY", 1))
    assert result(active)["skipped_out_of_scope"] == {"weapon": 1}
    armored = opening() + [change(5, "ARMOR", 3)] + strike()
    assert set(result(armored)["divergences"][0]["fields"]) == {"opponent.hp", "opponent.armor"}
    armored[-2] = change(5, "ARMOR", 0)
    assert result(armored)["matched"] == 1


def test_send_option_determines_placement_independently_of_post_state():
    lines = opening() + entity(6, "A", ATK=2, HEALTH=2, ZONE_POSITION=1)
    lines += entity(7, "B", zone="HAND", ATK=1, HEALTH=1, COST=1)
    option = record("selectedOption=1 selectedSubOption=-1 selectedTarget=0 selectedPosition=1", "SendOption")
    lines += [option] + block("PLAY", 7, 0, change(7, "ZONE", "PLAY"), change(7, "ZONE_POSITION", 1),
                              change(6, "ZONE_POSITION", 2), change(2, "RESOURCES_USED", 2))
    assert result(lines)["matched"] == 1
    assert result([line for line in lines if line != option])["skipped_out_of_scope"] == {"unknown_placement": 1}
    lines[lines.index(option)] = option.replace("selectedPosition=1", "selectedPosition=2")
    assert set(result(lines)["divergences"][0]["fields"]) == {"actor.board"}


def test_hidden_draw_or_missing_draw_is_not_silently_matched():
    lines = opening() + entity(8, "CS2_147", zone="HAND", ATK=2, HEALTH=4, COST=4, BATTLECRY=1)
    lines += entity(9, "", zone="DECK")
    lines += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 5), change(8, "ZONE", "PLAY"))
    assert result(lines)["divergences"][0]["fields"] == {"actor.deck_size": {"predicted": 0, "actual": 1}}


def test_implicit_closure_and_unknown_triggers_cannot_pass():
    incomplete = opening() + strike()[:-1] + [record("id=1", "DebugPrintOptions")]
    assert result(incomplete)["skipped_out_of_scope"] == {"incomplete_block": 1}
    unknown = opening() + strike() + block("TRIGGER", 6, 5, change(5, "DAMAGE", 7))
    assert result(unknown)["skipped_out_of_scope"] == {"unsupported_trigger": 1}


def test_exhausted_attack_is_reported_even_when_damage_is_missing():
    lines = opening() + entity(6, "TIRED", ATK=3, HEALTH=5, NUM_ATTACKS_THIS_TURN=1)
    lines += block("ATTACK", 6, 5)
    assert result(lines)["divergences"][0]["fields"] == {"legal_action": {"predicted": False, "actual": True}}


def test_cli_no_scope_fails_closed_and_never_counts_animation(tmp_path, capsys):
    source = tmp_path / "Power.log"
    out = tmp_path / "summary.json"
    source.write_text("".join(opening() + strike()).replace("GameState.", "PowerTaskList."), encoding="utf-8")
    assert cli.main(["--input", str(source), "--output", str(out)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == [{"stage": "parse", "error": "no_create_game"}]
    assert report["coverage_rate"] is None and report["consistency_rate"] is None


def test_hero_weapon_swing_into_taunt_and_last_charge():
    lines = opening() + entity(6, "BLADE", kind="WEAPON", HEALTH=2, DAMAGE=1, ATK=3)
    lines += entity(7, "WALL", 2, HEALTH=3, ATK=4, TAUNT=1) + [change(4, "ARMOR", 3)]
    lines += block("ATTACK", 4, 7, change(4, "ARMOR", 0), change(4, "DAMAGE", 3),
                   change(7, "ZONE", "GRAVEYARD"), change(6, "ZONE", "GRAVEYARD"))
    assert result(lines)["matched"] == 1
    lines.remove(change(6, "ZONE", "GRAVEYARD"))
    delta = result(lines)["divergences"][0]["fields"]
    assert delta["actor.weapon_durability"] == {"predicted": 0, "actual": 1}


def test_weapon_into_armor_no_retaliation_and_generated_effects_do_not_inflate_scope():
    lines = opening() + entity(6, "BLADE", kind="WEAPON", DURABILITY=2, ATK=3)
    lines += entity(7, "OTHER", 2, "WEAPON", DURABILITY=3, ATK=9) + [change(5, "ARMOR", 1)]
    lines += block("ATTACK", 4, 5, change(5, "ARMOR", 0), change(5, "DAMAGE", 3),
                   *block("TRIGGER", 2, 0, change(6, "DAMAGE", 1)))
    assert result(lines)["matched"] == 1
    lines += block("TRIGGER", 6, 0, *entity(8, "TOKEN", ATK=1, HEALTH=1))
    report = result(lines)
    assert report["in_scope"] == 0 and report["partial_weapon_checks"][0]["matched"]
    lines.remove(change(6, "DAMAGE", 1))
    assert result(lines)["partial_weapon_failures"] == 1


def test_turn_with_hidden_draw_and_ready_resets_closes_at_main_action():
    lines = opening() + entity(6, "", 2, zone="DECK")
    lines += entity(7, "A", 2, HEALTH=4, ATK=2, EXHAUSTED=1)
    lines += [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1), change(1, "TURN", 4),
              change(3, "RESOURCES", 5), change(7, "EXHAUSTED", 0), change(6, "ZONE", "HAND"),
              change(1, "STEP", "MAIN_ACTION"), change(3, "RESOURCES_USED", 1)]
    assert result(lines)["matched"] == 1
    lines.remove(change(7, "EXHAUSTED", 0))
    assert set(result(lines)["divergences"][0]["fields"]) == {"actor.minions_ready"}


def test_turn_fatigue_damage_hits_armor_before_health():
    lines = opening() + [change(3, "FATIGUE", 1), change(5, "ARMOR", 1),
                         change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1),
                         change(1, "TURN", 4), change(3, "RESOURCES", 5),
                         change(3, "FATIGUE", 2), change(5, "ARMOR", 0), change(5, "DAMAGE", 2)]
    assert result(lines)["matched"] == 1
    lines.pop()
    assert result(lines)["divergences"][0]["fields"] == {"actor.hp": {"predicted": 28, "actual": 29}}


def assert_skip_detail(lines, reason, detail):
    default = result(lines)
    detailed = verify_replay(parse_powerlog(lines), include_skip_details=True)
    assert default["skipped_out_of_scope"] == {reason: 1}
    assert all("skip_detail" not in row for row in default["checkpoints"])
    skipped, = (row for row in detailed["checkpoints"] if row["status"] == "SKIPPED_OUT_OF_SCOPE")
    assert skipped["reason"] == reason
    assert skipped.pop("skip_detail") == detail
    assert detailed == default


@pytest.mark.parametrize(("attached", "aura", "detail"), [
    (8, 0, "board.attached_to_source"),
    (9, 0, "board.attached_to_target"),
    (0, 0, "board.unbound_enchantment"),
    (4, 1, "board.aura"),
])
def test_play_skip_detail_for_enchantments(attached, aura, detail):
    lines = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    lines += entity(9, "ENEMY", 2, ATK=1, HEALTH=7, ZONE_POSITION=1)
    lines += entity(10, "BUFF", kind="ENCHANTMENT", ATTACHED=attached, AURA=aura)
    lines += block("PLAY", 8, 9, change(2, "RESOURCES_USED", 5),
                   change(9, "DAMAGE", 6), change(8, "ZONE", "GRAVEYARD"))
    assert_skip_detail(lines, "aura_or_enchantment", detail)


def test_generated_entity_skip_detail_precedes_board_aura():
    lines = opening() + entity(7, "AURA", ATK=1, HEALTH=2, AURA=1)
    lines += entity(8, "RANDOM", kind="SPELL", zone="HAND")
    lines += block("PLAY", 8, 0, *entity(9, "TOKEN", ATK=3, HEALTH=3))
    assert_skip_detail(lines, "generated_or_transformed", "block.new_entity")


@pytest.mark.parametrize(("owner", "detail"), [
    (1, "board.friendly_deathrattle"),
    (2, "board.opposing_deathrattle"),
])
def test_board_deathrattle_skip_detail(owner, detail):
    lines = opening() + entity(7, "UNKNOWN_DR", owner, ATK=1, HEALTH=2, DEATHRATTLE=1)
    lines += entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    lines += block("PLAY", 8, 5, change(2, "RESOURCES_USED", 5),
                   change(5, "DAMAGE", 7), change(8, "ZONE", "GRAVEYARD"))
    assert_skip_detail(lines, "unsupported_deathrattle", detail)


def test_actor_deathrattle_skip_detail_leaves_match_and_divergence_unchanged():
    lines = opening() + entity(8, "UNKNOWN_DR", zone="HAND", ATK=1, HEALTH=2, COST=2, DEATHRATTLE=1)
    lines += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 3), change(8, "ZONE", "PLAY"))
    lines += opening() + strike(5) + entity(7, "OTHER", ATK=1, HEALTH=2, ZONE_POSITION=2)
    lines += block("ATTACK", 7, 5, change(5, "DAMAGE", 6))
    assert [row["status"] for row in result(lines)["checkpoints"]] == [
        "SKIPPED_OUT_OF_SCOPE", "DIVERGENCE", "MATCH",
    ]
    assert_skip_detail(lines, "unsupported_deathrattle", "actor.deathrattle")


def generated_play(zone):
    lines = opening() + entity(6, "CAST", kind="SPELL", zone="HAND")
    return lines + block("PLAY", 6, 0, *entity(7, "PRIVATE_TOKEN", 2, "ENCHANTMENT", zone))


def test_turn_full_entity_is_separate_from_action_generation():
    lines = opening() + [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1), change(1, "TURN", 4)]
    lines += entity(6, "", 2, zone="DECK") + [change(1, "STEP", "MAIN_ACTION")]
    assert_skip_detail(lines, "generated_or_transformed", "turn.full_entity")


def test_coverage_pools_checkpoints_and_exports_only_counts(tmp_path, capsys):
    first, second, out = (tmp_path / name for name in ("private-a.log", "private-b.log", "counts.json"))
    first.write_text("".join(opening() + strike() + generated_play("PLAY")
                             + generated_play("HAND") + generated_play("DECK")), encoding="utf-8")
    second.write_text("".join(opening() + strike(5) + generated_play("PLAY")), encoding="utf-8")
    args = ["--input", str(first), "--input", str(second), "--output", str(out)]
    assert coverage.main(args) == 1
    raw = out.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert [r["in_scope"] for r in report["inputs"]] == [1, 1]
    assert report["total_checkpoints"] == 6 and report["coverage_rate"] == 2 / 6
    assert report["divergence_count"] == 1 and report["consistency_rate"] == 1 / 2
    assert report["by_kind"]["ATTACK"]["in_scope"] == report["actions"]["in_scope"] == 2
    assert report["by_kind"]["PLAY"]["coverage_rate"] == 0
    assert report["by_kind"]["PLAY"]["consistency_rate"] is None
    assert report["by_kind"]["FATIGUE"]["coverage_rate"] is None
    assert report["skipped_out_of_scope"] == {"generated_or_transformed": 4}
    assert report["blockers"] == [
        {"kind": "PLAY", "reason": "generated_or_transformed", "detail": detail, "count": 2, "input_count": n}
        for detail, n in (("block.new_enchantment", 2), ("block.new_entity", 1))
    ]
    captured = capsys.readouterr()
    assert not captured.err and json.loads(captured.out)["coverage_rate"] == 2 / 6
    for private in ("private-", "SOLDIER", "PRIVATE_TOKEN", "GameAccountId", "entity_id", "card_id", "packet"):
        assert private not in raw + captured.out


@pytest.mark.parametrize("bad", [[], generated_play("PLAY")], ids=["parse-error", "zero-scope"])
def test_coverage_does_not_hide_unusable_input_behind_good_log(tmp_path, bad):
    a, b, out = (tmp_path / name for name in ("a.log", "b.log", "coverage.json"))
    a.write_text("".join(opening() + strike()), encoding="utf-8")
    b.write_text("".join(bad), encoding="utf-8")
    assert coverage.main(["--input", str(a), "--input", str(b), "--output", str(out)]) == 2
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["parse_errors"] == (0 if bad else 1)
    assert report["in_scope"] == 1 and report["inputs"][1]["in_scope"] == 0


def test_coverage_export_error_precedes_divergence_and_redacts_details(tmp_path, capsys):
    source, out = tmp_path / "private.log", tmp_path / "report.json"
    lines = opening() + [change("UNKNOWN HUMAN PLAYER", "RESOURCES", 3)] + opening() + strike(5)
    source.write_text("".join(lines), encoding="utf-8")
    assert coverage.main(["--input", str(source), "--output", str(out)]) == 2
    raw = out.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert report["export_errors"] == report["divergence_count"] == report["in_scope"] == 1
    captured = capsys.readouterr()
    for private in ("private.log", "UNKNOWN HUMAN PLAYER", "MissingPlayerData", "GameAccountId"):
        assert private not in raw + captured.out + captured.err


def test_coverage_rejects_alias_duplicate_and_never_overwrites(tmp_path, capsys):
    source = tmp_path / "private-source.log"
    source.write_text("".join(opening() + strike()), encoding="utf-8")
    out = tmp_path / "private-report.json"
    args = ["--input", str(source), "--output", str(out)]
    alias = tmp_path / "subdir"
    alias.mkdir()
    with pytest.raises(SystemExit) as error:
        coverage.main(args + ["--input", str(alias / ".." / source.name)])
    assert error.value.code == 2 and not out.exists()
    assert coverage.main(args) == 0
    saved = out.read_bytes()
    with pytest.raises(SystemExit) as error:
        coverage.main(args)
    assert error.value.code == 2 and out.read_bytes() == saved
    assert "private-" not in capsys.readouterr().err


def test_coverage_separates_partial_weapon_failures(tmp_path):
    source, out = tmp_path / "power.log", tmp_path / "coverage.json"
    lines = opening() + strike() + opening() + entity(6, "BLADE", kind="WEAPON", DURABILITY=2, ATK=3)
    lines += block("ATTACK", 4, 5, change(5, "DAMAGE", 4), *entity(7, "TOKEN", ATK=1, HEALTH=1))
    source.write_text("".join(lines), encoding="utf-8")
    assert coverage.main(["--input", str(source), "--output", str(out)]) == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["partial_weapon_checks"] == report["partial_weapon_failures"] == 1
    assert report["in_scope"] == report["matched"] == report["skipped_count"] == 1


@pytest.mark.parametrize("damage,status", [(4, "MATCH"), (5, "DIVERGENCE")])
def test_static_buff_uses_observed_attack_once(damage, status):
    lines = opening() + entity(7, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6) + strike(damage)
    report = result(lines)
    assert report["checkpoints"][0]["status"] == status
    if status == "DIVERGENCE":
        assert report["divergences"][0]["fields"] == {"opponent.hp": {"predicted": 26, "actual": 25}}


def test_stacked_static_buffs_on_both_combatants():
    lines = opening() + entity(6, "SOLDIER", ATK=9, HEALTH=12, ZONE_POSITION=1)
    lines += entity(7, "WALL", 2, ATK=6, HEALTH=10, ZONE_POSITION=1)
    lines += entity(8, "BE_013t2e2", kind="ENCHANTMENT", ATTACHED=6)
    lines += entity(9, "RLK_814e", kind="ENCHANTMENT", ATTACHED=6)
    lines += entity(10, "BE_013t2e1", 2, "ENCHANTMENT", ATTACHED=7)
    lines += entity(11, "CS2_087e", 2, "ENCHANTMENT", ATTACHED=7)
    lines += block("ATTACK", 6, 7, change(7, "DAMAGE", 9), change(6, "DAMAGE", 6))
    assert result(lines)["matched"] == 1


@pytest.mark.parametrize("buff,health", [("CS2_004e", 7), ("ULD_191e", 6)])
def test_direct_damage_static_health_buff_survival_and_death(buff, health):
    lines = opening() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    lines += entity(9, "ENEMY", 2, ATK=1, HEALTH=health, ZONE_POSITION=1)
    lines += entity(10, buff, 2, "ENCHANTMENT", ATTACHED=9)
    deaths = []
    if health == 6:
        deaths = block("DEATHS", 1, 0, change(9, "ZONE", "GRAVEYARD"),
                       change(10, "ZONE", "REMOVEDFROMGAME"))
    lines += block("PLAY", 8, 9, change(2, "RESOURCES_USED", 5), change(9, "DAMAGE", 6),
                   change(8, "ZONE", "GRAVEYARD"), *deaths)
    assert result(lines)["matched"] == 1


@pytest.mark.parametrize("effect", [
    change(8, "ZONE", "REMOVEDFROMGAME"), change(8, "ATTACHED", 7),
])
def test_static_buff_cannot_leave_or_move_from_surviving_attacker(effect):
    lines = opening() + entity(6, "SOLDIER", ATK=3, HEALTH=5, ZONE_POSITION=1)
    lines += entity(7, "OTHER", ATK=2, HEALTH=4, ZONE_POSITION=2)
    lines += entity(8, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6)
    lines += block("ATTACK", 6, 5, change(5, "DAMAGE", 4), effect)
    assert result(lines)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}


@pytest.mark.parametrize("extra", [
    entity(8, "RLK_814e", kind="ENCHANTMENT", ATTACHED=6, AURA=1),
    entity(8, "UNKNOWN_BUFF", kind="ENCHANTMENT", ATTACHED=6),
])
def test_static_buff_does_not_mask_dynamic_or_unknown_effects(extra):
    lines = opening() + entity(7, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6) + extra + strike()
    assert result(lines)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}


@pytest.mark.parametrize("stats", [{"HEALTH": 5}, {"ATK": 1, "HEALTH": 5}, {"ATK": 3, "HEALTH": 2}])
def test_static_buffs_require_observed_stats_covering_total_gain(stats):
    lines = opening() + entity(6, "SOLDIER", ZONE_POSITION=1, **stats)
    lines += entity(7, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6)
    lines += entity(8, "RLK_814e", kind="ENCHANTMENT", ATTACHED=6)
    lines += block("ATTACK", 6, 5, change(5, "DAMAGE", 4))
    assert result(lines)["skipped_out_of_scope"] == {"aura_or_enchantment": 1}


@pytest.mark.parametrize("mutation", [[], [change(8, "ATTACHED", 6), change(8, "ATTACHED", 7)]])
def test_death_cleanup_allows_hide_but_not_transient_reattachment(mutation):
    lines = opening() + entity(6, "SOLDIER", ATK=4, HEALTH=5, ZONE_POSITION=1)
    lines += entity(7, "WALL", 2, ATK=2, HEALTH=4, ZONE_POSITION=1)
    lines += entity(8, "ULD_191e", 2, "ENCHANTMENT", ATTACHED=7) + tags(**{"1037": 1})
    cleanup = block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD"), change(8, 1234, 5),
                    record("HIDE_ENTITY - Entity=8 tag=ZONE value=PLAY"), change(8, "ZONE", "REMOVEDFROMGAME"))
    lines += block("ATTACK", 6, 7, change(6, "DAMAGE", 2), change(7, "DAMAGE", 4), *mutation, *cleanup)
    if mutation:
        assert_skip_detail(lines, "aura_or_enchantment", "block.enchantment_change")
    else:
        assert result(lines)["matched"] == 1
        # A wrong lethal outcome must still fail the independent simulation.
        lines[lines.index(record("    tag=ATK value=4"))] = record("    tag=ATK value=3")
        assert "deaths" in result(lines)["divergences"][0]["fields"]


@pytest.mark.parametrize("flags", [
    {"TAG_ONE_TURN_EFFECT": 1}, {"TAG_SCRIPT_DATA_NUM_1": 1}, {"DEATHRATTLE": 1}, {"1037": 2},
])
def test_known_stat_buff_with_nonstatic_tags_is_out_of_scope(flags):
    lines = opening() + entity(7, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6, **flags) + strike()
    assert_skip_detail(lines, "aura_or_enchantment", "board.attached_to_source")


def aura_board():
    return opening() + entity(7, "BOT_039", ATK=1, HEALTH=7, AURA=1, ZONE_POSITION=2)


def test_inactive_deathrattle_aura_allows_combat_spell_and_turn():
    assert result(aura_board() + strike())["matched"] == 1
    assert result(aura_board() + strike(5))["divergence_count"] == 1
    spell = aura_board() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    spell += block("PLAY", 8, 5, change(2, "RESOURCES_USED", 5),
                   change(5, "DAMAGE", 7), change(8, "ZONE", "GRAVEYARD"))
    assert result(spell)["matched"] == 1
    turn = aura_board() + entity(8, "", 2, zone="DECK")
    turn += [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1), change(1, "TURN", 4),
             change(3, "RESOURCES", 5), change(8, "ZONE", "HAND"), change(1, "STEP", "MAIN_ACTION")]
    assert result(turn)["matched"] == 1


@pytest.mark.parametrize("extra", [
    entity(8, "EX1_029", ATK=2, HEALTH=1),
    entity(8, "UNKNOWN", 2, ATK=2, HEALTH=1, DEATHRATTLE=1),
    entity(8, "OTHER_AURA", 2, ATK=1, HEALTH=3, AURA=1),
    entity(8, "BLADE", kind="WEAPON", DURABILITY=2, ATK=3, DEATHRATTLE=1),
])
def test_aura_remains_excluded_with_other_effects_in_play(extra):
    assert_skip_detail(aura_board() + extra + strike(), "aura_or_enchantment", "board.aura")


def test_aura_rejects_direct_participation_and_incoming_deathrattle():
    attack = aura_board() + block("ATTACK", 7, 5, change(5, "DAMAGE", 2))
    assert_skip_detail(attack, "aura_or_enchantment", "board.aura")
    play = aura_board() + entity(8, "EX1_029", zone="HAND", ATK=2, HEALTH=1, COST=1, DEATHRATTLE=1)
    play += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 2), change(8, "ZONE", "PLAY"))
    assert_skip_detail(play, "aura_or_enchantment", "block.aura_interaction")


@pytest.mark.parametrize("kind", ["ATTACK", "TURN"])
def test_aura_rejects_transient_public_deathrattle(kind):
    lines = aura_board() + entity(8, "OTHER", 2, ATK=1, HEALTH=2)
    changes = [change(8, "DEATHRATTLE", 1), change(8, "DEATHRATTLE", 0)]
    if kind == "ATTACK":
        lines += strike()[:-1] + changes + [record("BLOCK_END")]
        detail = "block.aura_interaction"
    else:
        lines += [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1),
                  change(1, "TURN", 4), *changes, change(1, "STEP", "MAIN_ACTION")]
        detail = "turn.aura_interaction"
    assert_skip_detail(lines, "aura_or_enchantment", detail)


def test_aura_turn_only_accepts_refresh_changes():
    lines = aura_board() + entity(8, "", 2, zone="DECK")
    lines += [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1),
              change(1, "TURN", 4), change(3, "RESOURCES", 5), change(8, "ZONE", "HAND"),
              change(7, "NUM_TURNS_IN_PLAY", 2), change(1, "STEP", "MAIN_ACTION")]
    assert result(lines)["matched"] == 1
    lines.insert(-1, change(7, "AURA", 0))
    assert_skip_detail(lines, "aura_or_enchantment", "turn.aura_interaction")


def test_missing_attachment_controller_cannot_bypass_scope():
    lines = opening() + entity(7, "ICC_210e", 0, "ENCHANTMENT", ATTACHED=6) + strike()
    assert_skip_detail(lines, "aura_or_enchantment", "board.unknown_controller")


def test_incoming_temporary_attachment_cannot_vanish_on_cleanup():
    lines = opening() + entity(7, "ICC_210e", kind="ENCHANTMENT", ATTACHED=6)
    lines += entity(8, "OTHER", ATK=2, HEALTH=4, ZONE_POSITION=2)
    lines += entity(9, "UNKNOWN_BUFF", kind="ENCHANTMENT", ATTACHED=8)
    lines += strike()[:-1] + [change(9, "ATTACHED", 6), change(9, "ZONE", "REMOVEDFROMGAME"), record("BLOCK_END")]
    assert_skip_detail(lines, "aura_or_enchantment", "block.enchantment_change")


def test_aura_checks_transient_effects_after_entering_play():
    lines = aura_board() + entity(8, "CS2_029", kind="SPELL", zone="HAND", COST=4)
    lines += block("PLAY", 8, 5, change(2, "RESOURCES_USED", 5), change(5, "DAMAGE", 7),
                   change(8, "ZONE", "PLAY"), change(8, "DEATHRATTLE", 1),
                   change(8, "DEATHRATTLE", 0), change(8, "ZONE", "GRAVEYARD"))
    assert_skip_detail(lines, "aura_or_enchantment", "block.aura_interaction")


def test_aura_rejects_transient_other_aura_and_turn_deactivation():
    combat = aura_board() + strike()[:-1] + [change(6, "AURA", 1), change(6, "AURA", 0), record("BLOCK_END")]
    assert_skip_detail(combat, "aura_or_enchantment", "block.aura_interaction")
    turn = aura_board() + entity(8, "", 2, zone="DECK")
    turn += [change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1),
             change(1, "TURN", 4), change(3, "RESOURCES", 5), change(8, "ZONE", "HAND"),
             change(7, "AURA", 0), change(7, "AURA", 1), change(1, "STEP", "MAIN_ACTION")]
    assert_skip_detail(turn, "aura_or_enchantment", "turn.aura_interaction")


def test_hidden_tags_behind_aura_do_not_change_scope():
    lines = aura_board() + entity(8, "", 2, zone="HAND")
    lines += strike()[:-1] + [change(8, "DEATHRATTLE", 1), change(8, "AURA", 1), record("BLOCK_END")]
    assert result(lines)["matched"] == 1


@pytest.mark.parametrize("zone", ["PLAY", "HAND", "DECK"])
def test_untagged_deathrattle_only_matters_during_public_entry(zone):
    lines = aura_board() + entity(8, "EX1_029", 2, zone="SETASIDE", ATK=2, HEALTH=1)
    lines += strike()[:-1] + [change(8, "ZONE", zone), change(8, "ZONE", "REMOVEDFROMGAME"), record("BLOCK_END")]
    if zone == "PLAY":
        assert_skip_detail(lines, "aura_or_enchantment", "block.aura_interaction")
    else:
        assert result(lines)["matched"] == 1


def dragonling_play(*generated, position=1):
    lines = opening() + entity(8, "EX1_025", zone="HAND", COST=4, ATK=2, HEALTH=4,
                               ZONE_POSITION=1, BATTLECRY=1)
    return lines + block("PLAY", 8, 0, change(2, "RESOURCES_USED", 5),
                         change(8, "ZONE", "PLAY"), change(8, "ZONE_POSITION", position),
                         change(8, "EXHAUSTED", 1), *block("POWER", 8, 0, *generated))


def dragonling(eid=9, *, creator=8, attack=2, position=2):
    return entity(eid, "EX1_025t", CREATOR=creator, ATK=attack, HEALTH=1,
                  ZONE_POSITION=position, EXHAUSTED=1)


@pytest.mark.parametrize("attack,status", [(2, "MATCH"), (3, "DIVERGENCE")])
def test_battlecry_summon_compares_generated_stats(attack, status):
    lines = dragonling_play(*dragonling(attack=attack))
    assert result(lines)["checkpoints"][0]["status"] == status


@pytest.mark.parametrize("lines", [
    dragonling_play(*dragonling(creator=4)),
    dragonling_play(*dragonling(), *dragonling(10, position=3)),
    dragonling_play(),
    dragonling_play(*dragonling(position=1), position=2),
], ids=["wrong-creator", "extra-token", "missing-token", "token-on-left"])
def test_battlecry_summon_requires_exact_generation_and_order(lines):
    report = result(lines)
    assert report["total_checkpoints"] == 1 and report["matched"] == 0


def beaming_sidekick_play(*, target=6, attached=6, health=5):
    lines = opening() + entity(6, "SOLDIER", ATK=2, HEALTH=3, ZONE_POSITION=1)
    lines += entity(8, "CORE_ULD_191", zone="HAND", COST=1, ATK=1, HEALTH=2,
                    ZONE_POSITION=1, BATTLECRY=1)
    lines += [record(f"selectedOption=1 selectedSubOption=-1 selectedTarget={target} selectedPosition=2",
                     "SendOption")]
    buff = entity(9, "ULD_191e", kind="ENCHANTMENT", CREATOR=8, ATTACHED=attached)
    return lines + block("PLAY", 8, target, change(2, "RESOURCES_USED", 2),
                         change(8, "ZONE", "PLAY"), change(8, "ZONE_POSITION", 2),
                         change(8, "EXHAUSTED", 1),
                         *block("POWER", 8, target, *buff, change(6, "HEALTH", health)))


@pytest.mark.parametrize("health,status", [(5, "MATCH"), (6, "DIVERGENCE")])
def test_battlecry_buff_compares_health_gain(health, status):
    lines = beaming_sidekick_play(health=health)
    assert result(lines)["checkpoints"][0]["status"] == status


@pytest.mark.parametrize("mutation", [{"attached": 8}, {"target": 999}])
def test_battlecry_buff_requires_attachment_to_known_target(mutation):
    report = result(beaming_sidekick_play(**mutation))
    assert report["total_checkpoints"] == 1 and report["matched"] == 0


def power_word_shield_play(*draw):
    lines = opening() + entity(6, "SOLDIER", ATK=2, HEALTH=3, ZONE_POSITION=1)
    lines += entity(8, "CORE_CS2_004", kind="SPELL", zone="HAND", COST=1, ZONE_POSITION=1)
    lines += entity(9, "", kind="SPELL", zone="DECK")
    buff = entity(10, "CS2_004e", kind="ENCHANTMENT", CREATOR=8, ATTACHED=6)
    return lines + block("PLAY", 8, 6, change(2, "RESOURCES_USED", 2), change(8, "ZONE", "PLAY"),
                         *block("POWER", 8, 6, *buff, change(6, "HEALTH", 5), *draw),
                         change(8, "ZONE", "GRAVEYARD"))


def test_spell_buff_and_revealed_deck_draw_match_together():
    show = record("SHOW_ENTITY - Updating Entity=9 CardID=CS2_029")
    lines = power_word_shield_play(show, *tags(CARDTYPE="SPELL", CONTROLLER=1),
                                  change(9, "ZONE", "HAND"))
    cp, = parse_powerlog(lines).checkpoints
    assert cp.tape.draws == ((9, "CS2_029"),)
    assert result(lines)["matched"] == 1


@pytest.mark.parametrize("draw", [[], [change(9, "ZONE", "HAND")]], ids=["missing", "unrevealed"])
def test_spell_buff_cannot_mask_missing_draw_evidence(draw):
    report = result(power_word_shield_play(*draw))
    assert report["total_checkpoints"] == 1 and report["matched"] == 0


def passive_play(card_id, *effects, **flags):
    lines = opening() + entity(6, "OTHER_DR", 2, ATK=1, HEALTH=2, DEATHRATTLE=1, ZONE_POSITION=1)
    lines += entity(8, card_id, zone="HAND", COST=2, ATK=2, HEALTH=1, **flags)
    return lines + block("PLAY", 8, 0, change(2, "RESOURCES_USED", 3), change(8, "ZONE", "PLAY"),
                         change(8, "ZONE_POSITION", 1), *effects)


def test_deathrattle_entry_and_inert_board_do_not_require_death_resolution():
    assert result(passive_play("CORE_EX1_096", DEATHRATTLE=1))["matched"] == 1
    assert result(passive_play("CS2_172"))["matched"] == 1
    wrong = passive_play("CORE_EX1_096", change(8, "ATK", 3), DEATHRATTLE=1)
    assert "actor.board" in result(wrong)["divergences"][0]["fields"]
    for flags in ({}, {"DEATHRATTLE": 1, "COMBO": 1}, {"DEATHRATTLE": 1, "BATTLECRY": 1}):
        assert result(passive_play("CORE_EX1_096", **flags))["in_scope"] == 0
    assert result(passive_play("UNKNOWN_DR", DEATHRATTLE=1))["in_scope"] == 0


@pytest.mark.parametrize("effects", [
    block("TRIGGER", 6, 0), block("TRIGGER", 8, 0), block("POWER", 6, 0),
    block("DEATHS", 1, 0, change(6, "ZONE", "GRAVEYARD")),
    [change(6, "DAMAGE", 2), change(6, "DAMAGE", 0)],
    [change(6, "ZONE", "GRAVEYARD"), change(6, "ZONE", "PLAY")],
])
def test_deathrattle_play_still_excludes_resolution_and_transient_damage(effects):
    assert result(passive_play("CORE_EX1_096", *effects, DEATHRATTLE=1))["in_scope"] == 0


@pytest.mark.parametrize("extra", [
    block("TRIGGER", 8, 0),
    [change(9, "AURA", 1), change(9, "AURA", 0)],
    [change(9, "ZONE", "HAND"), change(9, "ZONE", "PLAY")],
    entity(10, "", 2, zone="DECK"),
])
def test_single_summon_cannot_bypass_other_effects(extra):
    assert result(dragonling_play(*dragonling(), *extra))["in_scope"] == 0


def test_battlecry_requires_known_position_and_board_capacity():
    lines = dragonling_play(*dragonling())
    lines[len(opening()):len(opening())] = entity(6, "ALLY", ATK=1, HEALTH=1, ZONE_POSITION=1)
    assert result(lines)["in_scope"] == 0
    allies = [line for i in range(6) for line in entity(10 + i, "ALLY", ATK=1, HEALTH=1, ZONE_POSITION=i + 1)]
    option = record("selectedOption=1 selectedSubOption=-1 selectedTarget=0 selectedPosition=7", "SendOption")
    full = opening() + allies + [option] + dragonling_play(*dragonling(position=8), position=7)[len(opening()):]
    assert result(full)["in_scope"] == 0


def test_enchantment_may_be_revealed_from_setaside_but_never_from_hidden_zones():
    for zone in ("SETASIDE", "HAND", "DECK"):
        lines = beaming_sidekick_play()
        start = lines.index(record("FULL_ENTITY - Creating ID=9 CardID=ULD_191e"))
        end = lines.index(change(6, "HEALTH", 5))
        lines[start:end] = [
            record("FULL_ENTITY - Creating ID=9 CardID="), *tags(CONTROLLER=1, ZONE=zone),
            record("SHOW_ENTITY - Updating Entity=9 CardID=ULD_191e"),
            *tags(CONTROLLER=1, CARDTYPE="ENCHANTMENT", ZONE="SETASIDE", ATTACHED=6, CREATOR=8),
            change(9, "ZONE", "PLAY"),
        ]
        assert result(lines)["matched"] == int(zone == "SETASIDE")


def test_damage_trigger_prevents_shield_projection():
    lines = power_word_shield_play(record("SHOW_ENTITY - Updating Entity=9 CardID=CS2_029"),
                                  *tags(CONTROLLER=1), change(9, "ZONE", "HAND"))
    lines[len(opening()):len(opening())] = entity(7, "NEW1_020", ATK=3, HEALTH=2, ZONE_POSITION=2)
    assert result(lines)["in_scope"] == 0


@pytest.mark.parametrize("effects", [
    [change(8, "ZONE", "GRAVEYARD"), change(8, "ZONE", "PLAY")],
    [change(8, "DAMAGE", 1), change(8, "DAMAGE", 0)],
    [change(8, "CONTROLLER", 2), change(8, "CONTROLLER", 1)],
])
def test_new_deathrattle_minion_cannot_disappear_and_return(effects):
    assert result(passive_play("CORE_EX1_096", *effects, DEATHRATTLE=1))["in_scope"] == 0


@pytest.mark.parametrize("tag,spell,sidekick", [
    ("CANT_BE_TARGETED", 0, 0), ("CANT_BE_TARGETED_BY_SPELLS", 0, 1),
    ("CANT_BE_TARGETED_BY_BATTLECRIES", 1, 0), ("ELUSIVE", 0, 1),
])
def test_fixed_buffs_require_legal_targets(tag, spell, sidekick):
    shield = power_word_shield_play(record("SHOW_ENTITY - Updating Entity=9 CardID=CS2_029"),
                                    *tags(CONTROLLER=1), change(9, "ZONE", "HAND"))
    for lines, expected in ((shield, spell), (beaming_sidekick_play(), sidekick)):
        lines.insert(lines.index(record("    tag=ATK value=2")), record(f"    tag={tag} value=1"))
        assert result(lines)["matched"] == expected


@pytest.mark.parametrize("extra", [block("POWER", 8, 0), tags(TRANSFORMED_FROM_CARD=1)])
def test_summon_rejects_nested_power_or_transform(extra):
    assert result(dragonling_play(*dragonling(), *extra))["in_scope"] == 0


def test_unrevealed_play_and_divergent_draw_never_serialize_private_ids():
    truncated = opening() + entity(8, "PRIVATE_CARD", 2, zone="HAND") + block("PLAY", 8, 0)
    report = result(truncated)
    assert report["in_scope"] == 0 and "PRIVATE_CARD" not in json.dumps(report)
    lines = opening() + entity(8, "PRIVATE_DRAW", zone="DECK") + strike()[:-1]
    lines += [record("SHOW_ENTITY - Updating Entity=8 CardID=PRIVATE_DRAW"),
              change(8, "ZONE", "HAND"), record("BLOCK_END")]
    report = result(lines)
    assert report["divergence_count"] == 1 and "PRIVATE_DRAW" not in json.dumps(report)


def test_actor_copy_history_is_distinct_from_in_step_copying():
    prior = dragonling_play(*dragonling())
    prior.insert(prior.index(record("    tag=BATTLECRY value=1")), record("    tag=COPIED_FROM_ENTITY_ID value=42"))
    assert result(prior)["matched"] == 1
    assert result(dragonling_play(*dragonling(), *tags(COPIED_FROM_ENTITY_ID=42)))["in_scope"] == 0
    assert result(dragonling_play(*dragonling(), change(8, "COPIED_FROM_ENTITY_ID", 42)))["in_scope"] == 0


@pytest.mark.parametrize("tag", ["COPIED_FROM_ENTITY_ID", "TRANSFORMED_FROM_CARD"])
def test_shield_cannot_change_identity_during_cast(tag):
    lines = power_word_shield_play(record("SHOW_ENTITY - Updating Entity=9 CardID=CS2_029"),
                                  *tags(CONTROLLER=1), change(9, "ZONE", "HAND"), change(8, tag, 42))
    assert result(lines)["in_scope"] == 0
