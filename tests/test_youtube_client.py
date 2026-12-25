"""The YouTube Data API reader (app/youtube/client.py).

HTTP is mocked at the transport with respx and recorded-shape bodies from
tests/fixtures/youtube/, so the error mapper is driven by the bodies Google
sends rather than by the status code alone. Every title and channel in the
fixtures is invented.
"""

import asyncio
import json
import logging
import pathlib

import httpx
import pytest

from app.playlist.parse import MAX_ENTRIES
from app.youtube import client
from app.youtube.links import YouTubeReadError

FIX = pathlib.Path(__file__).parent / "fixtures" / "youtube"
API = "https://www.googleapis.com/youtube/v3"
KEY = "AIzaFAKEfakeFAKEfakeFAKEfakeFAKEfake0000"
PL = "PLfictional0123456789"


def _body(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _resp(name, status=200):
    return httpx.Response(status, json=_body(name))


def _mock_title(respx_mock, name="playlist_title.json", status=200):
    return respx_mock.get(f"{API}/playlists").mock(return_value=_resp(name, status))


def _mock_pages(respx_mock, *responses):
    return respx_mock.get(f"{API}/playlistItems").mock(side_effect=list(responses))


# --- a full read ------------------------------------------------------------------

async def test_two_pages_build_entries_in_order_named_from_the_title(respx_mock):
    _mock_title(respx_mock)
    pages = _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    pl = await client.read_playlist(PL, KEY)
    assert pl.name == "Rooftop Party Mix"
    assert len(pl.entries) == 100
    assert pl.truncated is False
    assert pages.call_count == 2
    assert pages.calls[1].request.url.params["pageToken"] == "CDIQAA"
    first = _body("items_page1.json")["items"][0]["snippet"]["title"]
    assert pl.entries[0].title == first
    assert pl.entries[99].title.endswith(" 99")


async def test_the_uploader_channel_is_the_artist_not_the_playlist_owner(respx_mock):
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    pl = await client.read_playlist(PL, KEY)
    # Item 0 is a bare title uploaded by "Velvet Static - Topic" into a
    # playlist owned by "Rooftop Curator".
    assert pl.entries[0].artists == ["Velvet Static"]
    assert all("Rooftop Curator" not in e.artists for e in pl.entries)


async def test_a_deleted_video_keeps_its_slot_unavailable(respx_mock):
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    pl = await client.read_playlist(PL, KEY)
    assert pl.entries[7].title == "Deleted video"
    assert pl.entries[7].unavailable is True
    assert pl.entries[6].unavailable is False


async def test_the_entry_cap_stops_paging_and_marks_truncated(respx_mock, monkeypatch):
    monkeypatch.setattr(client, "MAX_ENTRIES", 60)
    _mock_title(respx_mock)
    page1 = _body("items_page1.json")
    looping = dict(_body("items_page2.json"), nextPageToken="NEXT")
    pages = _mock_pages(respx_mock, httpx.Response(200, json=page1),
                        httpx.Response(200, json=looping),
                        httpx.Response(200, json=looping))
    pl = await client.read_playlist(PL, KEY)
    assert len(pl.entries) == 60
    assert pl.truncated is True
    assert pages.call_count == 2


def test_the_shipped_entry_cap_is_the_page_cap():
    assert client.MAX_ENTRIES == MAX_ENTRIES


# --- refusals and failures ---------------------------------------------------------

async def _category(coro):
    with pytest.raises(YouTubeReadError) as exc:
        await coro
    return exc.value.category


async def test_an_empty_title_lookup_is_not_found(respx_mock):
    _mock_title(respx_mock, "playlist_title_empty.json")
    pages = _mock_pages(respx_mock, _resp("items_page1.json"))
    assert await _category(client.read_playlist(PL, KEY)) == "not_found"
    assert pages.call_count == 0


async def test_playlist_not_found_body_is_not_found(respx_mock):
    _mock_title(respx_mock, "error_playlist_not_found.json", 404)
    assert await _category(client.read_playlist(PL, KEY)) == "not_found"


async def test_a_playlist_with_no_items_is_empty_with_its_own_sentence(respx_mock):
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _resp("items_empty.json"))
    with pytest.raises(YouTubeReadError) as exc:
        await client.read_playlist(PL, KEY)
    assert exc.value.category == "empty"
    assert exc.value.message == "This playlist has no videos to match."


@pytest.mark.parametrize("name, status, category", [
    ("error_quota_exceeded.json", 403, "quota"),
    ("error_key_invalid.json", 400, "key_refused"),
    ("error_referer_blocked.json", 403, "key_refused"),
    ("error_rate_limit.json", 403, "unreachable"),
])
async def test_api_error_bodies_map_to_categories(respx_mock, name, status, category):
    _mock_title(respx_mock, name, status)
    assert await _category(client.read_playlist(PL, KEY)) == category


@pytest.mark.parametrize("response", [
    httpx.Response(503, text="Service Unavailable"),
    httpx.Response(200, text="<html>not json</html>"),
    httpx.ConnectError("connection refused"),
])
async def test_network_failures_and_bad_bodies_are_unreachable(respx_mock, response):
    route = respx_mock.get(f"{API}/playlists")
    if isinstance(response, Exception):
        route.mock(side_effect=response)
    else:
        route.mock(return_value=response)
    assert await _category(client.read_playlist(PL, KEY)) == "unreachable"


async def test_a_timeout_on_page_two_fails_the_whole_read(respx_mock):
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _resp("items_page1.json"), httpx.ReadTimeout("slow"))
    assert await _category(client.read_playlist(PL, KEY)) == "unreachable"


@pytest.mark.parametrize("body, status, category", [
    ({"error": {"errors": [{"reason": "keyInvalid"}]}}, 400, "key_refused"),
    ({"error": {"errors": [{"reason": "keyExpired"}]}}, 400, "key_refused"),
    ({"error": {"errors": [{"reason": "accessNotConfigured"}]}}, 403, "key_refused"),
    ({"error": {"errors": [{"reason": "ipRefererBlocked"}]}}, 403, "key_restricted"),
    ({"error": {"errors": [{"reason": "dailyLimitExceeded"}]}}, 403, "quota"),
    ({"error": {"errors": [{"reason": "playlistItemsNotAccessible"}]}}, 403, "not_found"),
    ({"error": {"errors": [{"reason": "something"}]}}, 429, "unreachable"),
    (None, 404, "not_found"),
    (None, 500, "unreachable"),
])
def test_error_mapping_reads_reasons_before_status(body, status, category):
    assert client.map_error(status, body) == category


# --- one read for identical concurrent links ----------------------------------------

async def test_concurrent_reads_of_one_playlist_share_one_read(respx_mock):
    title = _mock_title(respx_mock)
    pages = _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    a, b = await asyncio.gather(client.read_playlist(PL, KEY), client.read_playlist(PL, KEY))
    assert a is b
    assert title.call_count == 1
    assert pages.call_count == 2


async def test_a_different_playlist_does_not_join(respx_mock):
    title = _mock_title(respx_mock)
    respx_mock.get(f"{API}/playlistItems").mock(side_effect=lambda req: _resp("items_page2.json"))
    await asyncio.gather(client.read_playlist(PL, KEY), client.read_playlist(PL + "x", KEY))
    assert title.call_count == 2


# --- key validation --------------------------------------------------------------------

@pytest.mark.parametrize("response, expected", [
    (httpx.Response(200, json={"kind": "youtube#i18nRegionListResponse", "items": []}), None),
    (_resp("error_referer_blocked.json", 403), "key_restricted"),
    (_resp("error_quota_exceeded.json", 403), "quota"),
    (_resp("error_key_invalid.json", 400), "key_refused"),
])
async def test_validate_key(respx_mock, response, expected):
    route = respx_mock.get(f"{API}/i18nRegions").mock(return_value=response)
    assert await client.validate_key(KEY) == expected
    assert route.call_count == 1


# --- pins -------------------------------------------------------------------------------

def test_per_request_timeout_is_generous():
    assert client.REQUEST_TIMEOUT >= 10, (
        "A 3 s timeout once made every lyrics lookup fail soft on a cold TLS "
        "connection; keep third-party reads at 10 s or more.")


async def test_the_key_travels_in_the_header_and_never_in_the_url(respx_mock):
    title = _mock_title(respx_mock)
    pages = _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    await client.read_playlist(PL, KEY)
    for call in list(title.calls) + list(pages.calls):
        assert call.request.headers["x-goog-api-key"] == KEY
        assert KEY not in str(call.request.url)


@pytest.mark.parametrize("key_in_header", [True, False])
async def test_no_log_record_carries_the_key(respx_mock, monkeypatch, caplog, key_in_header):
    monkeypatch.setattr(client, "KEY_IN_HEADER", key_in_header)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    caplog.set_level(logging.DEBUG, logger=client.__name__)
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _resp("items_page1.json"), _resp("items_page2.json"))
    await client.read_playlist(PL, KEY)
    respx_mock.get(f"{API}/playlists").mock(return_value=_resp("error_key_invalid.json", 400))
    with pytest.raises(YouTubeReadError):
        await client.read_playlist(PL + "b", KEY)
    assert caplog.records, "the capture saw nothing; the assertion below would be vacuous"
    assert not [r for r in caplog.records if KEY in r.getMessage()]


# --- review fixes -----------------------------------------------------------------

def test_a_key_missing_from_the_api_restrictions_is_refused_not_restricted():
    body = {"error": {"errors": [{"reason": "forbidden"}],
                      "details": [{"reason": "API_KEY_SERVICE_BLOCKED"}]}}
    assert client.map_error(403, body) == "key_refused"


async def test_a_key_that_cannot_travel_in_a_header_is_a_typed_failure(respx_mock):
    respx_mock.get(f"{API}/i18nRegions").mock(return_value=httpx.Response(200, json={}))
    assert await client.validate_key("AIzaFAKE\u200bkey") == "unreachable"


def _positioned(start, count, token=None):
    body = {"items": [{"snippet": {"title": f"Harbour Light {n}", "position": n,
                                   "videoOwnerChannelTitle": "Velvet Static - Topic",
                                   "resourceId": {"videoId": f"vid{n:08d}"}}}
                      for n in range(start, start + count)]}
    if token:
        body["nextPageToken"] = token
    return httpx.Response(200, json=body)


async def test_a_list_that_repeats_its_first_page_stops_without_truncating(respx_mock):
    """Curated YouTube Music lists keep returning a next-page token while
    re-sending positions 0-49; the read stops when a page adds nothing new."""
    _mock_title(respx_mock)
    pages = _mock_pages(respx_mock, _positioned(0, 50, "T2"), _positioned(0, 50, "T3"),
                        _positioned(0, 50, "T4"))
    pl = await client.read_playlist(PL, KEY)
    assert len(pl.entries) == 50
    assert pl.truncated is False
    assert pages.call_count == 2


async def test_positions_continue_across_pages(respx_mock):
    _mock_title(respx_mock)
    _mock_pages(respx_mock, _positioned(0, 50, "T2"), _positioned(50, 20))
    pl = await client.read_playlist(PL, KEY)
    assert [e.title for e in pl.entries][-1] == "Harbour Light 69"
    assert len(pl.entries) == 70
