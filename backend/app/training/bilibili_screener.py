"""Screen public video metadata. Only fetch_public_metadata performs network I/O."""
from __future__ import annotations

import base64
import hashlib
import html
import math
import re
import time
from collections import defaultdict, deque
from contextlib import closing
from dataclasses import asdict, dataclass
from functools import cached_property
from statistics import median
from time import sleep
from typing import Any, Iterable, Mapping
from urllib.parse import quote, urlencode, urlsplit

import httpx
from hearthstone.deckstrings import parse_deckstring

from app.deck import decode_deckstring


QUERIES = (
    "炉石传说 传说 登顶 切片",
    "炉石传说 高分段 复盘 思路",
    "炉石传说 卡组 教学 细节",
    "炉石传说 逗鱼时刻 斩杀",
)
HOME_URL = "https://www.bilibili.com"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SEARCH_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    "Referer": HOME_URL,
    "Origin": HOME_URL,
    "Accept": "application/json",
}
MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
MAX_REQUESTS = 20
MIN_DELAY = 2.0
RISK_CODES = {"-352", "-403", "-412", "-429", "-509", "403", "412", "429"}
EXCLUDED = ("酒馆战棋", "战棋", "鲍勃", "佣兵战纪", "开包", "竞技场")
PUZZLES = ("极限斩杀", "错斩", "伏笔", "残局")
HIGHLIGHTS = (*PUZZLES, "逗鱼时刻", "天天卡牌", "神抽", "集锦", "斩杀合集")
TEACHING = (
    "传说", "登顶", "月榜", "前百", "前10", "高分段", "思路", "复盘",
    "教学", "留牌", "细节", "对局", "构筑", "切片",
)
DECKSTRING = re.compile(r"AAE[A-Za-z0-9+/=]{20,}")


def extract_verified_deckstrings(text: str) -> tuple[str, ...]:
    """Return distinct decodable codes in first-seen order, without loading a card database."""
    verified = []
    for code in dict.fromkeys(DECKSTRING.findall(text)):
        if len(code) > 4096:
            continue
        try:
            base64.b64decode(code, validate=True)
            # DeckCodec expands counts into a list. Bound untrusted counts before expansion.
            cards, _, _, _ = parse_deckstring(code)
            if not 0 < sum(count for _, count in cards) <= 100:
                continue
            deck = decode_deckstring(code)
        except (ValueError, TypeError, EOFError, OverflowError):
            continue
        if len(deck.heroes) == 1 and deck.heroes[0] > 0 and all(card > 0 for card in deck.cards):
            verified.append(code)
    return tuple(verified)


@dataclass(frozen=True)
class VideoMeta:
    bvid: str
    mid: int
    author: str
    title: str
    description: str = ""
    duration_sec: int = 0
    play: int = 0
    pubdate: int = 0
    tag: str = ""

    @cached_property
    def verified_deckstrings(self) -> tuple[str, ...]:
        return extract_verified_deckstrings(f"{self.title}\n{self.description}")

    @property
    def signals(self) -> str:
        # The game's name alone is not evidence of Legend rank.
        text = f"{self.title}\n{self.description}\n{self.tag}"
        return re.sub(r"炉石\s*传说", "", text)


@dataclass(frozen=True)
class RepresentativeVideo:
    bvid: str
    title: str
    duration_sec: int
    play: int
    tier: str
    verified_deckstrings: tuple[str, ...]


@dataclass(frozen=True)
class UpCandidateSummary:
    mid: int
    author: str
    video_count: int
    tier1_count: int
    tier2_count: int
    filtered_bg_count: int
    verified_deckstring_hits: int
    median_duration_sec: float
    median_play: float
    tier1_score: int
    tier2_score: int
    representative_videos: tuple[RepresentativeVideo, ...]


def classify_video(video: VideoMeta) -> str:
    text = video.signals
    if any(word in text for word in EXCLUDED):
        return "filtered_bg"
    if any(word in text for word in HIGHLIGHTS):
        return "tier2_highlight"
    if any(word in text for word in TEACHING) or video.verified_deckstrings:
        return "tier1_teaching"
    return "other"


def _points(video: VideoMeta, tier: str) -> int:
    if tier == "tier1_teaching":
        return 3 + 2 * bool(video.verified_deckstrings) + int(180 <= video.duration_sec <= 1800)
    if tier == "tier2_highlight":
        text = video.signals
        return 3 + int(any(word in text for word in PUZZLES))
    return 0


def _unique(videos: Iterable[VideoMeta]) -> tuple[VideoMeta, ...]:
    # Repeated search hits must not count as additional uploads.
    seen = {}
    for video in videos:
        seen.setdefault(video.bvid, video)
    return tuple(seen.values())


def rank_up_candidates(videos: Iterable[VideoMeta]) -> list[UpCandidateSummary]:
    """Group unique uploads by MID. Medians include all observed uploads for that MID."""
    groups = defaultdict(list)
    for video in _unique(videos):
        groups[video.mid].append(video)

    summaries = []
    for mid, uploads in groups.items():
        counts = defaultdict(int)
        scores = defaultdict(int)
        hits = 0
        ranked = []
        for video in uploads:
            tier = classify_video(video)
            counts[tier] += 1
            points = _points(video, tier)
            if not points:
                continue
            hits += int(bool(video.verified_deckstrings))
            scores[tier] += points
            representative = RepresentativeVideo(
                video.bvid, video.title, video.duration_sec, video.play, tier, video.verified_deckstrings,
            )
            ranked.append((points, representative))
        ranked.sort(key=lambda item: (-item[0], -item[1].play, item[1].bvid))
        summaries.append(UpCandidateSummary(
            mid=mid, author=max(uploads, key=lambda v: v.pubdate).author, video_count=len(uploads),
            tier1_count=counts["tier1_teaching"], tier2_count=counts["tier2_highlight"],
            filtered_bg_count=counts["filtered_bg"], verified_deckstring_hits=hits,
            median_duration_sec=median(v.duration_sec for v in uploads),
            median_play=median(v.play for v in uploads),
            tier1_score=scores["tier1_teaching"], tier2_score=scores["tier2_highlight"],
            representative_videos=tuple(item[1] for item in ranked[:3]),
        ))
    return sorted(summaries, key=lambda up: (-up.tier1_score, -up.tier1_count, up.mid))


def _duration(value: Any) -> int:
    parts = str(value or 0).split(":")
    if len(parts) > 3 or not all(p.isdecimal() for p in parts):
        raise ValueError("invalid duration")
    seconds = int(parts[0])
    for part in parts[1:]:
        if int(part) >= 60:
            raise ValueError("invalid duration")
        seconds = seconds * 60 + int(part)
    return seconds


def _text(value: Any) -> str:
    # Bilibili search highlights keyword matches in HTML.
    return html.unescape(re.sub(r"<[^>]*>", "", str(value or ""))).strip()


def video_from_record(row: dict[str, Any]) -> VideoMeta:
    bvid = str(row.get("bvid") or "").strip()
    mid = int(row.get("mid") or 0)
    title = _text(row.get("title"))
    if not bvid or mid <= 0 or not title:
        raise ValueError("video requires bvid, mid and title")
    tags = row.get("tag", "")
    return VideoMeta(
        bvid=bvid, mid=mid, author=_text(row.get("author")), title=title,
        description=_text(row.get("description") or row.get("desc")),
        duration_sec=_duration(row.get("duration_sec", row.get("duration"))),
        play=int(row.get("play") or 0), pubdate=int(row.get("pubdate") or 0),
        tag=_text(",".join(tags) if isinstance(tags, list) else tags),
    )


def _search_rows(data: Any) -> list:
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise ValueError("expected a data.result array")
    return data["result"]


@dataclass(frozen=True)
class FetchResult:
    videos: tuple[VideoMeta, ...]
    requests_made: int = 0
    status: str = "offline"
    stop_reason: str | None = None
    skipped_records: int = 0
    last_query: str | None = None
    last_page: int | None = None
    http_status: int | None = None
    api_code: str | None = None
    last_stage: str | None = None


def offline_metadata(payload: Any) -> FetchResult:
    """Replay raw records or a previous report. Always recalculate tiers and deck hits."""
    if isinstance(payload, dict):
        payload = payload["videos"] if "videos" in payload else _search_rows(payload.get("data"))
    if not isinstance(payload, list):
        raise ValueError("expected an array of video metadata")
    videos = []
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("expected a video object")
        try:
            videos.append(video_from_record(row))
        except (TypeError, OverflowError) as exc:
            raise ValueError("invalid video metadata") from exc
    return FetchResult(_unique(videos))


def validate_limits(max_requests: int, delay: float) -> None:
    if type(max_requests) is not int or not 1 <= max_requests <= MAX_REQUESTS:
        raise ValueError(f"max_requests must be between 1 and {MAX_REQUESTS}")
    if not math.isfinite(delay) or delay < MIN_DELAY:
        raise ValueError(f"delay must be at least {MIN_DELAY} seconds and finite")


def _encode_query(params: Mapping[str, str | int]) -> str:
    # WBI signs percent-encoded spaces (%20). Use the same bytes on the wire.
    return urlencode(params, quote_via=quote)


def sign_wbi_params(
    params: Mapping[str, Any], img_key: str, sub_key: str, *, wts: int | None = None,
) -> dict[str, str | int]:
    """Return a fresh canonical set of search parameters with a WBI digest."""
    if len(img_key) != 32 or len(sub_key) != 32:
        raise ValueError("expected two 32-character WBI keys")
    raw = img_key + sub_key
    mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB[:32])
    values: dict[str, str | int] = {
        k: re.sub(r"[!'()*]", "", str(v)) for k, v in params.items() if k not in ("w_rid", "wts")
    }
    values["wts"] = int(time.time()) if wts is None else wts
    signed = dict(sorted(values.items()))
    message = _encode_query(signed) + mixin_key
    signed["w_rid"] = hashlib.md5(message.encode("utf-8"), usedforsecurity=False).hexdigest()
    return signed


class _StopFetch(Exception):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status


def _image_key(url: Any) -> str:
    try:
        path = urlsplit(url).path if isinstance(url, str) else ""
    except ValueError:
        path = ""
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", stem):
        raise _StopFetch("invalid_response", "missing or invalid nav wbi_img key")
    return stem


class _PublicSearch:
    """One anonymous session. All requests, including initialization, share a budget."""

    def __init__(self, client: httpx.Client, max_requests: int, delay: float):
        self.client = client
        self.max_requests = max_requests
        self.delay = delay
        self.cookies = httpx.Cookies()
        self.requests_made = 0
        self.last_stage = self.last_query = self.last_page = None
        self.http_status = self.api_code = None

    def initialize(self) -> None:
        visitor = self.get("spi").get("b_3")
        if not visitor:
            visitor = self.get("homepage").get("b_3")
        if not isinstance(visitor, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", visitor):
            raise _StopFetch("invalid_response", "missing or invalid visitor cookie")
        self.cookies.set("buvid3", visitor, domain=".bilibili.com")

        images = self.get("nav").get("wbi_img")
        if not isinstance(images, dict):
            raise _StopFetch("invalid_response", "missing nav wbi_img")
        self.img_key = _image_key(images.get("img_url"))
        self.sub_key = _image_key(images.get("sub_url"))

    def get(self, stage: str, *, query: str | None = None, page: int | None = None) -> dict[str, Any]:
        if self.requests_made >= self.max_requests:
            raise _StopFetch("max_requests", "request budget reached")
        if self.requests_made:
            sleep(self.delay)
        url = {"spi": SPI_URL, "homepage": HOME_URL, "nav": NAV_URL, "search": SEARCH_URL}[stage]
        if stage == "search":
            params = {"search_type": "video", "keyword": query, "page": page}
            signed = sign_wbi_params(params, self.img_key, self.sub_key)
            url += "?" + _encode_query(signed)

        # Construct requests explicitly: never replay unrelated Set-Cookie values from the client jar.
        request = httpx.Request("GET", url, headers=HEADERS, cookies=self.cookies)
        self.requests_made += 1
        self.last_stage, self.last_query, self.last_page = stage, query, page
        self.http_status = self.api_code = None
        with closing(self.client.send(request, stream=True)) as response:
            self.http_status = response.status_code
            if self.http_status in (403, 412, 429):
                raise _StopFetch("risk_control", f"HTTP {self.http_status}")
            if not response.is_success:
                raise _StopFetch("http_error", f"HTTP {self.http_status}")
            if stage == "homepage":
                # This one optional fallback consumes only response headers, never HTML.
                cookie = next((c.value for c in response.cookies.jar if c.name == "buvid3"), None)
                return {"b_3": cookie}
            mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if mime != "application/json" and not mime.endswith("+json"):
                raise _StopFetch("invalid_response", f"expected JSON, received {mime or 'unknown type'}")
            response.read()
            try:
                payload = response.json()
            except ValueError as exc:
                raise _StopFetch("invalid_response", "invalid JSON body") from exc

        if not isinstance(payload, dict) or "code" not in payload:
            raise _StopFetch("invalid_response", "missing response code")
        if not re.fullmatch(r"-?[0-9]+", str(payload["code"])):
            raise _StopFetch("invalid_response", "invalid response code")
        self.api_code = str(payload["code"])
        if self.api_code != "0" and not (stage == "nav" and self.api_code == "-101"):
            status = "risk_control" if self.api_code in RISK_CODES else "api_error"
            raise _StopFetch(status, f"API code {self.api_code}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise _StopFetch("invalid_response", f"missing {stage} data")
        return data


def fetch_public_metadata(
    *, max_requests: int = MAX_REQUESTS, delay: float = MIN_DELAY,
    transport: httpx.BaseTransport | None = None,
) -> FetchResult:
    """Search anonymously. Every attempted request counts, with no retries or redirects."""
    validate_limits(max_requests, delay)
    videos = []
    skipped = 0
    status, reason = "ok", None
    pages = deque((query, 1) for query in QUERIES)
    with httpx.Client(timeout=10.0, trust_env=False, follow_redirects=False, transport=transport) as client:
        session = _PublicSearch(client, max_requests, delay)
        try:
            session.initialize()
            while pages:
                query, page = pages.popleft()
                data = session.get("search", query=query, page=page)
                try:
                    rows = _search_rows(data)
                except ValueError as exc:
                    raise _StopFetch("invalid_response", "missing search results") from exc
                for row in rows:
                    if not isinstance(row, dict):
                        skipped += 1
                        continue
                    try:
                        videos.append(video_from_record(row))
                    except (ValueError, TypeError, OverflowError):
                        skipped += 1
                if page == 1 and rows and data.get("numPages") not in (0, 1, "0", "1"):
                    pages.append((query, 2))
        except _StopFetch as exc:
            status, reason = exc.status, str(exc)
        except httpx.HTTPError as exc:
            status, reason = "network_error", type(exc).__name__

    return FetchResult(
        _unique(videos), requests_made=session.requests_made, status=status, stop_reason=reason,
        skipped_records=skipped, last_query=session.last_query, last_page=session.last_page,
        http_status=session.http_status, api_code=session.api_code, last_stage=session.last_stage,
    )


def screening_report(result: FetchResult) -> dict[str, Any]:
    summaries = rank_up_candidates(result.videos)
    tier1 = [up for up in summaries if up.tier1_count]
    tier2 = sorted(
        (up for up in summaries if up.tier2_count),
        key=lambda up: (-up.tier2_score, -up.tier2_count, up.mid),
    )

    def overview(up: UpCandidateSummary, tier: str) -> dict[str, Any]:
        # A mixed creator's overall top three may all belong to the other tier.
        best = min(
            (v for v in result.videos if v.mid == up.mid and classify_video(v) == tier),
            key=lambda v: (-_points(v, tier), -v.play, v.bvid),
        )
        row = {k: v for k, v in asdict(up).items() if k != "representative_videos"}
        row["representative_video"] = {"bvid": best.bvid, "title": best.title}
        return row

    return {
        **asdict(result),
        "video_count": len(result.videos),
        "up_count": len(summaries),
        "candidates": [asdict(up) for up in summaries],
        "tier1_top10": [overview(up, "tier1_teaching") for up in tier1[:10]],
        "tier2_top5": [overview(up, "tier2_highlight") for up in tier2[:5]],
    }
