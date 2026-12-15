from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, asdict

import httpx
import pytest

from app.deck import DeckCodec, decode_deckstring
from app.training import bilibili_screener as screen
from scripts import screen_bilibili_ups as cli


# A 30-card Wild deck, 15 pairs of DBF IDs with Jaina (637).
DECK = "AAEBAf0EAA9NccAB/AG7AosDlQO/A6sEtATmBPsElgXsB/MIAAA="
ROW = {
    "mid": 42, "author": "示例作者", "bvid": "BVsample",
    "title": "炉石<em class=\"keyword\">传说</em> 月榜 &amp; 复盘",
    "description": DECK, "duration": "10:05", "play": 4000, "pubdate": 123, "tag": "构筑,卡组",
}


@pytest.fixture(autouse=True)
def no_network_or_wait(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("real HTTP transport is forbidden in screener tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    delays = []
    monkeypatch.setattr(screen, "sleep", delays.append)
    return delays


def video(title, bvid="BV1", *, mid=1, duration=600, play=100, desc="", tag=""):
    return screen.VideoMeta(bvid, mid, f"UP{mid}", title, desc, duration, play, 123, tag)


def test_real_deckstring_decode_and_bad_candidates():
    deck = decode_deckstring(DECK)
    assert deck.heroes == [637] and len(deck.cards) == 30
    assert DeckCodec.validate(deck.cards, deck.heroes) == []
    bad = ["AAE" + "A" * 29, "AAE" + "/" * 25, DECK[:-8], DECK + "===", "AAE" + "x" * 5000]
    for fake in bad:
        assert not video(fake).verified_deckstrings
    clip = video(f"炉石传说 {DECK}", desc=f"{DECK} {bad[0]}")
    assert clip.verified_deckstrings == (DECK,)
    assert screen.classify_video(clip) == "tier1_teaching"
    assert video("卡组", desc=DECK).verified_deckstrings == (DECK,)
    assert not video("炉石传说", tag=DECK).verified_deckstrings
    with pytest.raises(FrozenInstanceError):
        clip.title = "modified"


@pytest.mark.parametrize("word", ["酒馆战棋", "战棋", "鲍勃", "佣兵战纪", "开包", "竞技场"])
def test_exclusions_override_every_positive_signal(word):
    clip = video("传说复盘 极限斩杀", desc=DECK, tag=word)
    assert screen.classify_video(clip) == "filtered_bg"
    up, = screen.rank_up_candidates([clip])
    assert up.video_count == up.filtered_bg_count == 1
    assert up.tier1_count == up.tier2_count == up.verified_deckstring_hits == 0
    assert up.tier1_score == up.tier2_score == 0 and up.representative_videos == ()


@pytest.mark.parametrize(("title", "expected"), [
    ("炉石传说", "other"),
    ("炉石 传说 新卡预览", "other"),
    ("炉石传说 逗鱼时刻 教学", "tier2_highlight"),
    ("天天卡牌 | 斩杀集锦", "tier2_highlight"),
    ("对局中错斩和伏笔", "tier2_highlight"),
    ("神抽翻盘集锦", "tier2_highlight"),
    ("炉石传说 高分段传说复盘", "tier1_teaching"),
    ("月榜前10留牌思路", "tier1_teaching"),
    ("直播切片", "tier1_teaching"),
])
def test_tiers(title, expected):
    assert screen.classify_video(video(title)) == expected


def test_unique_videos_medians_independent_scores_and_top_three():
    videos = [
        video("教学", "A", duration=180, play=100, desc=DECK),
        video("登顶", "B", duration=1800, play=300),
        video("细节", "C", duration=179, play=800),
        video("前百", "D", duration=1801, play=400),
        video("残局教学", "E", duration=200, play=500),
        video("酒馆战棋", "F", duration=300, play=900, desc=DECK),
        video("精彩集锦", "G", mid=2),
        video("极限斩杀", "H", mid=2),
        video("炉石传说", "I", mid=3),
    ]
    result = screen.offline_metadata([asdict(v) for v in [*videos, videos[0]]])
    first, second, third = screen.rank_up_candidates([*videos, videos[0]])
    assert (first.mid, first.video_count, first.filtered_bg_count) == (1, 6, 1)
    assert (first.tier1_count, first.tier2_count, first.verified_deckstring_hits) == (4, 1, 1)
    assert (first.median_duration_sec, first.median_play) == (250, 450)
    assert first.tier1_score == 6 + 4 + 3 + 3 and first.tier2_score == 4
    assert [v.bvid for v in first.representative_videos] == ["A", "E", "B"]
    assert first.representative_videos[0].verified_deckstrings == (DECK,)
    assert second.tier1_score == 0 and second.tier2_score == 7
    assert third.tier1_score == third.tier2_score == 0
    report = screen.screening_report(result)
    assert (report["video_count"], report["up_count"]) == (9, 3)
    assert [up["mid"] for up in report["tier1_top10"]] == [1]
    assert [up["mid"] for up in report["tier2_top5"]] == [2, 1]


def test_top_lists_have_separate_limits_and_consistent_ties():
    clips = [video("教学", f"T{i}", mid=i) for i in range(12, 0, -1)]
    clips += [video("集锦", f"H{i}", mid=i) for i in range(30, 20, -1)]
    report = screen.screening_report(screen.FetchResult(tuple(clips)))
    assert [up["mid"] for up in report["tier1_top10"]] == list(range(1, 11))
    assert [up["mid"] for up in report["tier2_top5"]] == list(range(21, 26))


def page(*rows, pages=3):
    return httpx.Response(200, json={"code": 0, "data": {"result": rows, "numPages": pages}},
                          headers={"Set-Cookie": "fake=unused; Path=/"})


@pytest.mark.parametrize(("reply", "reason"), [
    (httpx.Response(412), "HTTP 412"),
    (httpx.Response(403), "HTTP 403"),
    (httpx.Response(429), "HTTP 429"),
    (httpx.Response(200, json={"code": -352}), "API code -352"),
    (httpx.Response(200, json={"code": "-412"}), "API code -412"),
])
def test_stop_immediately_preserving_results(reply, reason, no_network_or_wait):
    responses = iter([page(ROW), reply])

    def respond(request):
        assert "cookie" not in request.headers
        return next(responses)

    result = screen.fetch_public_metadata(transport=httpx.MockTransport(respond))
    assert result.status == "risk_control" and result.stop_reason == reason
    assert result.requests_made == 2 and no_network_or_wait == [2.0]
    assert (result.last_query, result.last_page) == (screen.QUERIES[1], 1)
    assert result.http_status == reply.status_code
    assert result.api_code == (reason.split()[-1] if reply.status_code == 200 else None)
    clip, = result.videos
    assert clip.title == "炉石传说 月榜 & 复盘"
    assert clip.duration_sec == 605 and clip.verified_deckstrings == (DECK,)


@pytest.mark.parametrize(("limit", "expected"), [(1, 1), (3, 3), (20, 8)])
def test_bounded_anonymous_pagination(limit, expected, no_network_or_wait):
    seen = []

    def respond(request):
        assert request.method == "GET" and str(request.url).split("?")[0] == screen.SEARCH_URL
        assert request.headers["referer"] == "https://www.bilibili.com"
        assert "cookie" not in request.headers and "authorization" not in request.headers
        assert request.headers["user-agent"] and set(request.extensions["timeout"].values()) == {10.0}
        assert request.url.params["search_type"] == "video"
        seen.append((request.url.params["keyword"], int(request.url.params["page"])))
        return page(ROW, {"bvid": "broken"})

    result = screen.fetch_public_metadata(max_requests=limit, delay=2.5, transport=httpx.MockTransport(respond))
    assert seen == [(q, i) for i in (1, 2) for q in screen.QUERIES][:expected]
    assert result.requests_made == result.skipped_records == expected
    assert len(result.videos) == 1 and no_network_or_wait == [2.5] * (expected - 1)
    assert result.status == ("ok" if limit == 20 else "max_requests")


@pytest.mark.parametrize(("limit", "delay"), [(21, 2), (0, 2), (-1, 2), (1, 1.99), (1, float("nan")), (1, float("inf"))])
def test_reject_unsafe_limits_before_transport(limit, delay):
    with pytest.raises(ValueError):
        screen.fetch_public_metadata(max_requests=limit, delay=delay)


@pytest.mark.parametrize(("reply", "status"), [
    (httpx.Response(302, headers={"Location": "https://example.invalid/"}), "http_error"),
    (httpx.Response(200, text="not JSON"), "invalid_response"),
    (httpx.Response(200, json={"code": 0, "data": None}), "invalid_response"),
    (httpx.Response(200, json={"code": -400}), "api_error"),
])
def test_no_retry_or_redirect(reply, status, no_network_or_wait):
    result = screen.fetch_public_metadata(transport=httpx.MockTransport(lambda req: reply))
    assert result.status == status and result.requests_made == 1
    assert result.videos == () and no_network_or_wait == []


@pytest.mark.parametrize("mime", ["text/html", "video/mp4", "audio/mpeg", "text/vtt"])
def test_reject_non_json_headers_before_reading_body(mime):
    class ForbiddenBody(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("non-JSON response body was accessed")

    def respond(request):
        return httpx.Response(200, headers={"Content-Type": mime}, stream=ForbiddenBody())

    result = screen.fetch_public_metadata(transport=httpx.MockTransport(respond))
    assert result.status == "invalid_response" and result.requests_made == 1
    assert result.stop_reason == f"expected JSON, received {mime}"


def test_invalid_json_is_distinct_from_an_empty_page():
    def respond(request):
        return httpx.Response(200, headers={"Content-Type": "application/json; charset=utf-8"}, content=b"{")

    result = screen.fetch_public_metadata(transport=httpx.MockTransport(respond))
    assert result.http_status == 200 and result.api_code is None
    assert result.status == "invalid_response" and result.stop_reason == "invalid JSON body"


def test_cli_saves_partial_results_and_replays_without_http(tmp_path, monkeypatch):
    output = tmp_path / "partial.json"
    replay = tmp_path / "offline.json"
    responses = iter([page(ROW), httpx.Response(412)])

    def fetch(**kwargs):
        return screen.fetch_public_metadata(transport=httpx.MockTransport(lambda req: next(responses)), **kwargs)

    monkeypatch.setattr(cli, "fetch_public_metadata", fetch)
    assert cli.main(["--output", str(output), "--max-requests", "2"]) == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["status"] == "risk_control" and data["requests_made"] == 2
    assert data["stop_reason"] == "HTTP 412" and data["tier1_top10"][0]["mid"] == 42
    monkeypatch.setattr(cli, "fetch_public_metadata", lambda **kw: pytest.fail("unexpected fetch"))
    assert cli.main(["--input-json", str(output), "--output", str(replay)]) == 0
    offline = json.loads(replay.read_text(encoding="utf-8"))
    assert offline["requests_made"] == 0 and offline["status"] == "offline"
    assert offline["candidates"] == data["candidates"]


def test_raw_search_snapshot_and_timeout():
    def timeout(request):
        raise httpx.ReadTimeout("offline timeout", request=request)

    result = screen.fetch_public_metadata(transport=httpx.MockTransport(timeout))
    assert result.status == "network_error" and result.requests_made == 1
    raw = dict(ROW, duration="1:02:03", tag=["直播", "构筑"], verified_deckstrings=["fake"])
    clip, = screen.offline_metadata({"data": {"result": [raw]}}).videos
    assert clip.duration_sec == 3723 and clip.tag == "直播,构筑"
    assert clip.verified_deckstrings == (DECK,)


def test_first_query_block_does_not_emit_rankings_or_retry(no_network_or_wait):
    def blocked(request):
        return httpx.Response(200, json={"code": -352, "data": {"result": [ROW]}})

    report = screen.screening_report(screen.fetch_public_metadata(transport=httpx.MockTransport(blocked)))
    assert report["status"] == "risk_control" and report["requests_made"] == 1
    assert report["tier1_top10"] == report["tier2_top5"] == report["candidates"] == []
    assert report["video_count"] == 0 and no_network_or_wait == []


def test_no_extra_page_after_empty_or_last_page(no_network_or_wait):
    responses = iter([page(), page(ROW, pages=1), page(), page()])
    result = screen.fetch_public_metadata(transport=httpx.MockTransport(lambda req: next(responses)))
    assert result.status == "ok" and result.requests_made == 4
    assert len(result.videos) == 1 and no_network_or_wait == [2.0] * 3


def test_invalid_offline_input_never_falls_back_to_search(tmp_path, monkeypatch):
    source = tmp_path / "bad.json"
    source.write_text('{"videos":[{}]}', encoding="utf-8")
    target = tmp_path / "output.json"
    monkeypatch.setattr(cli, "fetch_public_metadata", lambda **kw: pytest.fail("unexpected fetch"))
    with pytest.raises(SystemExit) as error:
        cli.main(["--input-json", str(source), "--output", str(target)])
    assert error.value.code == 2 and not target.exists()
