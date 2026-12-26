"""Synthetic replay boundaries and fragment ownership."""
from app.game.replay_groups import duplicate_groups, fingerprint, game_build, is_start, split_games


def row(body, stream="GameState", method="DebugPrintPower"):
    return f"D 12:00:01.0000000 {stream}.{method}() - {body}\n"


def game(damage):
    return [
        row("CREATE_GAME"),
        row("GameEntity EntityID=1"),
        row("Player EntityID=2 PlayerID=1 GameAccountId=[hi=111 lo=222]"),
        row("BLOCK_START BlockType=ATTACK Entity=5 Target=6"),
        row(f"TAG_CHANGE Entity=6 tag=DAMAGE value={damage}"),
        row("BLOCK_END"),
        row("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE"),
    ]


def groups(*batches):
    return duplicate_groups([fingerprint(batch) for batch in batches])


def build(value):
    return row(f"BuildNumber={value}", method="DebugPrintGame")


def test_build_is_scoped_to_the_game_and_not_task_list_or_menu_records():
    first, second = game(1), game(2)
    lines = [build(100), first[0], build(123), build(123), row("BuildNumber=500"),
             row("BuildNumber=500", stream="PowerTaskList", method="DebugPrintGame"),
             *first[1:], build(999), *second, build(400)]
    assert [game_build(batch) for batch in split_games(lines)] == ["unknown", "123", "unknown"]
    assert game_build([]) == "unknown"
    assert game_build([*first[:-1], second[0], build(9), *second[1:]]) == "unknown"
    assert game_build([first[0], build(999999999), *first[1:]]) == "999999999"


def test_invalid_or_conflicting_build_cannot_be_repaired_by_a_valid_label():
    original = game(1)
    for value in ("", "0", "01", "-2", "+1", "１２", "123.4", "12 xyz", "1234567890", "2"):
        assert game_build([original[0], build(1), build(value), *original[1:]]) == "unknown"


def test_build_labels_neither_distinguish_copies_nor_link_empty_fragments():
    original = game(1)
    copies = [[original[0], build(value), *original[1:]] for value in (1, 2, "bad")]
    assert len(set(groups(original, *copies))) == 1
    assert len(set(groups(original, [build(1)], [build(2)], []))) == 4


def test_split_only_game_state_preserves_orphans_and_original_lines():
    orphan = row("BLOCK_END")
    first = ["\ufeff" + row("  CREATE_GAME  "), row("CREATE_GAME", method="DebugPrintOptions")]
    second = game(2)
    task = row("CREATE_GAME", stream="PowerTaskList")
    lines = ["not an event\n", orphan, *first, task, *second, task]
    assert list(split_games(iter(lines))) == [[orphan], first, second]
    assert is_start(first[0])
    assert not any(is_start(line) for line in (task, first[1], orphan, "CREATE_GAME"))
    assert list(split_games([task])) == []


def test_duplicate_streams_include_retimed_and_nested_slices_in_any_order():
    original = game(3)
    copy = [line.replace("12:00:01", "13:03:05").replace(" - ", " -    ").replace("\n", "\r\n")
            for line in original]
    fragments = [copy[:5], original[3:6], copy[-4:], original, copy, original[:]]
    for batches in (fragments, fragments[::-1]):
        assert len(set(groups(*batches))) == 1
    assert "GameAccountId" not in repr(fingerprint(original))


def test_shared_opening_and_tail_do_not_join_distinct_games():
    a, b = game(1), game(4)
    opening, tail = a[:4], a[-2:]
    first, head, last, second, head_copy, unique = groups(a, opening, tail, b, opening, b[:5])
    assert len({first, head, last, second}) == 4
    assert head == head_copy and second == unique


def test_order_methods_and_empty_input_are_not_duplicate_evidence():
    original = game(1)
    changed = [*original[:4], row("TAG_CHANGE Entity=6 tag=DAMAGE value=1", method="DebugPrintOptions"),
               *original[5:]]
    assert len(set(groups(original, original[::-1], changed, [], []))) == 5
    assert duplicate_groups([]) == []
