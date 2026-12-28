"""Version and featured-artist title tails, shared by the playlist matcher
and search ranking.

Pure: no I/O, no project imports. A tail is a trailing " - phrase" or a
trailing bracketed group whose first word is version vocabulary
("- Remastered 2019", "(Live at Pier 9)"), or a featured-artist group
("feat. X"). Mid-title words are never touched, so "Live Forever" stays
as it is.
"""

from __future__ import annotations

import re

# Version vocabulary: the first word of a trailing " - phrase" or a trailing
# bracketed group, optionally preceded or followed by a four-digit year, with
# any further words after it ("Remastered 2019", "2011 Remaster",
# "Live at Pier 9", "Radio Edit", "Mono Version", "Deluxe Edition").
_VOCAB = r"(?:remaster(?:ed)?|live|radio edit|version|mix|mono|stereo|deluxe)"
# Each alternative may only start where a whitespace run starts: without the
# (?<!\s) lookbehind a long run of spaces makes every search quadratic, and a
# guest controls the titles and queries these run on.
_VERSION_TAIL = re.compile(
    r"(?<!\s)\s+-\s+(?:\d{4}\s+)?" + _VOCAB + r"\b.*$"
    r"|(?<!\s)\s*[(\[]\s*(?:\d{4}\s+)?" + _VOCAB + r"\b[^()\[\]]*[)\]]\s*$"
)

# Featured-artist group: a trailing "feat. X" / "ft. X" / "featuring X", bare
# or bracketed, in a title or an artist credit.
FEAT_WORD = r"(?:feat\.?|ft\.?|featuring)"
_FEAT_TAIL = re.compile(
    r"(?<!\s)\s*[(\[]\s*" + FEAT_WORD + r"\s+[^()\[\]]*[)\]]\s*$"
    r"|(?<!\s)\s+" + FEAT_WORD + r"\s+.*$"
)


def strip_version(s: str) -> str:
    """Remove every trailing version-vocabulary tail (stacked tails too)."""
    while True:
        out = _VERSION_TAIL.sub("", s).strip()
        if out == s or not out:
            return out if out else s
        s = out


def strip_featured(s: str) -> str:
    """Remove a trailing featured-artist group."""
    out = _FEAT_TAIL.sub("", s).strip()
    return out or s


def strip_tails(s: str) -> str:
    """Both bounded strips, applied until stable."""
    while True:
        out = strip_featured(strip_version(s))
        if out == s:
            return s
        s = out
