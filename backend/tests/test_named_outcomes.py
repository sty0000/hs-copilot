"""Synthetic player metadata and PLAYSTATE records through the temporary watcher."""
import pytest

from test_live_logs import entity, local_action, opening, record
from test_live_outcomes import COMPLETE, consumer, power, tag


pytestmark = pytest.mark.asyncio
NAMES = ((1, "Alpha#1234"), (2, "Bravo#5678"))
ANON = "UNKNOWN HUMAN PLAYER"


def game(local, mappings=(), *, early=False):
    lines = opening()[:5]
    position = 1 if early else len(lines)
    lines[position:position] = [
        record(f"PlayerID={pid}, PlayerName={name}", "DebugPrintGame")
        for pid, name in mappings
    ]
    return [*lines, *entity(6, "OWN", CONTROLLER=local, ZONE="HAND", CARDTYPE="MINION"),
            *local_action()]


async def outcomes(power, *games):
    results = []
    logs = consumer(results)
    power.write_text("".join(
        "".join(lines + [COMPLETE]).replace("01:02:03", f"01:{minute:02}:03")
        for minute, lines in enumerate(games, 2)
    ), encoding="utf8")
    await logs.poll()
    return [outcome for _, outcome in results]


@pytest.mark.parametrize("local", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
async def test_terminal_order_cannot_identify_players(power, local, reverse):
    end = [tag("Alpha", "WON"), tag("Bravo", "LOST")]
    if reverse:
        end.reverse()
    assert await outcomes(power, game(local) + end) == ["unknown"]


@pytest.mark.parametrize("local,expected", [(1, "win"), (2, "loss")])
@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_explicit_metadata_resolves_unique_short_name(power, local, expected, early, reverse):
    end = [tag("Alpha", "WON"), tag("Bravo#5678", "LOST")]
    if reverse:
        end.reverse()
    assert await outcomes(power, game(local, NAMES, early=early) + end) == [expected]


@pytest.mark.parametrize("local", [1, 2])
async def test_shared_placeholder_does_not_bind_by_order(power, local):
    lines = game(local, ((1, ANON), (2, ANON)))
    assert await outcomes(power, lines + [tag(ANON, "WON")]) == ["unknown"]


async def test_placeholder_cannot_claim_remaining_player(power):
    lines = game(2, ((1, "Alpha"), (2, ANON)))
    assert await outcomes(power, lines + [tag("Alpha", "LOST"), tag(ANON, "WON")]) == ["unknown"]


async def test_real_metadata_after_placeholders_restores_identity(power):
    lines = game(2, ((1, ANON), (2, ANON), *NAMES))
    assert await outcomes(power, lines + [tag("Bravo", "WON")]) == ["win"]


@pytest.mark.parametrize("conflict", [
    ((1, "Alpha"), (2, "Alpha")),
    ((1, "Alpha#1234"), (2, "Alpha#5678")),
    ((1, "Alpha"), (1, "Bravo")),
])
async def test_conflict_does_not_misattribute_or_swallow_next_game(power, conflict):
    first = game(1, conflict) + [tag("Alpha", "LOST")]
    second = game(2) + [tag(3, "WON")]
    assert await outcomes(power, first, second) in (["win"], ["unknown", "win"])


async def test_name_bindings_expire_at_game_boundary(power):
    first = game(1, NAMES) + [tag("Alpha", "WON")]
    second = game(1) + [tag("Alpha", "LOST")]
    assert await outcomes(power, first, second) == ["win", "unknown"]


@pytest.mark.parametrize("local", [1, 2])
async def test_numeric_player_entity_needs_no_name(power, local):
    assert await outcomes(power, game(local) + [tag(local + 1, "WON")]) == ["win"]
