"""Measure live projection scope at option boundaries without running analysis."""
from collections import Counter

from hslog import tokens

from .engine import StreamingStateAdapter, can_act
from .powerlog import LOG_RECORD
from .replay_groups import is_end


def _status(adapter: StreamingStateAdapter) -> str:
    # action_player also rejects unknown perspective, parse errors and game over.
    if adapter.action_player != "me" or not can_act(adapter.state):
        return "ineligible"
    state = adapter.state.copy()
    if adapter.counters.secrets:
        state.secrets = ["unknown"] * len(adapter.counters.secrets)
    projected = adapter.live_evidence.project(adapter, state)
    return projected.live_evidence["status"]


def option_counts(lines: list[str]) -> Counter[str]:
    """Count one status per GameState options batch, never per source or target."""
    adapter = StreamingStateAdapter()
    counts: Counter[str] = Counter()
    pending = False
    for line in lines:
        if tokens.SPECTATOR_MODE_TOKEN in line[:48]:
            if pending:
                counts[_status(adapter)] += 1
            adapter.consume_power_line(line)
            pending = False
            continue
        if adapter._spectating:
            continue
        record = LOG_RECORD.match(line.lstrip("\ufeff"))
        if not record or record["stream"] != "GameState":
            continue
        options = record["method"] == "DebugPrintOptions"
        start = options and record["body"].startswith("id=")
        if pending and (start or not options):
            # The next event can change the board or revoke the previous options.
            counts[_status(adapter)] += 1
            pending = False
        if is_end(record):
            break
        adapter.consume_power_line(line)
        if start:
            pending = True
    if pending:
        counts[_status(adapter)] += 1
    return counts
