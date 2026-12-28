"""Version and featured-artist tail stripping (app/title_tails.py).

The helpers work on already-lowercased text: both callers (the playlist
matcher and search ranking) normalize before stripping.
"""

import pytest

from app.title_tails import strip_featured, strip_tails, strip_version


@pytest.mark.parametrize("title, expected", [
    ("hurt (live)", "hurt"),
    ("closer - 2004 remaster", "closer"),
    ("song [radio edit]", "song"),
    ("song (live at pier 9)", "song"),
    ("song - remastered 2019 (mono version)", "song"),
])
def test_version_tails_strip_to_the_bare_title(title, expected):
    assert strip_version(title) == expected


@pytest.mark.parametrize("title", ["live forever", "remaster me", "mix tape", "hurt"])
def test_mid_title_vocabulary_is_left_alone(title):
    assert strip_version(title) == title


def test_featured_group_strips_bare_or_bracketed():
    assert strip_featured("closer (feat. someone)") == "closer"
    assert strip_featured("closer featuring someone") == "closer"


def test_both_tails_strip_together():
    assert strip_tails("closer (feat. someone) - live") == "closer"


# ── guest-supplied whitespace runs stay cheap ─────────────────────────────────

def test_a_long_whitespace_run_is_linear_not_quadratic():
    import time
    from app.title_tails import strip_tails
    s = "a" + " " * 20000 + "b"
    started = time.perf_counter()
    assert strip_tails(s) == s.strip()
    assert time.perf_counter() - started < 0.5


# Callers pass normalized (lower-case) text.
@pytest.mark.parametrize("title, expected", [
    ("night ferry - remastered 2019", "night ferry"),
    ("night ferry   (live at pier 9)", "night ferry"),
    ("night ferry (feat. ostra vale)", "night ferry"),
    ("night ferry   feat. ostra vale", "night ferry"),
    ("live forever", "live forever"),
])
def test_tails_still_strip_after_the_whitespace_guard(title, expected):
    from app.title_tails import strip_tails
    assert strip_tails(title) == expected
