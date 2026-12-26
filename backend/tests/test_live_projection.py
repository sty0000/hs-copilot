"""Synthetic live evidence for the public, versioned analysis copy."""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.analysis_state import AnalysisTicket
from app.game import CardCoverage, StreamingStateAdapter, legal_actions, solve_lethal
from test_live_logs import entity, record


def options(*, target=4, error=""):
    lines = [record("id=1", "DebugPrintOptions"),
             record("option 1 type=POWER mainEntity=6" + error, "DebugPrintOptions")]
    if target is not None:
        lines.append(record(f"target 1 entity={target}", "DebugPrintOptions"))
    return lines


def scene(*, build=258741, card="CS2_029", cost=4, target=4, error="", extra=(),
          hidden="", health=6, power_used=0):
    lines = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=7"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("    tag=HERO_ENTITY value=4"), record("    tag=CURRENT_PLAYER value=0"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=HERO_ENTITY value=5"), record("    tag=CURRENT_PLAYER value=1"),
        record("    tag=RESOURCES value=6"), record("    tag=RESOURCES_USED value=0"),
        *entity(4, "HERO_01", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", HEALTH=30,
                DAMAGE=30 - health, ARMOR=0),
        *entity(5, "HERO_08", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", HEALTH=30, DAMAGE=0, ARMOR=0),
        *entity(7, hidden, CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        *entity(8, hidden, CONTROLLER=1, ZONE="DECK", CARDTYPE="MINION"),
    ]
    tags = {} if cost is None else {"COST": cost}
    if card == "HERO_08bp":
        lines += entity(6, card, CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO_POWER",
                        EXHAUSTED=power_used, **tags)
    elif card == "CS2_172":
        lines += entity(6, card, CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION",
                        ZONE_POSITION=1, ATK=3, HEALTH=2, **tags)
    else:
        lines += entity(6, card, CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL", ZONE_POSITION=1, **tags)
    if build is not None:
        lines.append(record(f"BuildNumber={build}", "DebugPrintGame"))
    return lines + [
        record("GameType=GT_RANKED", "DebugPrintGame"),
        record("FormatType=FT_STANDARD", "DebugPrintGame"),
        *extra, *options(target=target, error=error),
    ]


def consume(lines, *, injected=False):
    adapter = StreamingStateAdapter()
    for line in lines:
        if injected:
            adapter.apply(line)
        else:
            adapter.consume_power_line(line)
    adapter.log_health = "live"
    return adapter


def view(adapter):
    ticket = AnalysisTicket(adapter.sync_revision(), "projection", True)
    return ticket.live_copy(adapter)


def test_public_spell_is_projected_only_on_copy_and_independent_of_hidden_zones():
    adapter = consume(scene())
    copy = view(adapter)
    assert copy.hand[0].coverage == CardCoverage.EXACT
    assert copy.hand[0].damage == 6
    assert adapter.state.hand[0].coverage == CardCoverage.OPAQUE
    assert not adapter.state.hand[0].effects and not adapter.state.hand[0].damage
    result = solve_lethal(copy)
    assert result.feasible and result.actions[0].target == "enemy_hero"
    assert result.actions[0].source_ref.instance_id == "6"
    masked = solve_lethal(view(consume(scene(hidden="PRIVATE_OPPONENT"))))
    assert masked.actions == result.actions


@pytest.mark.parametrize("changes", [
    {"build": None}, {"build": 258742}, {"cost": None}, {"cost": 3}, {"target": None},
    {"target": 5}, {"error": " error=REQ_YOUR_TURN errorParam="},
    {"extra": [record("TAG_CHANGE Entity=3 tag=SPELLPOWER value=1")]},
    {"extra": [record("RESET_GAME")]},
    {"extra": [record("TAG_CHANGE Entity=FixturePlayer tag=SPELLPOWER value=1")]},
    {"extra": [record("TAG_CHANGE Entity=4 tag=IMMUNE value=1")]},
    {"extra": [record("TAG_CHANGE Entity=4 tag=HEALTH_MINIMUM value=1")]},
    {"health": 7, "extra": [record("TAG_CHANGE Entity=6 tag=ATK value=7")]},
    {"card": "UNKNOWN", "extra": [record("SHOW_ENTITY - Updating Entity=6 CardID=CS2_029")]},
    {"extra": [record("TAG_CHANGE Entity=6 tag=CREATOR value=4")]},
    {"extra": [record("TAG_CHANGE Entity=3 tag=HERO_ENTITY value=4")]},
    {"extra": [record("GameType=GT_BATTLEGROUNDS", "DebugPrintGame")]},
    {"extra": entity(10, "UNKNOWN_MINION", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION",
                     ZONE_POSITION=1, ATK=1, HEALTH=1)},
    {"extra": entity(10, "UNKNOWN_AURA", CONTROLLER=2, ZONE="PLAY", CARDTYPE="ENCHANTMENT",
                     ATTACHED=6, AURA=1)},
    {"extra": entity(10, "", CONTROLLER=1, ZONE="SECRET", CARDTYPE="SPELL")},
])
def test_incomplete_or_inconsistent_evidence_never_certifies(changes):
    assert not solve_lethal(view(consume(scene(**changes)))).feasible


def test_synthetic_event_injection_cannot_supply_live_proof():
    assert not solve_lethal(view(consume(scene(), injected=True))).feasible


@pytest.mark.parametrize("hidden", ["CS2_172", "", "PRIVATE_OPPONENT"])
def test_repeated_reveal_cannot_depend_on_a_previously_hidden_identity(hidden):
    revealed = [record("SHOW_ENTITY - Updating Entity=7 CardID=CS2_172"),
                record("    tag=ZONE value=PLAY"), record("    tag=ZONE_POSITION value=1"),
                record("    tag=ATK value=3"), record("    tag=HEALTH value=2")]
    state = view(consume(scene(hidden=hidden, extra=revealed)
                         + [record("target 2 entity=7", "DebugPrintOptions")]))
    assert state.live_evidence["status"] == "unsupported_state"
    assert not solve_lethal(state).feasible


@pytest.mark.parametrize("denied", ["option 2 type=POWER mainEntity=6", "target 2 entity=4"])
def test_conflicting_source_or_target_revokes_entire_options_batch(denied):
    adapter = consume(scene() + [record(denied + " error=REQ_YOUR_TURN errorParam=", "DebugPrintOptions")])
    assert not solve_lethal(view(adapter)).feasible
    for line in options():
        adapter.consume_power_line(line)
    assert solve_lethal(view(adapter)).feasible


def test_only_current_options_on_the_current_instance_can_authorize_an_action():
    adapter = consume(scene())
    ticket = AnalysisTicket.begin(adapter, {"state_revision": adapter.sync_revision()}, "before")
    adapter.consume_power_line(record("TAG_CHANGE Entity=6 tag=COST value=3"))
    adapter.consume_power_line(record("TAG_CHANGE Entity=6 tag=COST value=4"))
    with pytest.raises(HTTPException):
        ticket.finish(adapter)
    assert view(adapter).live_evidence["status"] == "awaiting_options"
    for line in options():
        adapter.consume_power_line(line)
    assert solve_lethal(view(adapter)).feasible
    adapter.consume_power_line(record("id=2", "DebugPrintOptions"))
    assert not solve_lethal(view(adapter)).feasible


def test_plain_minion_play_is_legal_without_immediate_attack():
    state = view(consume(scene(card="CS2_172", cost=2, target=None)))
    assert state.hand[0].coverage == CardCoverage.EXACT
    assert any(action.kind == "play" and action.source_ref.instance_id == "6"
               for action in legal_actions(state))
    assert not solve_lethal(state).feasible


def test_confirmed_fireblast_requires_ready_power_and_target():
    args = dict(card="HERO_08bp", cost=2, health=1)
    state = view(consume(scene(**args)))
    assert state.hero_power_available and state.hero_power_damage == 1
    result = solve_lethal(state)
    assert result.feasible and result.actions[0].kind == "hero_power"
    for changes in ({"power_used": 1}, {"target": None}, {"cost": 1}, {"build": None}):
        assert not solve_lethal(view(consume(scene(**{**args, **changes})))).feasible


def test_version_change_revokes_pending_ticket_and_cannot_bleed_into_next_match():
    adapter = consume(scene())
    ticket = AnalysisTicket.begin(adapter, {"state_revision": adapter.sync_revision()}, "before")
    assert solve_lethal(ticket.live_copy(adapter)).feasible
    adapter.consume_power_line(record("BuildNumber=258742", "DebugPrintGame"))
    with pytest.raises(HTTPException) as exc:
        ticket.finish(adapter)
    assert exc.value.status_code == 409
    assert not solve_lethal(view(adapter)).feasible
    for line in scene(build=None):
        adapter.consume_power_line(line)
    assert not solve_lethal(view(adapter)).feasible


def test_synthetic_log_through_gated_endpoint_preserves_selected_verified_line(tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))
    (session / "Power.log").write_text("".join(scene(hidden="PRIVATE_OPPONENT")), encoding="utf8")

    async def forbidden(*args, **kwargs):
        pytest.fail("A verified public line must not invoke a model")

    monkeypatch.setattr(main.router, "complete", forbidden)
    with TestClient(main.app) as client:
        assert client.post("/api/logs/poll").status_code == 200
        snapshot = client.get("/api/state").json()
        assert "PRIVATE_OPPONENT" not in str(snapshot)
        snapshot.update(opponent_health=30, hand=[{"card_id": "INJECTED", "cost": 1, "damage": 40}])
        payload = {"state": snapshot, "analysis_request_id": "live-exact"}
        response = client.post("/api/llm/analysis/gated", json=payload)
        assert response.status_code == 200
        assert "INJECTED" not in response.text and "PRIVATE_OPPONENT" not in response.text
        body = response.json()
        assert body["live_evidence"] == {"build": 258741, "status": "verified_scope"}
        assert body["gate"] == "gate1" and body["llm_used"] is False
        selected = body["routes"][body["chosen_line_id"]]
        assert selected["lethal_verified"] and selected["damage_basis"] == "exact"
        assert selected["actions"] == body["lethal_actions"] == body["chosen_actions"]
        assert client.get("/api/state").json()["live_tracker"]["candidate_coverage"] == "exact"
        assert main.adapter.state.hand[0].coverage == CardCoverage.OPAQUE
