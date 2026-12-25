"""Vectors for app/youtube/titles.py: a YouTube video title plus its uploader
channel becomes an entry's title, artist list and unavailable mark.

Every artist, title and channel here is invented. The rule shapes come from a
sample of real playlist items, but no real name from that sample appears in
this file or in any fixture.
"""

import pytest

from app.youtube.titles import channel_candidate, parse_video


def _p(title, channel=None):
    return parse_video(title, channel)


# --- the uploader channel as an artist candidate -----------------------------

@pytest.mark.parametrize("channel, expected", [
    ("Hollow Pines - Topic", "Hollow Pines"),
    ("Lumen DriveVEVO", "Lumen Drive"),
    ("Lumen Drive VEVO", "Lumen Drive"),
    ("Lumen Drive Official", "Lumen Drive"),
    ("Lumen Drive Music", "Lumen Drive"),
    ("Various Artists - Topic", None),
    ("Various Artists", None),
    ("", None),
    (None, None),
])
def test_channel_candidate_strips_the_channel_suffixes(channel, expected):
    assert channel_candidate(channel) == expected


# --- bare titles take the artist from the channel ----------------------------

def test_bare_title_on_a_topic_channel_keeps_its_version_bracket():
    e = _p("Lantern Song (2011 Remaster)", "The Copper Lanterns - Topic")
    assert e.title == "Lantern Song (2011 Remaster)"
    assert e.artist == "The Copper Lanterns"
    assert e.artists == ["The Copper Lanterns"]
    assert e.primary_artist == "The Copper Lanterns"
    assert e.unavailable is False


def test_various_artists_channel_gives_no_artist():
    e = _p("Summer Hit", "Various Artists - Topic")
    assert e.title == "Summer Hit"
    assert e.artists == []
    assert e.artist is None
    assert e.unavailable is False


def test_version_words_stay_on_the_title():
    assert _p("Velvet Static - Night Ferry (Demo)", "fan uploads").title == "Night Ferry (Demo)"
    assert _p("Night Ferry [Live in Lisbon]", "Velvet Static - Topic").title == "Night Ferry [Live in Lisbon]"


# --- noise removal -------------------------------------------------------------

def test_official_video_bracket_is_removed_and_the_dash_split_gives_the_artist():
    e = _p("Velvet Static - Night Ferry (Official Music Video)", "SomeFanUploads")
    assert e.artist == "Velvet Static"
    assert e.title == "Night Ferry"
    assert e.artists == ["Velvet Static"]


def test_a_bare_word_in_the_title_body_is_never_removed():
    assert _p("Osric Bell - Video!", "Osric Bell").title == "Video!"
    assert _p("Osric Bell - Audio Lights Forever", "Osric Bell").title == "Audio Lights Forever"


@pytest.mark.parametrize("raw, title", [
    ("Osric Bell - Harbour Lights HQ", "Harbour Lights"),
    ("Osric Bell - Harbour Lights Lyrics", "Harbour Lights"),
    ("Osric Bell - Harbour Lights (Vinyl)", "Harbour Lights"),
    ("Osric Bell - Harbour Lights Vinyl", "Harbour Lights"),
    ("Osric Bell - Dancing Alone [1981] - Official video", "Dancing Alone"),
    ("Osric Bell - Harbour Lights (Áudio Oficial)", "Harbour Lights"),
    ("Osric Bell - Harbour Lights (lyric video)", "Harbour Lights"),
    ("Osric Bell - Harbour Lights [Visualizer]", "Harbour Lights"),
    ("Osric Bell - Harbour Lights (Audio Only)", "Harbour Lights"),
])
def test_trailing_noise_tokens_and_brackets(raw, title):
    assert _p(raw, "fan uploads").title == title


def test_leading_decoration_and_a_file_extension_are_removed():
    e = _p("**NEW** [LEAK] Nadia Quell - Lost Track (1982) [HQ].mp4", "fan uploads")
    assert e.artist == "Nadia Quell"
    assert e.title == "Lost Track"


def test_a_year_titled_song_keeps_its_year():
    assert _p("Nadia Quell - 1999", "Nadia Quell - Topic").title == "1999"
    assert _p("Nadia Quell - Disco 2000", "Nadia Quell - Topic").title == "Disco 2000"
    assert _p("Velvet Static - Nineteen 1984", "fan uploads").title == "Nineteen 1984"


def test_an_unbracketed_trailing_year_after_two_words_is_removed():
    assert _p("Straight Ahead Blues 1958", "Tamsin Rook Sextet - Topic").title == "Straight Ahead Blues"


# --- dash splits ---------------------------------------------------------------

def test_reversed_title_dash_artist_resolves_by_channel_agreement():
    e = _p("Tidewater - Hollow Pines", "Hollow Pines - Topic")
    assert e.artist == "Hollow Pines"
    assert e.title == "Tidewater"


@pytest.mark.parametrize("raw", [
    "Osric Bell – Harbour Lights",
    "Osric Bell — Harbour Lights",
    "Osric Bell---Harbour Lights",
    "Osric Bell--Harbour Lights",
    "Osric Bell- Harbour Lights",
])
def test_en_dash_em_dash_and_dash_runs_split(raw):
    e = _p(raw, "fan uploads")
    assert (e.artist, e.title) == ("Osric Bell", "Harbour Lights")


def test_a_tight_hyphen_splits_only_with_channel_agreement():
    e = _p("The Paper Moths-Fight Song 1966", "The Paper Moths - Topic")
    assert (e.artist, e.title) == ("The Paper Moths", "Fight Song")
    e = _p("Kestrel-Vane - Open Water", "RandomUploader")
    assert (e.artist, e.title) == ("Kestrel-Vane", "Open Water")


def test_a_dash_inside_a_topic_title_keeps_the_whole_title():
    e = _p("Cold Harbour - Warm Coast", "Glasswing - Topic")
    assert e.title == "Cold Harbour - Warm Coast"
    assert e.artists == ["Glasswing"]


def test_album_rip_drops_the_track_number_and_the_album():
    e = _p("Glass Coast - 05 - Good Weather", "Lumen Drive")
    assert (e.artist, e.title) == ("Lumen Drive", "Good Weather")
    e = _p("Night Shift EP - B1 - Pressure", "Dusk Cartel")
    assert (e.artist, e.title) == ("Dusk Cartel", "Pressure")


def test_a_trailing_live_or_year_segment_is_a_version_tail():
    e = _p("Dusk Cartel - Above Water - Live at the Pier 2017", "concert fan")
    assert (e.artist, e.title) == ("Dusk Cartel", "Above Water")
    e = _p("Dusk Cartel - Above Water - 1979", "concert fan")
    assert (e.artist, e.title) == ("Dusk Cartel", "Above Water")


# --- quotes and "by" -----------------------------------------------------------

def test_a_quoted_segment_is_the_title_and_a_venue_remainder_is_dropped():
    e = _p('Marrow & Finch "Promises Kept" @ The Old Hall Springfield April 12 2024', "concert fan")
    assert e.title == "Promises Kept"
    assert e.artist == "Marrow & Finch"


def test_doubled_single_quotes_and_curly_quotes():
    e = _p("Osric Bell ''River Road, Mountain Pass''", "fan uploads")
    assert (e.artist, e.title) == ("Osric Bell", "River Road, Mountain Pass")
    e = _p("Glasswing Live at the Grand Hall \u201cBreathe Out\u201d", "fan uploads")
    assert (e.artist, e.title) == ("Glasswing", "Breathe Out")


def test_title_by_artist_after_bracket_stripping():
    e = _p("Bye Bye Love by Kestrel-Vane (ORIGINAL!)", "fan channel")
    assert (e.artist, e.title) == ("Kestrel-Vane", "Bye Bye Love")


def test_by_inside_a_bare_topic_title_is_not_a_split():
    e = _p("Stand by Morning", "Glasswing - Topic")
    assert (e.artist, e.title) == ("Glasswing", "Stand by Morning")


# --- artist lists ----------------------------------------------------------------

def test_collaboration_lists_both_acts_with_the_channel_first():
    e = _p("Velvet Static & Dusk Cartel - Black Tide", "Velvet Static")
    assert e.title == "Black Tide"
    assert e.artists == ["Velvet Static", "Dusk Cartel"]
    assert e.primary_artist == "Velvet Static"
    assert e.artist == "Velvet Static & Dusk Cartel"


def test_featured_and_x_credits_split_into_the_list():
    assert _p("Hollow Pines (feat. Nadia Quell) - Clear Line", "fan uploads").artists == [
        "Hollow Pines", "Nadia Quell"]
    assert _p("Lumen Drive x Glasswing - Arc", "fan uploads").artists == ["Lumen Drive", "Glasswing"]
    assert _p("Lumen Drive ft. Glasswing, Osric Bell - Arc", "fan uploads").artists == [
        "Lumen Drive", "Glasswing", "Osric Bell"]


# --- items that are not tracks ---------------------------------------------------

def test_a_full_album_is_marked_unavailable_with_its_cleaned_title():
    e = _p("Dusk Cartel - Static Rooms [Full Album]", "Dusk Cartel")
    assert e.unavailable is True
    assert e.title == "Static Rooms [Full Album]"


@pytest.mark.parametrize("placeholder", ["Deleted video", "Private video"])
def test_a_removed_video_is_marked_unavailable_with_the_placeholder(placeholder):
    e = _p(placeholder, None)
    assert e.unavailable is True
    assert e.title == placeholder
    assert e.artists == []


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_an_empty_title_is_unavailable_not_an_exception(raw):
    e = _p(raw, "Glasswing - Topic")
    assert e.unavailable is True
    assert e.title is None


# --- review fixes: "by" and quotes on artist-owned channels ----------------------

def test_by_splits_at_the_last_by_so_a_title_may_contain_by():
    e = _p("Stand by Morning by Kestrel-Vane", "fan uploads")
    assert (e.artist, e.title) == ("Kestrel-Vane", "Stand by Morning")


@pytest.mark.parametrize("channel", ["GlasswingVEVO", "Glasswing VEVO", "Glasswing Official"])
def test_by_inside_a_bare_title_on_an_artist_owned_channel_is_not_a_split(channel):
    e = _p("Day by Night (Official Video)", channel)
    assert (e.artist, e.title) == ("Glasswing", "Day by Night")


def test_a_quoted_segment_in_a_bare_topic_title_stays_in_the_title():
    e = _p('Theme from "Glass Harbor"', "Lumen Drive - Topic")
    assert e.title == 'Theme from "Glass Harbor"'
    assert e.artists == ["Lumen Drive"]


# --- rig review: noise in the middle, more noise phrases, quotes, colon prefix ----

def test_a_noise_bracket_before_a_version_bracket_is_removed():
    e = _p("Night Ferry [Official Music Video] [2011 Remaster]", "Velvet Static - Topic")
    assert e.title == "Night Ferry [2011 Remaster]"


def test_a_video_quality_remaster_is_noise():
    # "4K"/"HD" remaster describes the video, not the recording.
    e = _p("Night Ferry [Official Music Video] [4K Remaster]", "Velvet Static - Topic")
    assert e.title == "Night Ferry"


@pytest.mark.parametrize("raw", [
    "Velvet Static - Night Ferry (promo video)",
    "Velvet Static - Night Ferry (Official Animated Video)",
    "Velvet Static - Night Ferry (Official HD Video)",
    "Velvet Static - Night Ferry (Official HD Video",
    "Velvet Static - Night Ferry - Official Music Video",
    "Velvet Static - Night Ferry (Video)",
])
def test_more_video_noise_is_removed(raw):
    e = _p(raw, "fan uploads")
    assert (e.artist, e.title) == ("Velvet Static", "Night Ferry")


@pytest.mark.parametrize("raw", ["Velvet Static - 'Night Ferry'", "Velvet Static - \u2018Night Ferry\u2019"])
def test_a_title_wrapped_in_single_quotes_loses_the_quotes(raw):
    assert _p(raw, "fan uploads").title == "Night Ferry"


def test_an_apostrophe_inside_a_title_is_kept():
    assert _p("Velvet Static - Don't Look Down", "fan uploads").title == "Don't Look Down"


def test_an_artist_colon_prefix_is_removed_when_it_names_the_channel_artist():
    e = _p("Velvet Static: Night Ferry (Official Video)", "VelvetStaticVEVO")
    assert (e.artist, e.title) == ("Velvet Static", "Night Ferry")


def test_a_colon_title_on_an_unrelated_channel_is_kept_whole():
    e = _p("Overture: Night Ferry", "Hollow Pines - Topic")
    assert e.title == "Overture: Night Ferry"


# --- rig review round 2: more title noise ---------------------------------------

@pytest.mark.parametrize("raw", [
    "Velvet Static - Night Ferry (Official Video Remastered)",
    "Velvet Static - Night Ferry (Official HD Video [Harbour Nights])",
    "Velvet Static - Night Ferry [HD Remaster]",
    "Velvet Static - Night Ferry (4K Upgrade)",
    "Velvet Static - Night Ferry (AI Music Video)",
    "Velvet Static - Night Ferry (Director's Cut)",
    "Velvet Static - Night Ferry (Clean)",
    "Velvet Static - Night Ferry (From Harbour Nights)",
    "Velvet Static - Night Ferry [480p)",
    "Velvet Static - Night Ferry (Official)",
    "Velvet Static - Night Ferry (OFFICIAL)",
    "Velvet Static - Night Ferry (Official Video - US Version)",
    "Velvet Static - Night Ferry WIDESCREEN 1080p",
    "Velvet Static - Night Ferry HQ 480p",
    "Velvet Static - Night Ferry [HD-60fps]",
    "Velvet Static - Night Ferry Song Video",
    "VELVET STATIC : Night Ferry",
])
def test_round_two_noise_is_removed(raw):
    e = _p(raw, "fan uploads")
    assert e.title in ("Night Ferry", "Night Ferry Song"), (raw, e.title)
    assert e.artist.lower() == "velvet static"


def test_a_one_word_title_called_video_is_kept():
    assert _p("Lumen Drive - Video", "fan uploads").title == "Video"
