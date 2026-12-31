from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from hearthstone.deckstrings import parse_deckstring

from app.deck.preview import version_key
from app.game.mechanics import AZALINA_CARD_ID, AZALINA_DBF_ID


MODE_RANKED = "ranked"
MODE_ARENA = "arena"
MODE_UNDERGROUND = "underground"
MODE_PACK_OPENING = "pack_opening"
MODE_UNKNOWN = "unknown"

_PREFIX = re.compile(r"^[DIEW]\s+([\d:.]+)\s+")
_CLOCK = re.compile(r"((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(?:\.(\d{1,9}))?")


def log_clock(line: str) -> str | None:
    """Compare same-day log clocks without rounding fractional seconds."""
    prefix = _PREFIX.match(line.lstrip("\ufeff").strip())
    stamp = _CLOCK.fullmatch(prefix[1]) if prefix else None
    return stamp[1] + (stamp[2] or "").ljust(9, "0") if stamp else None


@dataclass(slots=True)
class DeckLogState:
    ranked_deck_id: str | None = None
    deck_name: str | None = None
    card_ids: list[str] = field(default_factory=list)
    complete: bool = True
    dbf_ids: list[int] = field(default_factory=list)
    listing_open: bool = False
    expected_size: int | None = None
    deck_format: str | None = None
    sideboard_dbfs: list[tuple[int, int]] = field(default_factory=list)
    sideboard_cards: dict[int, str] = field(default_factory=dict)


@dataclass(slots=True)
class ArenaLogState:
    mode: str = MODE_UNKNOWN
    draft_status: str = "idle"
    wins: int = 0
    losses: int = 0
    redraft_available: bool = False
    first_pick_legendary_pack: bool = False
    picks: list[str] = field(default_factory=list)


class DecksLogParser:
    """只读解析 Decks.log 中活动的构筑卡组标识与牌表。"""

    QUEUE_HEADER = "Finding Game With Deck:"

    def __init__(self) -> None:
        self.state = DeckLogState()
        self._deck_line = 0
        self._bare_queue = False
        self._bare_id: str | None = None
        self.version: str | None = None
        self.queue_clock: str | None = None

    @property
    def reading_queue(self) -> bool:
        return self._deck_line != 0

    @property
    def pending_compact_queue(self) -> bool:
        return self.reading_queue and self._bare_queue

    @classmethod
    def body(cls, line: str) -> str:
        text = line.lstrip("\ufeff").strip()
        # A damaged native header still supersedes the previous selection.
        # Recognize it in both passes without treating the bad token as a clock.
        if text.endswith(cls.QUEUE_HEADER) and re.fullmatch(r"[DIEW]\s+(?:\S+\s+)?", text[:-len(cls.QUEUE_HEADER)]):
            return cls.QUEUE_HEADER
        return _PREFIX.sub("", text)

    def parse(self, line: str) -> DeckLogState:
        text = line.lstrip("\ufeff").strip()
        if not text:
            return self.state
        # Only the queue-selection block belongs to the active player. Ignore
        # collection listings, editor previews, and their neighbouring codes.
        body = self.body(line)
        if body == self.QUEUE_HEADER:
            self.state = DeckLogState(complete=False)
            self.version = None
            self.queue_clock = log_clock(line)
            self._bare_queue = text == self.QUEUE_HEADER
            self._bare_id = None
            self._deck_line = 1
            return self.state
        if self._deck_line:
            step, self._deck_line = self._deck_line, 0
            # A version needs timed endpoints and no conflicting intermediate
            # stamps. Once invalid, only a new header can start a fresh clock.
            if re.match(r"[DIEW]\s+", text):
                self._bare_queue = False
                stamp = log_clock(line)
                self.queue_clock = stamp if stamp and self.queue_clock and stamp >= self.queue_clock else None
            elif step == 3:
                self.queue_clock = None
            if not self.queue_clock and not self._bare_queue:
                # Consume the rejected block without interpreting its title
                # or remaining lines as a separate compact selection.
                self._deck_line = step + 1 if step < 3 else 0
                self.state.ranked_deck_id = None
                return self.state
            if step == 1:
                self._deck_line = 2  # skip the user-supplied deck name
            elif step == 2 and (deck_id := re.fullmatch(r"(?:#\s*)?Deck ID:\s*(\d+)", body)):
                # A bare header is only a compact replay if the code is bare too.
                if self._bare_queue:
                    self._bare_id = deck_id[1]
                else:
                    self.state.ranked_deck_id = deck_id[1]
                self._deck_line = 3
            elif step == 3 and re.fullmatch(r"AA[A-Za-z0-9+/]{4,1024}={0,2}", body):
                try:
                    cards, heroes, fmt, sideboards = parse_deckstring(body)
                except (TypeError, ValueError, EOFError, OverflowError):
                    return self.state
                total_cards = sum(n for _, n in cards)
                valid_size = total_cards in {30, 40} or (
                    total_cards == 20 and any(dbf == AZALINA_DBF_ID for dbf, _ in cards)
                )
                if (len(heroes) == 1 and valid_size
                        and all(0 < dbf < 2**31 and n > 0 for dbf, n in cards)):
                    if self._bare_queue:
                        self.state.ranked_deck_id = self._bare_id
                    self.state.dbf_ids = [dbf for dbf, n in cards for _ in range(n)]
                    self.state.expected_size = len(self.state.dbf_ids)
                    self.state.deck_format = {1: "wild", 2: "standard", 3: "classic", 4: "twist"}.get(int(fmt))
                    valid_sideboards = [
                        (owner, dbf, n) for dbf, n, owner in sideboards
                        if 0 < dbf < 2**31 and 0 < owner < 2**31 and 1 <= n <= 2
                    ]
                    if sum(n for _, _, n in valid_sideboards) <= 16:
                        self.state.sideboard_dbfs = [
                            (owner, dbf) for owner, dbf, n in valid_sideboards for _ in range(n)
                        ]
                    else:
                        self.state.sideboard_dbfs = []
                    try:
                        self.version = version_key(body)
                    except ValueError:
                        # Live counts also support codes outside the saved library's formats.
                        self.version = None
            return self.state
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            data = None
        if isinstance(data, dict):
            deck_id = data.get("deckId", data.get("deck_id", data.get("selectedDeckId")))
            cards = data.get("cards", data.get("cardIds"))
            if deck_id is not None:
                # A fresh selection can reuse the previous ID, including when
                # the player queues the same deck twice in a row.
                if str(deck_id) != self.state.ranked_deck_id or isinstance(cards, list):
                    self.state = DeckLogState(ranked_deck_id=str(deck_id), complete=False, listing_open=True)
            if data.get("name") or data.get("deckName"):
                self.state.deck_name = str(data.get("name", data.get("deckName")))
            if isinstance(cards, list):
                ids = []
                for item in cards:
                    cid = item.get("id", item.get("cardId")) if isinstance(item, dict) else item
                    count = item.get("count", 1) if isinstance(item, dict) else 1
                    if not cid or type(count) is not int or not 1 <= count <= 100 or len(ids) + count > 100:
                        ids.clear()
                        break
                    ids.extend([str(cid)] * count)
                self.state.dbf_ids = []
                self.state.listing_open = False
                self.state.card_ids = ids
                self.state.expected_size = (
                    len(ids) if len(ids) in (30, 40) or (len(ids) == 20 and AZALINA_CARD_ID in ids) else None
                )
                self.state.complete = bool(ids)
            return self.state
        match = re.search(r"(?:selected|active|current)[_ ]?deck(?:id)?\s*[=:]\s*[\"']?([\w-]+)", text, re.I)
        if match:
            self.state = DeckLogState(ranked_deck_id=match.group(1), complete=False, listing_open=True)
            sizes = re.findall(r"\bDeckSize\s*[=:]\s*(\S*)", body, re.I)
            if sizes:
                if len(sizes) != 1 or sizes[0] not in {"20", "30", "40"}:
                    self.state.listing_open = False
                else:
                    self.state.expected_size = int(sizes[0])
        # Poll boundaries (including idle polls) never finish a text listing.
        # A 30-card prefix is indistinguishable from a truncated 40-card deck.
        if not self.state.listing_open:
            return self.state
        expected = self.state.expected_size
        if body == "EndDeck":
            self.state.listing_open = False
            size = len(self.state.card_ids)
            valid_size = size in {30, 40} or (size == 20 and AZALINA_CARD_ID in self.state.card_ids)
            self.state.complete = valid_size and expected in (None, size)
        elif tokens := re.findall(r"\bCardID=(\S*)", body):
            valid_row = len(tokens) == 1 and re.fullmatch(r"[A-Za-z0-9_]+", tokens[0])
            if not valid_row or len(self.state.card_ids) >= (expected or 40):
                self.state.listing_open = self.state.complete = False
            else:
                self.state.card_ids.append(tokens[0])
                size = len(self.state.card_ids)
                valid_expected = expected in {30, 40} or (expected == 20 and AZALINA_CARD_ID in self.state.card_ids)
                self.state.complete = valid_expected and size == expected
        return self.state


class ArenaLogParser:
    """解析两类竞技场模式、选牌、传说首抓及败局重选状态。"""

    def __init__(self) -> None:
        self.state = ArenaLogState()

    def parse(self, line: str) -> ArenaLogState:
        text = line.strip()
        lower = text.lower()
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            data = None
        if isinstance(data, dict):
            lower += " " + " ".join(str(value) for value in data.values() if isinstance(value, (str, int)))
            event = str(data.get("event", data.get("type", ""))).lower()
            if event:
                lower += " " + event
            mode = str(data.get("mode", "")).lower()
            if mode in {"arena", "the arena", "普通竞技场"}:
                self.state.mode = MODE_ARENA
            elif mode in {"underground", "the underground", "地下竞技场"}:
                self.state.mode = MODE_UNDERGROUND
            for key, attr in (("wins", "wins"), ("losses", "losses")):
                if key in data:
                    setattr(self.state, attr, max(0, int(data[key])))
            if isinstance(data.get("cards"), list):
                self.state.picks = [str(card.get("id", card.get("cardId", ""))) if isinstance(card, dict) else str(card) for card in data["cards"]]
        if "the underground" in lower or "underground" in lower or "地下竞技场" in text:
            self.state.mode = MODE_UNDERGROUND
        elif "the arena" in lower or "arena" in lower or "普通竞技场" in text or "竞技场" in text:
            self.state.mode = MODE_ARENA
        if any(token in lower for token in ("draft_start", "draft start", "drafting", "pick_offer", "pick offer", "开始选牌")):
            self.state.draft_status = "drafting"
        elif any(token in lower for token in ("draft_complete", "draft complete", "deck complete", "选牌完成")):
            self.state.draft_status = "complete"
            if self.state.redraft_available and self.state.mode == MODE_UNKNOWN:
                self.state.mode = MODE_UNKNOWN
        if any(token in lower for token in ("legendary pack", "legendary_pack", "首抓传说", "传说包")):
            self.state.first_pick_legendary_pack = True
            self.state.draft_status = "drafting"
        if any(token in lower for token in ("redraft", "re-draft", "败局重选", "重选")):
            self.state.redraft_available = True
            self.state.draft_status = "redraft"
        if isinstance(data, dict) and data.get("redraft") is not None:
            self.state.redraft_available = bool(data["redraft"])
            if self.state.redraft_available:
                self.state.draft_status = "redraft"
        if "win" in lower or "胜场" in text:
            match = re.search(r"(?:wins?|胜场)\s*[=:]?\s*(\d+)", lower)
            if match:
                self.state.wins = int(match.group(1))
            elif isinstance(data, dict) and "wins" not in data:
                self.state.wins = max(self.state.wins, 1)
        if "loss" in lower or "败场" in text or "败局" in text:
            match = re.search(r"(?:loss(?:es)?|败场)\s*[=:]?\s*(\d+)", lower)
            if match:
                self.state.losses = int(match.group(1))
            elif isinstance(data, dict) and "losses" not in data:
                self.state.losses = max(self.state.losses, 1)
        pick = re.search(r"(?:picked|pick|cardid|card_id)\s*[=: ]\s*[\"']?([A-Z0-9_]+)", text, re.I)
        if pick and self.state.draft_status in {"drafting", "redraft"}:
            self.state.picks.append(pick.group(1))
        return self.state


@dataclass(slots=True)
class LogModeState:
    mode: str = MODE_UNKNOWN
    decks: DeckLogState = field(default_factory=DeckLogState)
    arena: ArenaLogState = field(default_factory=ArenaLogState)


class LogModeAdapter:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.decks = DecksLogParser()
        self.arena = ArenaLogParser()
        self.state = LogModeState()

    def reset_deck(self) -> None:
        self.decks = DecksLogParser()
        self.state.decks = self.decks.state
        if self.state.mode == MODE_RANKED:
            self.state.mode = MODE_UNKNOWN

    def adopt_queue(self, parser: DecksLogParser) -> None:
        """Resume a selection, including a header whose code is still pending."""
        self.decks = parser
        self.state.decks = parser.state
        self._update_mode(True)

    def apply(self, log_name: str, line: str) -> LogModeState:
        if log_name.lower() == "decks.log":
            self.state.decks = self.decks.parse(line)
        elif log_name.lower() == "arena.log":
            self.state.arena = self.arena.parse(line)
        elif log_name.lower() == "loadingscreen.log":
            scene = line.strip().lower()
            if "packopening" in scene:
                self.state.mode = MODE_PACK_OPENING
            elif any(token in scene for token in ("hub", "gameplay", "draft", "collectionmanager")):
                if "draft" in scene:
                    self.state.mode = self.state.arena.mode if self.state.arena.mode != MODE_UNKNOWN else MODE_UNKNOWN
                elif "gameplay" in scene:
                    self.state.mode = MODE_UNKNOWN
                elif self.state.decks.ranked_deck_id:
                    self.state.mode = MODE_RANKED
                else:
                    self.state.mode = MODE_UNKNOWN
        self._update_mode(log_name.lower() == "decks.log")
        return self.state

    def _update_mode(self, deck_changed: bool) -> None:
        if self.state.arena.mode != MODE_UNKNOWN and self.state.arena.draft_status in {"drafting", "redraft", "complete"}:
            self.state.mode = self.state.arena.mode
        elif deck_changed and self.state.decks.ranked_deck_id:
            self.state.mode = MODE_RANKED
