"""Synthetic GameState batches for the offline live-scope diagnostic."""

from app.game.replay_options import option_counts
from test_live_logs import record
from test_live_projection import options, scene


def test_count_only_completed_batches_before_board_changes_and_at_eof():
    lines = scene() + options(target=None) + [record("TAG_CHANGE Entity=6 tag=COST value=3")] + options()
    assert option_counts(lines) == {"verified_scope": 1, "awaiting_options": 1, "unsupported_state": 1}


def test_hidden_identities_and_duplicate_streams_do_not_change_aggregates():
    lines = scene(hidden="SYNTHETIC_PRIVATE")
    lines.insert(-1, record("id=23", "DebugPrintOptions").replace("GameState.", "PowerTaskList."))
    original = lines.copy()
    assert option_counts(lines) == option_counts(scene()) == {"verified_scope": 1}
    assert lines == original


def test_missing_perspective_and_terminal_or_nonacting_states_are_ineligible():
    assert option_counts([]) == {}
    assert option_counts(options()) == {"ineligible": 1}
    assert option_counts(scene()[:-3]) == {}
    assert option_counts(scene() + [record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")]
                         + options()) == {"verified_scope": 1}
    for change in ["Entity=3 tag=CURRENT_PLAYER value=0", "Entity=4 tag=DAMAGE value=30"]:
        assert option_counts(scene() + [record("TAG_CHANGE " + change)] + options()) == {
            "verified_scope": 1, "ineligible": 1,
        }


def test_conflicting_controllers_invalidate_the_batch_without_tainting_later_calls():
    damaged = scene() + [record("option 2 type=POWER mainEntity=7", "DebugPrintOptions")]
    assert option_counts(damaged) == {"ineligible": 1}
    assert option_counts(scene(build=None)) == {"unverified_build": 1}
    assert option_counts(scene()) == {"verified_scope": 1}
