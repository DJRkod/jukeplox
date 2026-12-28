"""Album release-type and unknown track-count resolution (#61). Pure — no I/O,
no framework.

Cross-server album folding buckets copies by ``(track_count, subtype)``, and
:func:`resolve_releases` resolves both first: an untyped copy takes its matching
typed sibling's release type, then unknown counts fold as described below.

Without count resolution, a copy whose count is unknown can never share a bucket
with one whose count is known and the two render as separate albums. That was a deliberate conservative
choice, made on the premise — stated in ``_group_albums``'s own docstring — that
an unknown count is "a stale index, or a surface like search that doesn't carry
it", i.e. rare and incidental.

On a real deployment the premise failed completely: one source reported no count
for **any** of its 4,385 albums, because the whole-section crawl that derives
them timed out on every refresh. 2,541 identities split on known-vs-unknown,
duplicating a fifth of the album browse.

This module resolves that BEFORE any grouping happens, rather than teaching each
consumer of the count-equality rule a new comparison. Three consumers share the
rule — the native browse fold, per-release copy selection, and the catalog
floor's pairwise ``album_same`` — and three near-copies of a subtle predicate is
precisely the drift this design exists to prevent. Resolving first means all
three keep their current semantics and only their *input* changes.

It also dissolves a structural problem on the catalog side: ``merge.group`` is a
pairwise union-find and cannot express "exactly one known count in this whole
identity". A pass over the item list can, before ``group()`` is ever called.
"""

from __future__ import annotations

from typing import Any, Callable, Sequence


def normalized_subtype(subtype: Any) -> str:
    """``None`` reads as ``album``, matching the frontend's
    ``a.subtype || 'album'``. Album folds resolve untyped copies with
    :func:`resolved_subtypes` first; this is the fallback reading."""
    return (str(subtype).strip().lower() if subtype else "album")


def resolved_track_counts(
    items: Sequence[Any],
    *,
    identity: Callable[[Any], Any],
    subtype: Callable[[Any], Any],
    count: Callable[[Any], int | None],
) -> list[int | None]:
    """Effective track count per item, positionally aligned with ``items``.

    Within one ``(identity, normalized subtype)`` group holding **exactly one**
    distinct known count, unknown-count members are treated as carrying that
    count. Every other group is left exactly as it was.

    The strictness is the point. Where several known counts compete — four
    self-titled releases of 8, 9, 10 and 11 tracks facing four unknown copies —
    no rule can pair them correctly, and guessing would hide a release the user
    owns. On the live capture that case is 21 identities against 2,520 with a
    single candidate, so refusing to guess costs almost nothing.

    Resolution is asymmetric by design: unknown folds into known, known never
    folds into known. Two *different* known counts remain the strongest evidence
    available that these are two different releases, and keep their authority.

    Accessor-parameterised because the three callers hand it three different
    shapes — dataclass-backed albums from native browse, browse-index dicts from
    release resolution, and catalog item dicts. Returns a new list and never
    touches the inputs: the album objects reaching the native caller come from
    the Plex client cache, and writing an inferred count onto one would make it
    indistinguishable from a reported one on every later read.
    """
    return _resolve_counts(
        items, [(identity(it), normalized_subtype(subtype(it))) for it in items], count)


def _resolve_counts(
    items: Sequence[Any], keys: list[Any], count: Callable[[Any], int | None],
) -> list[int | None]:
    effective: list[int | None] = [count(it) for it in items]
    groups: dict[Any, list[int]] = {}
    for i, key in enumerate(keys):
        groups.setdefault(key, []).append(i)

    for members in groups.values():
        known = {effective[i] for i in members if effective[i] is not None}
        if len(known) != 1:
            continue  # nothing to fold into, or several candidates competing
        only = next(iter(known))
        for i in members:
            if effective[i] is None:
                effective[i] = only
    return effective


def resolved_subtypes(
    items: Sequence[Any],
    *,
    identity: Callable[[Any], Any],
    subtype: Callable[[Any], Any],
    count: Callable[[Any], int | None],
) -> list[str]:
    """Effective release type per item, positionally aligned with ``items``.

    Only Plex reports release types, so a copy from any other source (or from a
    Plex library whose type crawl failed) arrives untyped. A missing type must
    never split a release: an untyped copy takes the type of the typed copies in
    its identity that its track count could match (equal, or either unknown),
    when those offer exactly one type. Otherwise it reads as a plain ``album``.

    Count-aware on purpose. "Adopt the identity's only type" alone would stop a
    12-track copy merging with the Plex album whenever Plex also holds the
    3-track single; "untyped matches anything" would let one untyped copy chain
    a single and a live album into one release through the pairwise merge.
    """
    return _resolve_subtypes(items, [identity(it) for it in items], subtype, count)


def _resolve_subtypes(
    items: Sequence[Any], ids: list[Any],
    subtype: Callable[[Any], Any], count: Callable[[Any], int | None],
) -> list[str]:
    raw = [subtype(it) for it in items]
    reported = [normalized_subtype(r) if r else None for r in raw]
    typed: dict[Any, list[tuple[str, int | None]]] = {}
    for it, ident, sub in zip(items, ids, reported):
        if sub is not None:
            typed.setdefault(ident, []).append((sub, count(it)))
    out: list[str] = []
    for it, ident, sub in zip(items, ids, reported):
        if sub is None:
            n = count(it)
            offered = {t for t, tn in typed.get(ident, [])
                       if n is None or tn is None or n == tn}
            sub = next(iter(offered)) if len(offered) == 1 else "album"
        out.append(sub)
    return out


def resolve_releases(
    items: Sequence[Any],
    *,
    identity: Callable[[Any], Any],
    subtype: Callable[[Any], Any],
    count: Callable[[Any], int | None],
) -> tuple[list[str], list[int | None]]:
    """Effective (release type, track count) per item: types first, then the
    unknown-count fold within each (identity, effective type). The one entry
    point every production album fold uses, so the browse fold, copy selection
    and the catalog merge cannot disagree about what is one release."""
    ids = [identity(it) for it in items]
    subtypes = _resolve_subtypes(items, ids, subtype, count)
    counts = _resolve_counts(items, list(zip(ids, subtypes)), count)
    return subtypes, counts


def with_release_type(album_id: Any, current: str | None,
                      release_types: dict | None) -> str | None:
    """An album's subtype after a library's release-type crawl. A report
    (even an empty one) types every album: tagged ones get their type, the rest
    are explicitly plain. ``None`` means the library reported nothing (another
    source, or a failed crawl), so the album keeps its own, unknown, subtype."""
    if release_types is None:
        return current
    return release_types.get(album_id, "album")

