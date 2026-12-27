"""Link grammar for pasted YouTube playlist links (app/youtube/links.py).

The identifier comes from the ``list`` query parameter of a youtube.com
(any subdomain) or youtu.be address and nothing else in the link is used.
Lists only their owner can read are refused before any request.
"""

import pytest

from app.youtube.links import YouTubeReadError, extract_playlist_id

PL = "PLx7Fq2_Ab-c9Zt4"


@pytest.mark.parametrize("text", [
    f"check this out https://music.youtube.com/playlist?list={PL}&si=abc123",
    f"https://www.youtube.com/playlist?list={PL}",
    f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={PL}&index=3",
    f"https://youtu.be/dQw4w9WgXcQ?list={PL}",
    f"https://m.youtube.com/playlist?list={PL}",
    f"youtube.com/playlist?list={PL}",
    f"Party list (https://www.youtube.com/playlist?list={PL}).",
    f"\u201chttps://www.youtube.com/playlist?list={PL}\u201d",
    f"Link: \u2018https://music.youtube.com/browse/VL{PL}\u2019",
])
def test_playlist_links_yield_the_list_identifier(text):
    assert extract_playlist_id(text) == PL


@pytest.mark.parametrize("text", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/@SomeChannel",
    "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
    f"https://notyoutube.com/playlist?list={PL}",
    f"https://youtube.com.example.org/playlist?list={PL}",
    "just some search words",
    "",
])
def test_non_playlist_text_is_not_a_playlist(text):
    with pytest.raises(YouTubeReadError) as exc:
        extract_playlist_id(text)
    assert exc.value.category == "not_playlist"


@pytest.mark.parametrize("ident", ["WL", "HL", "LL", "LM", "RDMM", "RDdQw4w9WgXcQ", "RDEMabc123"])
def test_lists_only_their_owner_can_read_are_refused(ident):
    with pytest.raises(YouTubeReadError) as exc:
        extract_playlist_id(f"https://www.youtube.com/playlist?list={ident}")
    assert exc.value.category == "personal_list"


@pytest.mark.parametrize("ident", ["RDCLAK5uy_kmPRjHDECIcuVwnKsx2Ng7fyNgFKWNJFs", "OLAK5uy_mEXAMPLEalbum0123"])
def test_curated_and_album_lists_pass(ident):
    assert extract_playlist_id(f"https://music.youtube.com/playlist?list={ident}") == ident


def test_music_browse_vl_link_yields_the_list_identifier():
    assert extract_playlist_id(f"https://music.youtube.com/browse/VL{PL}") == PL


def test_browse_path_that_is_not_a_playlist_is_rejected():
    with pytest.raises(YouTubeReadError) as exc:
        extract_playlist_id("https://music.youtube.com/browse/UCabc123channel")
    assert exc.value.category == "not_playlist"


def test_playlist_link_wins_over_a_plain_video_link_in_the_same_paste():
    text = f"https://youtu.be/dQw4w9WgXcQ and https://www.youtube.com/playlist?list={PL}"
    assert extract_playlist_id(text) == PL


def test_every_refusal_carries_a_guest_sentence():
    with pytest.raises(YouTubeReadError) as exc:
        extract_playlist_id("https://www.youtube.com/playlist?list=WL")
    assert exc.value.message
