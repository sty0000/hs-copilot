"""Synthetic constructed deckstrings and an isolated public catalog."""
import base64

import pytest
from hearthstone import deckstrings
from hearthstone.enums import FormatType

from app.deck import DeckCodec
from app.deck.preview import preview_deck, version_key
from app.knowledge import KnowledgeStore


PAIRS = [(dbf, 2) for dbf in range(1, 16)]


def make_code(cards=PAIRS, hero=42, fmt=FormatType.FT_STANDARD, sideboard=()):
    return deckstrings.write_deckstring(cards, [hero], fmt, list(sideboard))


@pytest.fixture
def catalog():
    store = KnowledgeStore(":memory:")
    try:
        store.import_cards([
            {"dbfId": 1, "id": "FREE", "name": "零费", "cost": 0, "text": "not in preview"},
            {"dbfId": 2, "id": "A", "name": "Uncertain A", "cost": 1},
            {"dbfId": 2, "id": "B", "name": "Uncertain B", "cost": 2},
            {"dbfId": 50, "id": "EXTRA", "name": "备牌", "cost": 3},
        ])
        yield store
    finally:
        store.connection.close()


def test_main_counts_by_copy_and_sideboard_by_owner_are_separate(catalog):
    before = catalog.connection.total_changes
    result = preview_deck(make_code(sideboard=[(50, 1, 1), (50, 2, 3), (51, 1, 3)]), catalog)
    assert catalog.connection.total_changes == before
    assert (result["format"], result["hero_dbf_id"], result["size"]) == ("standard", 42, 30)
    assert (result["mapped"], result["ambiguous"], result["missing"]) == (2, 2, 26)
    assert result["cards"][0] == {
        "dbf_id": 1, "count": 2, "status": "mapped", "owner_dbf_id": None, "cost": 0, "name": "零费",
    }
    for item, status in zip(result["cards"][1:3], ["ambiguous", "missing"]):
        assert item["status"] == status and item["name"] is None and item["cost"] is None
    assert [(r["owner_dbf_id"], r["dbf_id"], r["count"], r["name"]) for r in result["sideboard"]] == [
        (1, 50, 1, "备牌"), (3, 50, 2, "备牌"), (3, 51, 1, None),
    ]


def test_flat_duplicate_encoding_and_legacy_wild_without_sideboard_flag(catalog):
    code = DeckCodec.encode(list(range(1, 21)) * 2, [42], "wild")
    old = base64.b64encode(base64.b64decode(code)[:-1]).decode("ascii")
    result = preview_deck(old, catalog)
    assert result == preview_deck(code, catalog)
    assert version_key(old) == version_key(make_code([(dbf, 2) for dbf in range(1, 21)], fmt=FormatType.FT_WILD))
    assert result["format"] == "wild" and result["size"] == 40 and not result["sideboard"]
    assert len(result["cards"]) == 20 and all(row["count"] == 2 for row in result["cards"])


def test_version_key_distinguishes_format_hero_card_copies_and_sideboard_owner():
    codes = [make_code(), make_code(fmt=FormatType.FT_WILD), make_code(hero=43),
             make_code([*PAIRS[:-1], (15, 1), (16, 1)]), make_code(sideboard=[(99, 1, 1)]),
             make_code(sideboard=[(99, 1, 2)]), make_code(sideboard=[(99, 2, 1)])]
    assert len({version_key(code) for code in codes}) == len(codes)


def test_existing_wild_example_without_generating_the_input(catalog):
    # Same static public example used by test_bilibili_screener.
    result = preview_deck("AAEBAf0EAA9NccAB/AG7AosDlQO/A6sEtATmBPsElgXsB/MIAAA=", catalog)
    assert (result["hero_dbf_id"], result["format"], result["size"]) == (637, "wild", 30)
    assert len(result["cards"]) == 15 and all(row["count"] == 2 for row in result["cards"])


@pytest.mark.parametrize("bad", [
    None, "", "A" * 1025, "PRIVATE_NOTE", make_code() + "\n", make_code() * 2,
    make_code(fmt=FormatType.FT_CLASSIC), make_code(hero=0), make_code(hero=2**31),
    make_code(PAIRS[:-1]), make_code([*PAIRS[:-1], (0, 2)]), make_code([*PAIRS[:-1], (2**31, 2)]),
    make_code([*PAIRS[:-1], (1, 2)]), make_code([*PAIRS, (17, 0)]),
    make_code([(1, 2**256)]), make_code(sideboard=[(60, 1, 99)]),
    make_code(sideboard=[(0, 1, 1)]), make_code(sideboard=[(60, 0, 1)]),
    make_code(sideboard=[(60, 2, 1), (60, 1, 1)]),
])
def test_invalid_codes_fail_before_catalog_access_and_never_echo_input(bad):
    with pytest.raises(ValueError) as exc:
        preview_deck(bad, None)
    assert "PRIVATE_NOTE" not in str(exc.value) and not exc.value.__cause__


def test_rejects_truncated_varints_multiple_heroes_and_ignored_trailing_bytes():
    raw = base64.b64decode(make_code())
    assert raw[3:5] == bytes([1, 42])
    for damaged in (
        raw[:3] + bytes([0]) + raw[5:], raw[:3] + bytes([2, 42, 43]) + raw[5:],
        raw[:-2], raw[:-1] + b"\x01\x80", raw + b"\0", raw[:-1] + b"\x02", raw * 2,
    ):
        with pytest.raises(ValueError):
            preview_deck(base64.b64encode(damaged).decode("ascii"), None)
