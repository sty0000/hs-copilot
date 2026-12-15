"""Screen public video metadata. Only fetch_public_metadata performs network I/O."""
from __future__ import annotations

import base64
import html
import math
import re
from collections import defaultdict, deque
from contextlib import closing
from dataclasses import asdict, dataclass
from functools import cached_property
from statistics import median
from time import sleep
from typing import Any, Iterable

import httpx
from hearthstone.deckstrings import parse_deckstring

from app.deck import decode_deckstring


QUERIES = (
    "炉石传说 传说 登顶 切片",
    "炉石传说 高分段 复盘 思路",
    "炉石传说 卡组 教学 细节",
    "炉石传说 逗鱼时刻 斩杀",
)
SEARCH_URL = "https://api.bilibili.com/x/web-interface/search/type"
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


def fetch_public_metadata(
    *, max_requests: int = MAX_REQUESTS, delay: float = MIN_DELAY,
    transport: httpx.BaseTransport | None = None,
) -> FetchResult:
    """Search anonymously. Every attempted request counts, with no retries or redirects."""
    validate_limits(max_requests, delay)
    videos = []
    made = skipped = 0
    query = page = http_status = code = None

    def finish(status: str, reason: str | None = None) -> FetchResult:
        return FetchResult(
            _unique(videos), requests_made=made, status=status, stop_reason=reason,
            skipped_records=skipped, last_query=query, last_page=page, http_status=http_status, api_code=code,
        )

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; hs-copilot/1.0; public metadata screener)",
        "Referer": "https://www.bilibili.com",
        "Accept": "application/json",
    }
    # Cover each topic once before requesting a second page for any topic.
    pages = deque((query, 1) for query in QUERIES)
    with httpx.Client(timeout=10.0, trust_env=False, follow_redirects=False, transport=transport) as client:
        while pages:
            if made >= max_requests:
                return finish("max_requests", "request budget reached")
            query, page = pages.popleft()
            if made:
                sleep(delay)
            made += 1
            http_status = code = None
            params = {"search_type": "video", "keyword": query, "page": page}
            # A self-contained request does not merge cookies from the client's cookie jar.
            request = httpx.Request("GET", SEARCH_URL, params=params, headers=headers)
            try:
                with closing(client.send(request, stream=True)) as response:
                    http_status = response.status_code
                    if http_status in (403, 412, 429):
                        return finish("risk_control", f"HTTP {http_status}")
                    if not response.is_success:
                        return finish("http_error", f"HTTP {http_status}")
                    # Check headers before reading any body, including on unexpected HTTP 200s.
                    mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if mime != "application/json" and not mime.endswith("+json"):
                        return finish("invalid_response", f"expected JSON, received {mime or 'unknown type'}")
                    response.read()
            except httpx.HTTPError as exc:
                return finish("network_error", type(exc).__name__)
            try:
                payload = response.json()
            except ValueError:
                return finish("invalid_response", "invalid JSON body")
            if not isinstance(payload, dict) or "code" not in payload:
                return finish("invalid_response", "missing response code")
            code = str(payload["code"])
            if code != "0":
                status = "risk_control" if code in RISK_CODES else "api_error"
                return finish(status, f"API code {code}")
            data = payload.get("data")
            try:
                rows = _search_rows(data)
            except ValueError:
                return finish("invalid_response", "missing search results")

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
    return finish("ok")


def screening_report(result: FetchResult) -> dict[str, Any]:
    summaries = rank_up_candidates(result.videos)
    tier1 = [up for up in summaries if up.tier1_count]
    tier2 = sorted(
        (up for up in summaries if up.tier2_count),
        key=lambda up: (-up.tier2_score, -up.tier2_count, up.mid),
    )

    def overview(up: UpCandidateSummary) -> dict[str, Any]:
        return {k: v for k, v in asdict(up).items() if k != "representative_videos"}

    return {
        **asdict(result),
        "video_count": len(result.videos),
        "up_count": len(summaries),
        "candidates": [asdict(up) for up in summaries],
        "tier1_top10": [overview(up) for up in tier1[:10]],
        "tier2_top5": [overview(up) for up in tier2[:5]],
    }
