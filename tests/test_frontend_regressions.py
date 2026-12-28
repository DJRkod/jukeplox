"""Frontend regression checks born from the 2026-06-10 rail/desktop debug.

Three production bugs shipped because nothing enforced these invariants:

1. **Stale cache-busters** — static files were rewritten but kept their old
   `?v=N` in the templates, so deployed browsers ran mixed stale/new assets.
   The manual CACHE_MANIFEST that guarded this was retired 2026-06-16 after it
   rotted and shipped a stale admin.js (the Flood Control no-op); cache-busting
   is now build-derived (app/assets.py -> `asset_v`). The check below only
   asserts every /static/ ref is versioned; the exact-form guard lives in
   tests/test_static_discipline.py.
2. **Admin grid width blowout** — `#browse` sits in a `1fr` grid track;
   grid items default to `min-width: auto`, so one long nowrap
   `.list-title` (e.g. Fiona Apple's "When the Pawn…") forced the
   column ~390px past the viewport.
3. **Fixed admin list heights** — `max-height: 700px/480px` ignored the
   window, so panes overflowed short windows (and forced page-scroll
   rail traversal on phones).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUEST_TEMPLATE = ROOT / "app/templates/guest/index.html"
ADMIN_TEMPLATE = ROOT / "app/templates/admin/dashboard.html"

# ── Check 1: every static ref carries a cache-buster ─────────────────────────
# Cache-busting is now automatic: app/assets.py derives a single token (the git
# SHA in an image build, else a content hash of the static files) and the
# templates write it as `?v={{ asset_v }}`. The old manual CACHE_MANIFEST
# (per-file version + sha256, kept in lockstep by hand) was retired 2026-06-16
# after it rotted and shipped a stale admin.js. Byte freshness is now guaranteed
# by the build, so the only remaining template invariant here is "no unversioned
# ref"; the exact `?v={{ asset_v }}` form is enforced in test_static_discipline.py.


def test_unversioned_static_refs_forbidden():
    """Every /static/ script or stylesheet reference must carry a ?v= —
    an unversioned reference can never be cache-busted at all."""
    bare = re.compile(r'(?:src|href)="(/static/[^"?]+)"')
    for template in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        source = template.read_text(encoding="utf-8")
        offenders = bare.findall(source)
        assert not offenders, (
            f"Unversioned /static/ reference(s) in {template.name}: {offenders}. "
            "Add ?v={{ asset_v }} so the build-derived cache-buster applies."
        )


# ── Check 2: admin grid item must be shrinkable ──────────────────────────────
# #browse lives in the desktop grid's 1fr track. Without min-width:0 the
# track's auto minimum is the widest nowrap .list-title, so one long album
# name ("When the Pawn…") blows the column past the viewport.


def test_admin_browse_grid_item_can_shrink():
    source = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    rule = re.search(r"#pview-jukebox\s+#browse\s*\{([^}]*)\}", source)
    assert rule, "Expected a `#pview-jukebox #browse { … }` rule in dashboard.html"
    assert re.search(r"min-width:\s*0", rule.group(1)), (
        "`#pview-jukebox #browse` must declare `min-width: 0`. It occupies the "
        "desktop grid's 1fr track; grid items default to min-width:auto, so a "
        "single long nowrap .list-title forces the whole browse column wider "
        "than the viewport (the 2026-06-10 'vastly too wide' bug)."
    )


# ── Check 3: admin list heights must be viewport-relative ────────────────────


def test_admin_list_heights_are_viewport_relative():
    source = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    offenders = []
    for m in re.finditer(
        r"#(artists-list|albums-list|search-results|years-list|genres-list)[^{]*\{([^}]*)\}",
        source,
    ):
        body = m.group(2)
        height = re.search(r"max-height:\s*([^;]+);", body)
        if height and "vh" not in height.group(1):
            offenders.append((m.group(1), height.group(1).strip()))
    assert not offenders, (
        f"Admin list container(s) with fixed (non-viewport) max-height: "
        f"{offenders}. Use a vh-based cap (e.g. max(320px, calc(100vh - "
        f"185px))) so panes track the window height instead of overflowing "
        f"short windows and forcing page-scroll on phones."
    )


# ── Check 4: rail reserves a content lane ────────────────────────────────────
# The rail previously sat at a hardcoded right:4px and overlapped the pane's
# native scrollbar and row chevrons by 26-36px. The activation code now
# publishes --rail-inset / --rail-lane on the host; rail.css must consume both.


def test_rail_css_positions_via_inset_var():
    rail_css = (ROOT / "static/browse/rail.css").read_text(encoding="utf-8")
    assert "var(--rail-inset" in rail_css, (
        ".alpha-rail must position via var(--rail-inset, …) so the rail "
        "clears the scroller's native scrollbar (2026-06-10 gutter fix)."
    )
    # 2026-06-24 browse-stall fix: the content lane is now direct inline padding
    # on the column, NOT an inherited --rail-lane custom property on the host —
    # that invalidated style for every cell (an O(N) recalc = the cold-render
    # stall, confirmed via tools/perf/browse-bench).
    assert "var(--rail-lane" not in rail_css, (
        "rail.css must not consume var(--rail-lane): an inherited host custom "
        "property forced an O(N) restyle of every cell. The lane is reserved as "
        "direct column padding-right in _railLaneRefresh."
    )


def test_rail_lane_reserved_without_host_custom_property():
    """Perf regression guard (2026-06-24 browse-stall): the rail gutter must not
    be published as a custom property on the host — custom properties inherit, so
    that restyles all N cells in one long task on the cold render. The lane is
    direct column padding-right; --rail-inset is set on the rail element itself."""
    browse_js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "_railLaneRefresh" in browse_js, "the rail gutter refresher must exist."
    assert "--rail-lane" not in browse_js, (
        "no --rail-lane custom property: reserve the lane as direct column "
        "padding-right so only the column restyles, not every inheriting cell."
    )
    m = re.search(r"function _railLaneRefresh\(\)\s*\{(.*?)\n  \}", browse_js, re.S)
    assert m, "could not locate the _railLaneRefresh body"
    body = m.group(1)
    assert "host.style.setProperty" not in body, (
        "_railLaneRefresh must not set custom properties on the host (inherited → "
        "O(N) cell restyle); set --rail-inset on the rail element and the lane as "
        "padding-right on the column."
    )
    assert ".style.paddingRight" in body, (
        "the content lane must be reserved as direct column padding-right."
    )
    assert "_railSingleton.style.setProperty('--rail-inset'" in body, (
        "--rail-inset must be set on the rail element, not the host."
    )


# ── Sort-aware index rail (2026-06-20 plan) ───────────────────────────────────
# The rail re-indexes to match the active sort: letters (reversed for Z→A) for
# name sorts, an adaptive time ladder for Album year sorts, hidden for Most
# Played. These pins lock the resolver mapping, the adaptive cap, the generic
# bucket attribute, and single-source residence so the generalization can't
# silently regress or re-fork per page.


def test_rail_dimension_resolver_maps_sorts():
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function resolveRailDimension(" in browse, (
        "static/browse/index.js must define resolveRailDimension(view, sort) — "
        "the single place that maps a sort to the rail's index dimension."
    )
    m = re.search(r"function resolveRailDimension\([^)]*\)\s*\{(.*?)\n  \}", browse, re.S)
    assert m, "resolveRailDimension body not found"
    body = m.group(1)
    assert "alpha_asc" in body and "alpha_desc" in body and "'letters'" in body, (
        "resolveRailDimension must map alpha_asc/alpha_desc to the letters dimension."
    )
    assert "year_asc" in body and "year_desc" in body and "'time'" in body and "'albums'" in body, (
        "resolveRailDimension must map Album year_asc/year_desc to the time dimension "
        "(Albums only — artists have no release year)."
    )
    assert "return null" in body, (
        "Most Played (popular) and unhandled sorts must hide the rail — "
        "resolveRailDimension returns null, which the renderers turn into _deactivateRail()."
    )
    # Both renderers must actually consume the resolver.
    assert "resolveRailDimension('artists'" in browse and "resolveRailDimension('albums'" in browse, (
        "renderArtistsItems and renderAlbumsItems must both resolve the rail dimension."
    )


def test_rail_adaptive_cap_is_25():
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert re.search(r"RAIL_BUCKET_CAP\s*=\s*25\b", browse), (
        "The adaptive time-rail cap must be 25 (finest layout ≤ 25 buckets: "
        "years → 5-year bins → decades). Changing it changes everyday rail "
        "granularity — update the plan/brainstorm if intentional."
    )
    assert "function adaptiveTimeGranularity(" in browse and "function computeBuckets(" in browse, (
        "static/browse/index.js must define adaptiveTimeGranularity + computeBuckets."
    )


def test_rail_uses_generic_bucket_attribute():
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "data-bucket" in browse and "dataset.bucket" in browse, (
        "The rail must key on the generic data-bucket attribute so the same "
        "machinery serves letters and the time ladder."
    )
    # No silent half-rename: the old letter-only attribute is fully gone.
    assert "data-letter" not in browse and "dataset.letter" not in browse and "letterStart" not in browse, (
        "static/browse/index.js still references the old data-letter / letterStart "
        "attribute — the rail generalization must be a complete rename to data-bucket."
    )


def test_rail_dimension_logic_is_single_source():
    # Rail dimension logic lives in the shared module only — never forked into
    # the per-page apps (mirrors the static-discipline single-source rule).
    for rel in ("static/guest/app.js", "static/admin/app.js"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        for sym in ("resolveRailDimension", "computeBuckets", "adaptiveTimeGranularity", "RAIL_BUCKET_CAP"):
            assert sym not in src, (
                f"{rel} must not define/duplicate rail symbol {sym!r}; it belongs "
                "in static/browse/index.js (single source)."
            )


# ── Sort control: label normalization, de-duplication, opaque overlay ─────────
# The 2026-06-17 sort-labels-themed-dropdown plan replaced the native <select>
# sort rows (the byte-identical makeSortRow in BOTH shared.js and browse/index.js)
# with one shared themed popover (createSortControl), and normalized the year
# labels. These pins lock that in so a future edit can't silently regress the
# vocabulary, re-fork the builder, or drop the opaque-overlay treatment that
# keeps the popover legible on translucent-surface schemes.

SHARED_JS = ROOT / "static/shared.js"
BROWSE_JS = ROOT / "static/browse/index.js"
_SORT_JS_FILES = (SHARED_JS, BROWSE_JS)

_OLD_SORT_LABELS = ("Chronological", "Reverse Chronological", "Year ↓", "Year ↑")
_NEW_SORT_LABELS = ("Earliest → Latest", "Latest → Earliest")


def test_sort_year_labels_normalized():
    for path in _SORT_JS_FILES:
        src = path.read_text(encoding="utf-8")
        for old in _OLD_SORT_LABELS:
            assert old not in src, (
                f"Stale sort label {old!r} still in {path.name}. The year sorts "
                f"must read 'Earliest → Latest' / 'Latest → Earliest' everywhere "
                f"(2026-06-17 sort-labels plan R1/R2)."
            )
        for new in _NEW_SORT_LABELS:
            assert new in src, (
                f"Expected normalized sort label {new!r} in {path.name} — the "
                f"same sort must read the same way on every screen."
            )


def test_sort_control_is_single_source():
    shared = SHARED_JS.read_text(encoding="utf-8")
    browse = BROWSE_JS.read_text(encoding="utf-8")
    # The old native-<select> builder is gone from BOTH files (it was a
    # byte-identical fork — the exact duplication the shared-UI standard forbids).
    for path, src in ((SHARED_JS, shared), (BROWSE_JS, browse)):
        assert "function makeSortRow" not in src, (
            f"function makeSortRow still defined in {path.name}. The sort row is "
            f"now createSortControl in static/shared.js; delete the duplicate."
        )
    # The replacement lives in exactly one place (shared.js), called by browse.
    assert shared.count("function createSortControl") == 1, (
        "createSortControl must be defined exactly once, in static/shared.js."
    )
    assert "function createSortControl" not in browse, (
        "createSortControl must NOT be re-defined in static/browse/index.js — "
        "call the shared global instead (shared.js loads before browse/index.js)."
    )
    assert "createSortControl(" in browse, (
        "static/browse/index.js should call the shared createSortControl for its "
        "artists/albums sort rows."
    )


def test_sort_popover_uses_opaque_elev_base():
    shared = SHARED_JS.read_text(encoding="utf-8")
    # applyScheme must publish a mode-derived opaque base for floating overlays.
    assert "--elev-base" in shared, (
        "static/shared.js applyScheme must set --elev-base so the sort popover "
        "(and other floating overlays) have an opaque backing on translucent-"
        "surface schemes (Tubular Blue / Ladyland / Bloody Pink)."
    )
    # The popover CSS must actually consume it (opaque base + surface tint on top).
    assert "var(--elev-base" in shared, (
        "The sort popover CSS must composite over var(--elev-base, …) — without "
        "it the panel reuses the translucent --surface and reads the list "
        "beneath it on gradient/light schemes."
    )


def test_native_white_option_hack_removed():
    # The old makeSortRow forced every <option> to color:#111;background:#fff
    # (a white list ignoring the theme). That hack must be gone now that the
    # control is a themed popover.
    for path in _SORT_JS_FILES:
        src = path.read_text(encoding="utf-8")
        assert "color:#111;background:#fff" not in src, (
            f"The hardcoded white-option style is still in {path.name}. The "
            f"themed popover replaces it; remove the native-<select> remnant."
        )


# ── Surprise Me: single-source button + seed store (2026-06-17 plan U5) ───────
# The Surprise Me control is shared (per CLAUDE.md): the button factory + seed
# store live in static/shared.js, the button is rendered by the shared playback
# module, and the per-page files must not fork any of it.

PLAYBACK_JS = ROOT / "static/playback/index.js"
GUEST_APP = ROOT / "static/guest/app.js"
ADMIN_APP = ROOT / "static/admin/app.js"


def test_surprise_button_factory_is_single_source():
    shared = SHARED_JS.read_text(encoding="utf-8")
    assert shared.count("function createSurpriseButton") == 1, (
        "createSurpriseButton must be defined exactly once, in static/shared.js."
    )
    for path in (GUEST_APP, ADMIN_APP, BROWSE_JS, PLAYBACK_JS):
        src = path.read_text(encoding="utf-8")
        assert "function createSurpriseButton" not in src, (
            f"createSurpriseButton must NOT be defined in {path.name} — call the "
            f"shared factory in static/shared.js (shared.js loads first)."
        )


def test_surprise_seed_store_is_single_source():
    shared = SHARED_JS.read_text(encoding="utf-8")
    assert "function recordSurprisePick" in shared and "function getSurpriseSeed" in shared, (
        "The Surprise seed store (recordSurprisePick/getSurpriseSeed) lives in shared.js."
    )
    for path in (GUEST_APP, ADMIN_APP):
        src = path.read_text(encoding="utf-8")
        assert "function recordSurprisePick" not in src and "function getSurpriseSeed" not in src, (
            f"The Surprise seed store must not be re-defined in {path.name}."
        )


def test_browse_records_surprise_picks():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "recordSurprisePick(" in browse, (
        "static/browse/index.js must record each successful add into the Surprise "
        "seed so a later press is seeded from the browser's own picks."
    )


def test_playback_renders_surprise_button_and_posts_seed():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "createSurpriseButton(" in pb, (
        "static/playback/index.js must render the shared Surprise button in the "
        "Now-tab dock (placement C)."
    )
    assert "/api/queue/surprise" in pb, (
        "static/playback/index.js must POST the seed to /api/queue/surprise."
    )


def test_playback_renders_lyrics_contribute_link_in_reserved_slot():
    """Contribute prompt (2026-06-23 plan U4): the shared playback module renders a
    contribute link in the SAME reserved lyric slot (no UI reshape), opens it in a
    new tab, and shows it only on a confirmed miss the server flagged via
    r.contribute.url — mutually exclusive with the pill/instrumental tag."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # The anchor lives in the slot scaffold and opens safely in a new tab (R5).
    assert "np-lyrics-contribute" in pb, (
        "static/playback/index.js must render a .np-lyrics-contribute link in the "
        "reserved lyric slot."
    )
    assert 'target="_blank"' in pb and "noopener" in pb, (
        "the contribute link must open in a new tab with rel=noopener (R5 — never "
        "navigate away from the jukebox)."
    )
    # Gated on the server-provided contribute.url, and exclusive with pill/tag.
    assert "r.contribute" in pb and "contribute.url" in pb, (
        "the contribute branch must render only when the server attaches "
        "r.contribute.url (a confirmed miss with the toggle on)."
    )
    assert "!hasLyrics" in pb and "!instrumental" in pb, (
        "the contribute link must be mutually exclusive with the pill and the "
        "instrumental tag (slot one-of invariant — no reshape)."
    )


def test_surprise_pick_is_retractable_via_receipt():
    """The Surprise press must hand its append receipt to the page (onQueued) so
    the queued track gets a remove (✕), exactly like a manual add — otherwise the
    guest can't remove a track their press queued (2026-06-17 fix)."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "onQueued" in pb and "data.entry" in pb, (
        "static/playback/index.js _doSurprise must hand data.entry to cfg.onQueued; "
        "without it the surprise track has no receipt and shows no ✕."
    )
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert guest.count("onQueued") >= 2, (
        "static/guest/app.js must pass onQueued to BOTH mountBrowser and "
        "mountPlayback so surprise picks persist a receipt like manual adds."
    )


def test_surprise_ownership_survives_lost_response_via_token():
    """remove-own-surprise-after-screen-off: ownership of a surprise pick must be
    durable — proven by an owner_token reserved+persisted BEFORE the request and
    echoed by the server — so a phone that sleeps during a slow resolve (missing
    the response) can still remove its track. A receipt learned only from the
    response cannot survive that; the token can."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # _doSurprise reserves a token via config and sends it in the POST body.
    assert "reserveSurpriseToken" in pb and "owner_token" in pb, (
        "static/playback/index.js _doSurprise must reserve an owner token "
        "(cfg.reserveSurpriseToken) and send it as owner_token in the surprise POST."
    )
    guest = GUEST_APP.read_text(encoding="utf-8")
    # The guest owns the store, reserves BEFORE the request, matches by the
    # server-echoed token, and prunes it alongside receipts.
    assert "surpriseTokens" in guest and "reserveSurpriseToken:" in guest, (
        "static/guest/app.js must define the surpriseTokens store and wire "
        "reserveSurpriseToken into mountPlayback."
    )
    assert "surpriseTokens.has(" in guest and "surpriseTokens.prune(" in guest, (
        "guestRemovePlan must match rows by the echoed owner_token, and both "
        "resync paths must prune stale tokens."
    )
    # Insecure-context safety: plain-http LAN installs have no crypto.randomUUID.
    assert "getRandomValues" in guest and "randomUUID(" not in guest, (
        "Token generation must use crypto.getRandomValues (works on http LAN "
        "installs); crypto.randomUUID() is secure-context-only and must not be called."
    )


def test_surprise_token_prune_has_grace_window():
    """Regression guard for the prune-before-land race (4-reviewer finding): a
    freshly reserved token must NOT be pruned before its server row lands, or the
    feature re-breaks in its exact target window. The store stamps a reserve
    timestamp and prune keeps a token when its row is present OR it is still young."""
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert "GRACE_MS" in guest, (
        "surpriseTokens must keep reserved-but-not-yet-echoed tokens for a grace "
        "window so a queue_changed/refresh during the resolve can't prune them."
    )
    assert re.search(r"present\.has\([^\n]*\|\|[^\n]*GRACE_MS", guest), (
        "surpriseTokens.prune must keep a token when its row is present OR younger "
        "than GRACE_MS (present-or-young filter)."
    )


def test_surprise_button_has_inflight_working_state():
    """The shared control defines a distinct in-flight working state — spinner +
    a SELF-CONTAINED spin keyframe (so it animates on the admin dock too, where
    the guest-only `sentSpin` doesn't exist) (2026-06-17 plan 004 U1)."""
    shared = SHARED_JS.read_text(encoding="utf-8")
    assert ".jp-surprise-dock.working" in shared, (
        "static/shared.js must define a .jp-surprise-dock.working in-flight state."
    )
    assert "@keyframes jpSurpriseSpin" in shared, (
        "static/shared.js must define a self-contained spin keyframe, not rely on "
        "the guest template's sentSpin (the button also renders on admin)."
    )
    assert "jp-surprise-spinner" in shared, (
        "createSurpriseButton must include a spinner element for the working state."
    )


def test_surprise_inflight_lifecycle_in_playback():
    """_doSurprise drives the working state and guards against double-submit
    (2026-06-17 plan 004 U2)."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "classList.add('working')" in pb and "aria-busy" in pb, (
        "static/playback/index.js _doSurprise must enter the .working state + set "
        "aria-busy for the duration of the request."
    )
    assert "_surpriseBusy" in pb, (
        "_doSurprise must guard against double-submit while a press is in flight."
    )


def test_surprise_recent_readout_updates_live():
    """ce-debug fix: the Setup Recent-suggestions readout updates live via the
    surprise_recorded WS event, not only at Setup-open."""
    admin = ADMIN_APP.read_text(encoding="utf-8")
    assert "surprise_recorded" in admin and "renderSurpriseRecent(" in admin, (
        "static/admin/app.js must handle the surprise_recorded WS event and render "
        "the readout via the shared renderSurpriseRecent path."
    )


def test_surprise_anti_repeat_wiring():
    """Plan 005 U2: the browser sends recently-surprised ids as `exclude` and
    records each pick; the store is single-source in shared.js."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "exclude" in pb and "recordSurprised(" in pb and "getRecentSurprised(" in pb, (
        "static/playback/index.js must send getRecentSurprised() as `exclude` and "
        "record each surprise pick via recordSurprised()."
    )
    shared = SHARED_JS.read_text(encoding="utf-8")
    assert "function recordSurprised" in shared and "function getRecentSurprised" in shared, (
        "The recently-surprised store must live single-source in static/shared.js."
    )


# ── Mobile default tab → Now (2026-06-17 plan 006) ───────────────────────────
# On guest mobile the page opens on Now, not Search. The HTML keeps search-view
# as the hardcoded active default for desktop safety: the docked Now pane is a
# sibling of #browse-container, so an inactive search-view would blank the
# desktop library pane. app.js re-points to Now at load only on mobile (R1/R2).


def test_guest_mobile_defaults_to_now_tab():
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert re.search(r"!desktopMq\.matches[^\n]*switchTab\(['\"]now-view['\"]\)", guest), (
        "static/guest/app.js must default to the Now tab on mobile load — a "
        "switchTab('now-view') gated by !desktopMq.matches (2026-06-17 plan 006 U1/AE1)."
    )


def test_guest_desktop_default_safety_intact():
    guest = GUEST_APP.read_text(encoding="utf-8")
    template = GUEST_TEMPLATE.read_text(encoding="utf-8")
    assert "function handleDesktopChange" in guest and re.search(r"handleDesktopChange\(\);", guest), (
        "handleDesktopChange must remain and run at load so a desktop viewport "
        "lands on search-view (the docked-Now library pane must not be blank) — AE2."
    )
    assert re.search(r'class="tab active"[^>]*data-view="search-view"', template), (
        "The guest template must keep class=\"tab active\" on the search-view tab "
        "as the desktop-safe hardcoded default."
    )


def test_guest_tab_default_not_persisted():
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert not re.search(r"(localStorage|sessionStorage)[^\n]*(tab|view)", guest, re.I), (
        "The mobile Now default must not introduce tab/view persistence (R4) — it "
        "is recomputed each load, not remembered."
    )


def test_browsehandle_declared_before_mobile_now_default():
    """Regression (2026-06-17): the load-time mobile default switchTab('now-view')
    must run only AFTER `let browseHandle` has been declared. switchTab reads
    browseHandle; if the default call precedes the declaration, browseHandle is in
    the Temporal Dead Zone and switchTab throws a ReferenceError at module load —
    which on mobile aborts the rest of guest/app.js (mountPlayback, mountBrowser,
    mountAppearance all never run), breaking the Surprise button, the nudge, the
    appearance gear, Search, and Browse. Desktop is unaffected (the call is gated
    !desktopMq.matches). TDZ is a runtime error, so the order pin is the only
    structural guard the (JS-runtime-less) test suite can offer."""
    guest = GUEST_APP.read_text(encoding="utf-8")
    decl = guest.find("let browseHandle")
    call = guest.find("switchTab('now-view')")
    assert decl != -1 and call != -1, (
        "expected both `let browseHandle` and switchTab('now-view') in guest/app.js"
    )
    assert decl < call, (
        "`let browseHandle` must be declared BEFORE the load-time mobile "
        "switchTab('now-view') default — otherwise switchTab reads browseHandle in "
        "the Temporal Dead Zone and throws at load, aborting all mobile init."
    )


# ── Idle "add music" nudge in the shared Now view (2026-06-17 plan 006 U2) ────
# The nudge is rendered by the shared playback module, gated on no-current-track
# AND empty-queue AND a top-level onFindMusic callback (guest → Search; admin
# none). It is a <button> (a11y), explicitly hidden when a track plays (not just
# "not emitted"), and hidden on desktop via CSS.

QUEUE_CSS = ROOT / "static/playback/queue.css"


def test_guest_wires_find_music_to_search_tab():
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert re.search(r"onFindMusic:\s*\(\)\s*=>\s*switchTab\(['\"]search-view['\"]\)", guest), (
        "static/guest/app.js must pass a top-level onFindMusic callback into "
        "mountPlayback wired to switchTab('search-view') (2026-06-17 plan 006 U2/AE3)."
    )


def test_playback_renders_nudge_button_bound_to_callback():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # The nudge is a <button> (accessible affordance), not a div/span/a.
    assert re.search(r'<button[^>]*class="np-nudge[ "]', pb), (
        "static/playback/index.js must render the idle nudge as a <button "
        'class="np-nudge"> (keyboard/screen-reader accessible), not a div/span/a.'
    )
    # Click is bound to the page-supplied callback.
    assert "cfg.onFindMusic" in pb, (
        "The nudge must invoke cfg.onFindMusic (the page-supplied 'add music' "
        "action) — guest routes it to Search; admin supplies none (R3)."
    )


def test_playback_nudge_gated_on_no_track_and_empty_queue():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # Gate references BOTH no-current-track and empty-queue (R5/AE3) and the
    # callback presence (R3).
    assert re.search(r"cfg\.onFindMusic\s*&&\s*!_hasTrack\s*&&\s*_queueLen\s*===\s*0", pb), (
        "The nudge gate must require onFindMusic AND no current track AND an empty "
        "queue — a queued-but-not-playing state must NOT show 'add music' (R5/AE3)."
    )


def test_playback_nudge_hidden_when_track_plays():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # applyNowPlaying must explicitly re-evaluate the nudge (the scaffold is built
    # once, so "not emitted on the playing branch" would leave a stale nudge).
    assert re.search(r"_hasTrack = true;\s*\n\s*_updateNudge\(\)", pb), (
        "applyNowPlaying must call _updateNudge() after setting _hasTrack so a "
        "track starting after an idle period hides the nudge (AE4) — the scaffold "
        "is built once, so explicit hide is required, not branch-skipping."
    )


def test_nudge_hidden_on_desktop_via_css():
    css = QUEUE_CSS.read_text(encoding="utf-8")
    assert re.search(r"@media \(min-width:\s*960px\)\s*\{[^}]*\.np-nudge[^}]*display:\s*none", css), (
        "static/playback/queue.css must hide .np-nudge at >=960px — on desktop the "
        "Now pane is docked beside a visible Search pane, so the nudge is redundant."
    )
    # The explicit [hidden] rule is required (author display:block out-ranks UA [hidden]).
    assert re.search(r"\.np-nudge\[hidden\]\s*\{\s*display:\s*none", css), (
        ".np-nudge[hidden] must force display:none — without it the toggle no-ops, "
        "since .np-nudge's own display:block out-ranks the UA [hidden] rule."
    )


# ── Genre/Year chip + "Show More" theme gloss (2026-06-17) ───────────────────
# Before: Show More had no CSS (raw browser button); genre/year chips were forked
# between templates — guest hovered to flat --accent, admin hovered only to
# --surface (no accent). Consolidated into the shared static/browse/rail.css with
# a gradient-gloss treatment (hover lights accent, :active fills --accent-grad,
# Show More is a gradient pill). These pins lock single-source + the themed look.

RAIL_CSS = ROOT / "static/browse/rail.css"


def test_show_more_button_is_themed():
    """2026-06-18 rework: Show More is now a quiet GHOST button (surface chip +
    accent border/text), NOT the prior full --accent-grad fill. Still themed via
    --accent-ui / --surface2 so a scheme switch re-colors it."""
    css = RAIL_CSS.read_text(encoding="utf-8")
    rule = re.search(r"\.show-more-btn\s*\{([^}]*)\}", css)
    assert rule, ".show-more-btn must be styled in the shared rail.css."
    body = rule.group(1)
    assert "--accent-grad" not in body, (
        ".show-more-btn must NOT fill with --accent-grad — the 2026-06-18 ghost "
        "rework dropped the loud gradient pill for a quiet surface chip."
    )
    assert re.search(r"background:\s*var\(--surface2", body) and re.search(r"border:[^;]*--accent-ui", body), (
        ".show-more-btn must be a ghost button: var(--surface2) background with an "
        "--accent-ui border + text (the calm secondary-action treatment)."
    )


def test_chip_states_single_source_and_glossed():
    css = RAIL_CSS.read_text(encoding="utf-8")
    assert ".genre-chip:hover" in css and ".year-chip:hover" in css, (
        "Genre/year chip hover states must live in the shared rail.css so guest "
        "and admin theme identically (single source)."
    )
    # The click (:active) state fills with the scheme gradient — the chosen gloss.
    assert re.search(r"\.genre-chip:active,\s*\.year-chip:active\s*\{[^}]*--accent-grad", css), (
        "Chip :active (clicked) must fill with --accent-grad (Variant B gloss)."
    )
    # Hover routes through --accent-ui (not a flat --accent swap).
    assert re.search(r"\.genre-chip:hover,\s*\.year-chip:hover\s*\{[^}]*--accent-ui", css), (
        "Chip hover must light --accent-ui per the themed treatment."
    )


def test_chip_css_not_forked_in_templates():
    guest = GUEST_TEMPLATE.read_text(encoding="utf-8")
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert ".genre-chip {" not in guest and ".genre-chip:hover" not in guest, (
        "Guest template must not define .genre-chip rules — they live in the shared "
        "rail.css now (single source for both pages)."
    )
    assert ".admin-shell .genre-chip" not in admin and ".admin-shell .year-chip" not in admin, (
        "Admin template must not fork .genre-chip/.year-chip styling — the shared "
        "rail.css themes both pages (the old admin --surface-only hover is gone)."
    )


# ── Artist → All Songs (2026-06-17 plan 007) ─────────────────────────────────
# The All Songs drill lives single-source in the shared browse module; these pins
# lock the seven orders, the song-level (cross own/appears) dedup, the Popular
# availability gate, the local-plays Most Played source, and dups-in-By-Release.


def test_all_songs_view_single_source_in_browse():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "function showAllSongs" in browse and "function _allSongsEntry" in browse, (
        "All Songs view + entry control live in the shared static/browse/index.js "
        "(so both guest and admin get it)."
    )
    assert re.search(r"/api/browse/artists/\$\{[^}]+\}/songs", browse), (
        "showAllSongs must fetch the /songs endpoint."
    )
    # Reuses the shared renderer + sort control, not a forked builder.
    assert "createSortControl(" in browse and "makeTrackRow(" in browse, (
        "All Songs must reuse createSortControl + the shared track-row renderer."
    )


def test_all_songs_offers_seven_orders():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    for v in ("'popular'", "'release'", "'az'", "'za'", "'earliest'", "'latest'", "'plays'"):
        assert v in browse, f"All Songs sort order {v} missing from ALL_SONGS_ORDERS."


# ── Queue-end rework (2026-06-21 plan U5) ────────────────────────────────────


def test_queue_end_radios_replaced():
    """Stop / Popular Random / Full Random present; legacy Shuffle/Repeat gone."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'value="stop"' in html
    assert 'value="popular_random"' in html
    assert 'value="full_random"' in html
    assert 'value="shuffle"' not in html
    assert 'value="repeat"' not in html


def test_queue_end_has_info_tooltips_and_controls():
    """Both random modes carry an info (ⓘ) tooltip; the threshold field, its row,
    and the length-limit checkbox exist."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert html.count("&#9432;") >= 2  # ⓘ on Popular Random + Full Random
    assert 'title="When the queue runs dry' in html
    assert 'id="popular-random-threshold"' in html
    assert 'id="popular-threshold-row"' in html
    assert 'id="queue-end-length-limit"' in html


def test_admin_js_wires_queue_end_settings():
    """admin app.js loads/saves the queue-end settings."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert "popular_random_threshold" in js
    assert "queue_end_length_limit" in js


def test_popular_threshold_never_dimmed_or_disabled():
    """Spec correction (2026-06-24): the popularity-threshold field is ALWAYS
    fully enabled — never greyed out or disabled based on the selected Queue-end
    mode (reverses the 2026-06-21 dim+disable treatment). The
    '(applies to Popular Random)' note stays as a plain, always-visible hint."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    # The scope note is still present (now a plain field-note, not a hover-only hint).
    assert "applies to Popular Random" in html
    # No mode-gated dim/disable wiring remains for the popular-threshold row.
    assert "popular-threshold-row" not in js, (
        "the popular-threshold row must no longer be dimmed/disabled from JS"
    )
    assert "#popular-threshold-row.is-inactive" not in html, (
        "the popular-threshold dim CSS must be removed"
    )
    assert "popular-threshold-hint" not in html, (
        "the hover-only hint span was replaced by an always-visible field-note"
    )


def test_info_circles_are_clickable_buttons():
    """2026-06-24: every ⓘ info circle is a real <button type="button"> (not a
    bare span nested in a label), and admin/app.js calls preventDefault on .info-i
    clicks so showing help never toggles the option it sits inside."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    # The ⓘ glyph now lives in buttons, never in spans.
    assert '<button type="button" class="info-i"' in html
    assert "&#9432;</span>" not in html, "info circles must not be plain spans anymore"
    assert html.count("&#9432;</button>") >= 2
    # The click handler guards against toggling the attached control.
    assert ".info-i" in js
    assert "preventDefault" in js


def test_limit_random_length_lives_in_surprise_me_below_filter():
    """2026-06-24: the 'Limit random length' checkbox moved out of Queue & playback
    into Surprise Me, positioned just below the 'Random length filter' row it
    refers to (so a top-down reader meets the filter before the toggle that scopes
    it)."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    filter_pos = html.index("random-min-seconds")
    toggle_pos = html.index('id="queue-end-length-limit"')
    surprise_pos = html.index(">Surprise Me<")
    browse_pos = html.index("Browse &amp; appearance")
    # The toggle sits after the length filter…
    assert filter_pos < toggle_pos, "Limit random length must follow Random length filter"
    # …and within the Surprise Me section (between its subhead and the next one).
    assert surprise_pos < toggle_pos < browse_pos, (
        "Limit random length must live in the Surprise Me section"
    )


def test_most_played_shows_in_guest_experience():
    """2026-06-24: the 'Most Played shows' leaderboard-size field moved from Queue
    & playback to the Guest experience section (it's a guest-facing display count)."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    guest_pos = html.index(">Guest experience<")
    mp_pos = html.index('id="most-played-display-limit"')
    assert mp_pos > guest_pos, "Most Played shows must live under Guest experience"


def test_guest_count_fields_use_inline_prose():
    """2026-06-24: 'Show N upcoming tracks to guests' became inline prose with the
    number as a field in the sentence — 'Show [field] upcoming tracks to guests' —
    so the count reads in context. Same for history."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert "upcoming tracks to guests." in html
    assert "history tracks to guests." in html
    # The inputs keep their stable ids (the API/JS contract is unchanged).
    assert 'id="guest-n"' in html
    assert 'id="guest-m"' in html
    # The old flat label form is gone.
    assert "Show N upcoming tracks to guests" not in html
    assert "Show M history tracks to guests" not in html


def test_lyrics_body_resets_scroll_to_top_on_render():
    """2026-06-21: a freshly-rendered lyrics body starts at the top — resets the
    body scrollTop and _activeLine — so a new track doesn't inherit the previous
    track's bottom scroll. Single-source in the shared playback module."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    start = pb.index("function _renderLyricsBody")
    end = pb.index("function _updateActiveLine", start)
    region = pb[start:end]
    assert "scrollTop = 0" in region, (
        "_renderLyricsBody must reset the lyrics body scroll to the top on render"
    )
    assert "_activeLine = -1" in region, (
        "_renderLyricsBody must reset _activeLine so the active-line auto-scroll "
        "re-applies after a rebuild (re-expand / late load settle on the active line)"
    )


# ── Search filter-tab scroll memory (2026-07-01 ce-debug) ────────────────────
# Switching filter tabs within a search rebuilt #search-results in place but
# never touched the scroller. On guest the scroller is the ANCESTOR (#content),
# not #search-results itself, so clearing the child's innerHTML left the
# ancestor's scrollTop untouched — an unvisited tab opened mid-list at the prior
# tab's depth. Fix: per-filter scroll memory keyed by filter name — capture the
# outgoing tab's depth before the rebuild, land the incoming tab at its
# remembered depth or the top (|| 0) if it was never scrolled, and reset on each
# new query. Same inherited-scroll family as the lyrics-body reset above; no JS
# runtime in this suite, so these are static-source pins.


def test_search_filter_tab_scroll_memory():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "_searchTabScroll" in browse, (
        "static/browse/index.js must keep a per-filter scroll store "
        "(_searchTabScroll) so search filter tabs don't share one scroll position."
    )
    # Isolate the filter-tab click wiring inside _wireSearch.
    start = browse.index("function _wireSearch")
    end = browse.index("async function doSearch", start)
    region = browse[start:end]
    # Capture the OUTGOING tab's depth before the in-place rebuild…
    assert re.search(r"_searchTabScroll\[[^\]]+\]\s*=\s*[^\n]*scrollTop", region), (
        "the filter-tab handler must capture the outgoing tab's scrollTop into "
        "_searchTabScroll before re-rendering."
    )
    # …and land the INCOMING tab at its remembered depth or the top (|| 0) — an
    # unvisited tab must start at the top, not inherit the prior tab's scroll.
    assert re.search(r"scrollTop\s*=\s*_searchTabScroll\[[^\]]+\]\s*\|\|\s*0", region), (
        "the filter-tab handler must restore _searchTabScroll[incoming] || 0 so "
        "a never-scrolled tab opens at the top (not the prior tab's depth)."
    )
    # Resolve the scroller generically so the fix works on guest (ancestor
    # #content) AND admin (#search-results is its own overflow:auto scroller).
    assert "_scrollOwner(" in region, (
        "the filter-tab handler must resolve the scroller via _scrollOwner so the "
        "fix covers both guest (ancestor scroller) and admin (self scroller)."
    )
    # A new query resets the per-tab memory — tabs don't inherit a prior search.
    ds_start = browse.index("async function doSearch")
    ds_end = browse.index("\n  function ", ds_start)
    ds_region = browse[ds_start:ds_end]
    assert re.search(r"_searchTabScroll\s*=\s*\{\}", ds_region), (
        "doSearch must reset _searchTabScroll = {} so a new query starts every "
        "filter tab fresh at the top."
    )


# ── Search filter-tab bar: single-source, opaque, docked (2026-07-02 ce-debug) ─
# The filter-tab bar was forked across both templates — guest wrapped input+tabs
# in a sticky #search-bar backed by var(--bg) (bleeds on translucent/gradient
# schemes); admin had NO wrapper and NO sticky, plus its own .admin-shell tab
# rules. It now lives single-source in rail.css as an opaque (var(--elev-base)),
# sticky, top-docked bar, with the identical #search-bar wrapper markup on both
# pages (CLAUDE.md shared-UI standard).


def test_search_filter_bar_single_source_and_docked():
    rail = RAIL_CSS.read_text(encoding="utf-8")
    guest = GUEST_TEMPLATE.read_text(encoding="utf-8")
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")

    # Shared rule: a sticky bar docked to the top with an OPAQUE backing.
    m = re.search(r"#search-bar\s*\{([^}]*)\}", rail)
    assert m, "#search-bar must be styled in the shared static/browse/rail.css."
    body = m.group(1)
    assert "position: sticky" in body and "top: 0" in body, (
        "#search-bar must be a bar docked to the top (position: sticky; top: 0)."
    )
    assert "var(--elev-base" in body and "var(--bg)" not in body, (
        "#search-bar must back with the opaque var(--elev-base), NOT var(--bg) — "
        "var(--bg) is a gradient/translucent on some schemes and lets scrolled "
        "results bleed through the docked bar (the 2026-07-02 overlay bug)."
    )
    # The sticky bar must NOT be forced transparent by a .browse-surface override
    # (guest-only — only guest's #browse-container carries .browse-surface). That
    # let scrolled results bleed through the docked bar on guest while admin looked
    # fine (2026-07-02 ce-debug part 2). Only the NON-sticky .wayfind-bar may be
    # transparent.
    assert ".browse-surface #search-bar" not in rail, (
        "rail.css must not force .browse-surface #search-bar transparent — #search-bar "
        "is position:sticky, so a transparent backing lets scrolled results bleed "
        "through the docked bar on guest. Keep it opaque; only .wayfind-bar (non-sticky) "
        "stays transparent."
    )
    assert "#search-filter-tabs" in rail and ".filter-tab.active" in rail, (
        "#search-filter-tabs and .filter-tab(.active) must be single-source in rail.css."
    )
    # Neither template re-forks the bar or the tab styling.
    for name, src in (("guest", guest), ("admin", admin)):
        assert "#search-bar {" not in src, (
            f"{name} template must not re-style #search-bar — it lives in rail.css now."
        )
        assert "#search-filter-tabs {" not in src and ".filter-tab {" not in src, (
            f"{name} template must not fork #search-filter-tabs/.filter-tab styling."
        )
    assert ".admin-shell .filter-tab" not in admin and ".admin-shell #search-filter-tabs" not in admin, (
        "the admin template's forked .admin-shell filter-tab rules must be removed."
    )
    # Both pages mount the identical wrapper: #search-bar contains the tabs, above
    # #search-results.
    for name, src in (("guest", guest), ("admin", admin)):
        bar = src.find('id="search-bar"')
        assert bar != -1, f"{name} template must wrap search chrome in #search-bar."
        wrapper = src[bar:src.index('id="search-results"', bar)]
        assert 'id="search-filter-tabs"' in wrapper, (
            f"{name}: #search-bar must wrap #search-filter-tabs (identical markup both pages)."
        )


def test_all_songs_popular_gated_when_unavailable():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "popular_available" in browse, "All Songs must read popular_available."
    assert re.search(r"v === 'popular'\s*&&\s*!popAvail", browse), (
        "Popular must render as a disabled-but-visible sort option when the artist "
        "has no popularity data (R7)."
    )


def test_all_songs_groups_by_song_across_own_appears():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "function _groupSongs" in browse, "song-level grouping helper required."
    # A song is Own if ANY copy is own — the fix that makes a hit on a studio
    # album + an appears-on comp render exactly once in Own (R9/AE3).
    assert re.search(r"isOwn\s*=\s*true", browse) and "filter(s => s.isOwn)" in browse, (
        "Flat sorts must group by song across the own/appears boundary (not per "
        "release), so a straddling song appears once."
    )


def test_all_songs_most_played_uses_summed_local_plays():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert re.search(r"mode === 'plays'", browse) and "b.plays - a.plays" in browse, (
        "Most Played orders by summed local play counts (not Plex viewCount)."
    )


def test_all_songs_by_release_keeps_dups_via_shared_renderer():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "_renderAllSongsByRelease" in browse and re.search(r"renderTracksDeduped\(tracks, host", browse), (
        "By Release renders each release's tracks via the shared dedup renderer, "
        "preserving duplicates across releases."
    )


# ── Now Playing → Lyrics (2026-06-17 plan 008) ───────────────────────────────
# The lyric panel lives single-source in the shared playback module so guest,
# admin, and the desktop docked pane all get it (CLAUDE.md shared-UI standard).
# These pins lock: the pill + inline expand/collapse, the available/instrumental
# gating, the race guard (track_id capture/compare — the only thing that catches
# a stale fetch after a rapid skip), the shared CSS residence, and the U4
# karaoke highlight riding the existing position tick (no second clock).


def test_lyrics_panel_single_source_in_playback():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # Pill + expand/collapse wired in the shared module (AE5/R5/R6).
    assert re.search(r'<button[^>]*class="np-lyrics-pill"', pb), (
        "static/playback/index.js must render the quiet '♪ Lyrics' pill as a "
        "<button class=\"np-lyrics-pill\"> (keyboard/screen-reader accessible)."
    )
    assert "_lyricsExpanded = true" in pb and "_lyricsExpanded = false" in pb, (
        "The pill must expand (_lyricsExpanded=true) and the collapse control "
        "must collapse (_lyricsExpanded=false) the inline panel (R6/AE5)."
    )
    # The fetch lives in the shared module; the lyric render must NOT be forked
    # into the per-page files (shared-UI standard).
    assert re.search(r"/api/lyrics\?track_id=", pb), (
        "static/playback/index.js must fetch GET /api/lyrics?track_id=… (R1/R2)."
    )
    for path in (GUEST_APP, ADMIN_APP):
        src = path.read_text(encoding="utf-8")
        assert "/api/lyrics" not in src and "np-lyrics" not in src, (
            f"Lyric fetch/render must not be forked into {path.name} — it lives "
            f"in the shared static/playback/index.js (CLAUDE.md shared-UI standard)."
        )


def test_lyrics_gated_on_available_and_instrumental():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # The render derives availability from the result and only shows the button
    # for real lyrics; a miss leaves the reserved slot empty (see reserved-slot test).
    assert re.search(r"r\s*&&\s*r\.available", pb) and "hasLyrics" in pb, (
        "The lyric render must derive `available` from the result and gate the "
        "button on hasLyrics (available && !instrumental) (R8/AE3)."
    )
    # AE4/R9: an instrumental result renders the static indicator tag.
    assert "instrumental" in pb and re.search(r'class="np-lyrics-tag"', pb), (
        "An instrumental result must render the '♪ Instrumental' indicator "
        "(.np-lyrics-tag), not the expandable button (R9/AE4)."
    )


def test_lyrics_slot_is_reserved_so_now_view_never_reflows():
    """2026-06-18 reserved-slot redesign (Option A), refined: the lyric slot holds
    a fixed height for the WHOLE time the now-view exists — including when nothing
    is playing (the slot is just empty). So the now-view never reflows mid-song
    (button/tag fades into held space) NOR on idle↔playing transitions. The wrapper
    must NOT be hidden on idle — only the button/tag/panel toggle inside it."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "_lyrEls.root.hidden = false" in pb, (
        "_renderLyrics must keep the lyric wrapper shown (reserved slot) even when "
        "nothing is playing — only the inner button/tag/panel toggle."
    )
    assert not re.search(r"_lyrEls\.root\.hidden = true", pb), (
        "_renderLyrics must NOT hide the lyric wrapper on idle — hiding it collapses "
        "the reserved slot and reflows the now-view on idle↔playing transitions "
        "(the 2026-06-18 'reserve the space when nothing is playing' fix)."
    )
    css = QUEUE_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.np-lyrics-slot\s*\{[^}]*min-height", css), (
        ".np-lyrics-slot must reserve a fixed min-height so searching / found / "
        "instrumental / miss / idle all occupy the same space (no reflow)."
    )


def test_lyrics_button_is_surprise_me_width_twin():
    """Design pick: the Lyrics button is a full-width inset bar matching the
    Surprise Me dock (width: 100% inside the inset slot)."""
    css = QUEUE_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.np-lyrics-pill\s*\{[^}]*width:\s*100%", css), (
        "The Lyrics button must be a width-twin of the Surprise Me dock (full-"
        "width inset bar) per the 2026-06-18 design pick."
    )


def test_seek_bar_inset_matches_buttons():
    """2026-06-18 UI rework: the seek bar (#np-progress) is inset .75rem so it's
    flush with the Lyrics slot + Surprise Me dock, on both guest and admin."""
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        rule = re.search(r"#np-progress\s*\{([^}]*)\}", src)
        assert rule, f"#np-progress rule missing in {tmpl.name}"
        body = rule.group(1)
        assert ".75rem" in body, (
            f"#np-progress in {tmpl.name} must be inset .75rem (flush with the "
            f"Lyrics slot + Surprise Me dock)."
        )
        assert not re.search(r"padding:\s*0\s+1rem", body), (
            f"#np-progress in {tmpl.name} must not keep the old 1rem inset."
        )


def test_volume_and_kebab_use_gradient():
    """2026-06-18 UI rework: the volume slider fill and kebab hover/active fill
    with --accent-grad (the seek bar + chips already do). Fills only — flat accent
    text/borders unchanged."""
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    guest = GUEST_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(r"#volume-slider::-webkit-slider-runnable-track\s*\{[^}]*--accent-grad", admin), (
        "The admin volume slider must use a --accent-grad fill track (custom range), "
        "not the flat native accent-color."
    )
    assert re.search(r"\.kebab-btn:active\s*\{[^}]*--accent-grad", guest), (
        "Guest .kebab-btn:active must fill with --accent-grad."
    )
    assert re.search(r"\.admin-shell \.kebab-btn:hover\s*\{[^}]*--accent-grad", admin), (
        "Admin .kebab-btn:hover must fill with --accent-grad."
    )


def test_volume_snap_buttons_wired():
    """2026-08-04 volume rework U2: ±5% nudge buttons flank the admin volume
    slider, snap in the pressed direction via integer-percent math, and REUSE
    the slider's input pipeline (synthetic dispatch) instead of growing a
    second write path. Buttons disable at the bounds (U1 mockup pick)."""
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert 'id="vol-down"' in admin and 'id="vol-up"' in admin, (
        "The admin controls row must carry the vol-down / vol-up nudge buttons."
    )
    assert 'aria-label="Volume down"' in admin and 'aria-label="Volume up"' in admin, (
        "Nudge buttons must carry accessible labels (transport-button pattern)."
    )
    assert ".vol-btn:disabled" in admin, (
        "The at-bound treatment is DISABLED (U1 pick) — the template must style it."
    )
    assert "function _volSnap" in js and "function _volSyncButtons" in js, (
        "admin app.js must define the snap + bounds-sync helpers."
    )
    assert "dir > 0 ? Math.floor(p / 5) + 1 : Math.ceil(p / 5) - 1" in js, (
        "Snap must round to the nearest multiple of 5 in the pressed direction "
        "(exact pairing pinned — a swapped ceil/floor would still contain both "
        "substrings individually)."
    )
    assert "dispatchEvent(new Event('input'))" in js, (
        "Button writes must reuse the slider input pipeline via synthetic "
        "dispatch — label/fill/echo-stamp/debounce live there."
    )
    assert js.count("'/admin/playback/volume'") == 2, (
        "Exactly one GET + one POST call site for the volume endpoint — the "
        "nudge buttons must not add a parallel write path."
    )


def test_volume_orientation_setting_wired():
    """2026-08-04 volume rework U3: the volume_orientation setting reaches every
    layer — Settings-form radios, admin JS hydrate/save + data-attribute apply,
    and the vertical (docked right rail, rotated-input) CSS variant."""
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert 'name="volume-orientation"' in admin, (
        "Setup → Settings must carry the volume-orientation radio pair."
    )
    assert 'body[data-vol-orient="vertical"]' in admin, (
        "The vertical render variant must be a data-attribute CSS switch "
        "(one render path, no JS fork)."
    )
    assert re.search(r'data-vol-orient="vertical"\][^{]*\.vol-group', admin), (
        "Vertical must dock the .vol-group (right-rail mockup pick)."
    )
    assert "rotate(-90deg)" in admin, (
        "Vertical uses the rotated-horizontal-input technique (U1 pick: scheme "
        "gradient runs along the bar; arrow keys keep their natural mapping)."
    )
    assert "s.volume_orientation" in js, (
        "admin app.js must hydrate the volume_orientation key in loadSettings."
    )
    # The write site moved off the Save collector on 2026-10-05 (save-model U2):
    # the radio pair commits on change through the shared helper. Both halves
    # still have to exist — either alone regresses — so this asserts the new
    # write site rather than dropping the check with the old one.
    assert "body.volume_orientation" not in js, (
        "volume_orientation commits on change; the Save collector must not also "
        "send it, or a Save press would revert a commit made since page load."
    )
    assert "'volume-orientation', 'volume_orientation'" in js, (
        "volume_orientation must be registered in the commit-on-change helper."
    )
    assert "dataset.volOrient" in js, (
        "admin app.js must apply the orientation as the body data-attribute "
        "(at load and on commit success)."
    )


def test_release_subtitle_links_and_kebab_parity():
    """2026-06-20 release-view redesign: the artist + year under the cover are
    accent name-links (artist once, here; year drills its releases via
    browseToYear), and the release-aside kebab is full-art-width on BOTH
    breakpoints — mobile matches desktop's bar, not a small square."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "nl-year" in browse and "nl-artist" in browse, (
        "showAlbumTracks must render the release subtitle artist + year as "
        ".nl-artist / .nl-year name-links."
    )
    assert re.search(r"async function browseToYear", browse), (
        "static/browse/index.js must define browseToYear (the year-drill helper)."
    )
    assert "browseToYear(" in browse, (
        "the release subtitle year link must call browseToYear."
    )
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        # Accent-at-rest, scoped to the release subtitle (list rows stay muted).
        assert re.search(r"\.ra-htitle \.s \.name-link\s*\{[^}]*--accent", src), (
            f"{tmpl.name}: release subtitle .name-link must be accent-colored at rest."
        )
        # Kebab width == cover width at each breakpoint (the full-art-width bar).
        cover_mobile = re.search(r"\.ra-cover\s*\{[^}]*width:\s*(\d+)px", src)
        kebab_mobile = re.search(r"\.release-aside \.kebab-btn\s*\{[^}]*width:\s*(\d+)px", src)
        assert cover_mobile and kebab_mobile and cover_mobile.group(1) == kebab_mobile.group(1), (
            f"{tmpl.name}: mobile .release-aside .kebab-btn width must match the cover "
            "(standardize desktop's full-art-width bar onto mobile)."
        )
        cover_desktop = re.search(r"\.release-aside \.ra-cover\s*\{[^}]*width:\s*(\d+)px", src)
        kebab_desktop = re.findall(r"\.release-aside \.kebab-btn\s*\{[^}]*width:\s*(\d+)px", src)
        assert cover_desktop and len(kebab_desktop) >= 2 and kebab_desktop[-1] == cover_desktop.group(1), (
            f"{tmpl.name}: desktop .release-aside .kebab-btn width must match the desktop cover width."
        )


def test_release_header_uses_album_artist_and_va_is_non_navigable():
    """2026-08-10 long-titles/VA plan U2: the release drill-in header attributes
    the album by its OWN artist (album_artist), not the first track's performer,
    and renders a Various Artists comp as a non-navigable .name-link-self label
    (dimmed), never an accent .nl-artist link. One shared code path = guest +
    admin parity; both templates already define .name-link-self."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "a0.album_artist" in browse, (
        "showAlbumTracks must source the header artist from a0.album_artist "
        "(the U1 serializer field), not the first track's performer."
    )
    assert re.search(r"===\s*['\"]various artists['\"]", browse), (
        "showAlbumTracks must detect Various Artists (case-normalized) to gate "
        "the non-navigable header treatment."
    )
    assert "name-link-self" in browse, (
        "the VA header branch must render 'Various Artists' as a non-navigable "
        ".name-link-self label, not an accent .nl-artist link."
    )
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        assert ".name-link-self" in src, (
            f"{tmpl.name}: must define .name-link-self (non-navigable label style)."
        )


def test_album_row_kebab_omits_go_to_artist_for_va():
    """2026-08-10 long-titles/VA plan U3: the album-row kebab (_albumKebabItems)
    must not offer 'Go to artist' for a Various Artists comp — album.artist is
    'Various Artists' there, a non-navigable label; the entry would otherwise
    fire a dead browseToArtist('Various Artists')."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    m = re.search(r"function _albumKebabItems\b.*?\n  \}", browse, re.S)
    assert m, "static/browse/index.js must define _albumKebabItems."
    body = m.group(0)
    assert re.search(r"album\.artist[^\n]*various artists", body, re.I), (
        "_albumKebabItems must gate the 'Go to artist' entry behind a Various "
        "Artists check so VA rows omit it (no dead browseToArtist nav)."
    )


def test_dense_titles_clamp_two_lines_and_drill_header_wraps():
    """2026-08-10 long-titles plan U4/U5: dense title surfaces (.list-title,
    .tile-title, .qi-title) clamp to 2 lines instead of a 1-line ellipsis
    dead-end, and the focal drill-in header (.ra-htitle .t) wraps in full. Both
    templates must carry the treatment — shared renderers, one behavior on both
    pages. Track rows reuse .list-title, so they clamp via the same rule."""
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        for cls in ("list-title", "tile-title", "qi-title"):
            m = re.search(rf"\.{cls} \{{[^}}]*\}}", src)
            assert m, f"{tmpl.name}: no rule found for .{cls}"
            block = m.group(0)
            assert "-webkit-line-clamp: 2" in block and "nowrap" not in block, (
                f"{tmpl.name}: .{cls} must 2-line-clamp (no nowrap) for long titles."
            )
        rah = re.search(r"\.ra-htitle \.t \{[^}]*\}", src)
        assert rah and "white-space: normal" in rah.group(0) and "nowrap" not in rah.group(0), (
            f"{tmpl.name}: .ra-htitle .t must wrap in full (white-space:normal, no clamp)."
        )


def test_now_playing_title_marquee_motion_gated():
    """2026-08-10 long-titles plan U6: the Now Playing title marquees a long
    title (JS-measured overflow → --mq-shift + .overflowing). The scrolling text
    lives in an aria-hidden inner span while .np-title carries the aria-label; the
    rAF handle is module-scoped and cancelled on every title change (timer
    hygiene); motion is gated by prefers-reduced-motion in both JS and CSS, with a
    full-wrap static fallback. Both templates carry the CSS (parity)."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "_applyNpTitle" in pb, "the playback module must route the NP title through _applyNpTitle."
    assert "np-title-tt" in pb and "aria-hidden" in pb and "aria-label" in pb, (
        "the scrolling inner span must be aria-hidden and .np-title must carry the full title as aria-label."
    )
    assert "_npMqRaf" in pb and "cancelAnimationFrame(_npMqRaf)" in pb, (
        "the marquee rAF handle must be module-scoped and cancelled on every title change."
    )
    assert "prefers-reduced-motion" in pb, "the JS must skip animating under prefers-reduced-motion."
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        assert "@keyframes npMarquee" in src, f"{tmpl.name}: must define the npMarquee keyframe."
        assert re.search(r"reduce\)\s*\{\s*\.np-title \{ white-space: normal", src), (
            f"{tmpl.name}: reduced-motion must fall back to a full-wrap .np-title (white-space:normal)."
        )


def test_track_subtitle_omits_redundant_album_and_clamps():
    """2026-08-10 tracklist-subtitle overflow: a track row inside its own album
    drill-in must NOT repeat the album in its subtitle (redundant, and a very
    long title like Fiona Apple's "When the Pawn…" walls the list), and .list-sub
    must clamp to one line so no long artist/album ever wraps unbounded. The
    album stays in flat/search/All-Songs views where it is meaningful."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    m = re.search(r"function _trackSubHtml\b.*?\n  \}", browse, re.S)
    assert m, "static/browse/index.js must define _trackSubHtml."
    assert "currentAlbumId" in m.group(0), (
        "_trackSubHtml must omit the album when ctx.currentAlbumId is set "
        "(the row is already inside that album's drill-in)."
    )
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        m2 = re.search(r"\.list-sub \{[^}]*\}", src)
        assert m2 and "nowrap" in m2.group(0) and "text-overflow: ellipsis" in m2.group(0), (
            f"{tmpl.name}: .list-sub must clamp to one line (nowrap + ellipsis)."
        )


def test_release_kebab_navigation():
    """2026-06-20 release-kebab-nav: the detail-view header kebab gains Go to
    artist(s) + Go to year. Single artist = one entry; a compilation (>1 distinct
    track performer) lists several inline + a 'More artists…' submenu. Performers
    + year are captured per-trigger in showAlbumTracks and reuse the shipped
    browseToArtist / browseToYear helpers. Shared module = guest + admin parity."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    # The distinct-performers helper exists.
    assert re.search(r"function _distinctPerformers\s*\(", browse), (
        "static/browse/index.js must define _distinctPerformers (compilation "
        "performer list, ordered by track count)."
    )
    # showAlbumTracks captures performers + year on the trigger button.
    assert "overflowBtn._artists" in browse and "overflowBtn._year" in browse, (
        "showAlbumTracks must capture _artists + _year on the overflow trigger "
        "button (per-button capture idiom, like _sources)."
    )
    # The header-kebab builder wires the new entries.
    menu = re.search(r"function showOverflowMenu\b.*?\n  \}", browse, re.S)
    assert menu, "showOverflowMenu must exist."
    body = menu.group(0)
    assert "Go to artist" in body and "browseToArtist(" in body, (
        "showOverflowMenu must add 'Go to artist' entries wired to browseToArtist."
    )
    assert "Go to year" in body and "browseToYear(" in body, (
        "showOverflowMenu must add a 'Go to year' entry wired to browseToYear."
    )
    # Compilation overflow spills into a PAGINATED submenu (2026-06-20 follow-up:
    # the height-uncapped sheet ran off-page on Nuggets-sized comps) — the
    # "More artists…" path routes through _paginateSheet, not one flat sheet.
    assert "More artists" in body and "_paginateSheet(" in body, (
        "showOverflowMenu's 'More artists…' path must paginate via _paginateSheet "
        "so a large VA comp can't overflow the uncapped sheet."
    )
    assert re.search(r"function _paginateSheet\s*\(", browse), (
        "static/browse/index.js must define _paginateSheet (bounded-page sub-sheet)."
    )
    assert re.search(r"ARTIST_PAGE_SIZE\s*=\s*\d+", browse), (
        "static/browse/index.js must define an ARTIST_PAGE_SIZE for the paginated "
        "'More artists…' sub-sheet."
    )
    # The artist entry must carry the performer name (not a bare label).
    assert "Go to artist — ${" in browse, (
        "the detail-kebab artist entry must include the performer name "
        "('Go to artist — Name')."
    )


def test_overflow_sheet_caps_height_and_scrolls():
    """2026-06-20 defense-in-depth: the bottom/centered overflow-menu sheet had no
    height cap or scroll, so a long sheet (e.g. a big VA comp's performer list)
    ran off-page. Both templates' base .overflow-menu rule must cap height and
    scroll so any overlong sheet stays reachable."""
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        rule = re.search(r"\.overflow-menu\s*\{([^}]*)\}", src)
        assert rule, f"{tmpl.name}: base .overflow-menu rule not found."
        body = rule.group(1)
        assert "max-height" in body and "overflow" in body, (
            f"{tmpl.name}: .overflow-menu must cap height + scroll (max-height + "
            "overflow-y) so a long sheet can't run off the page."
        )


def test_filter_tabs_accent_text_and_gradient_active():
    """2026-06-18 UI rework: unselected filter tabs use accent text (global, R4c);
    the active tab fills with --accent-grad (R3). Single-source in rail.css since
    the 2026-07-02 ce-debug docked-bar fix moved the forked template rules there."""
    rail = RAIL_CSS.read_text(encoding="utf-8")
    base = re.search(r"\.filter-tab\s*\{([^}]*)\}", rail)
    assert base and "--accent-ui" in base.group(1) and "var(--muted)" not in base.group(1), (
        "Unselected .filter-tab in rail.css must use --accent-ui text (not --muted) "
        "so it's legible on the gradient schemes (R4c, global)."
    )
    active = re.search(r"\.filter-tab\.active\s*\{([^}]*)\}", rail)
    assert active and "--accent-grad" in active.group(1), (
        ".filter-tab.active in rail.css must fill with --accent-grad (R3)."
    )


def test_translucent_schemes_opaque_and_readable():
    """2026-06-18 UI rework: Bloody Pink + Ladyland get opaque surfaces + lightened
    muted (and BP a diagonal gradient) so text is legible. Other schemes untouched.
    Note: #2a0a16/#2a1410 remain valid `on:` accent values — assert the muted/surface
    FIELDS specifically, not raw substring presence."""
    shared = SHARED_JS.read_text(encoding="utf-8")
    for key, dark_muted in (("bloody-pink", "#2a0a16"), ("ladyland-orange", "#2a1410")):
        entry = re.search(r"'%s':.*?\},\n" % re.escape(key), shared, re.S)
        assert entry, f"{key} scheme entry not found"
        body = entry.group(0)
        for field in ("surface", "surface2"):
            fm = re.search(rf"\b{field}:\s*'([^']+)'", body)
            assert fm and fm.group(1).startswith("#"), (
                f"{key} {field} must be an opaque hex color (not translucent rgba) so "
                f"text reads over the gradient (2026-06-18)."
            )
        mm = re.search(r"\bmuted:\s*'([^']+)'", body)
        assert mm and mm.group(1) != dark_muted, (
            f"{key} muted must be lightened from {dark_muted} — dark muted on a dark "
            f"surface is unreadable."
        )
    bp = re.search(r"'bloody-pink':.*?\},\n", shared, re.S).group(0)
    assert "160deg" in bp and "180deg" not in bp, (
        "Bloody Pink bg must be diagonal (160deg), not vertical (180deg)."
    )


def test_lyrics_fetch_has_trackid_race_guard():
    """The fetch captures the track_id it was issued for and the apply path
    compares it to the current _trackId before painting. _playing/_seeking stay
    true across a track change, so ONLY a track_id compare catches track A's
    fetch resolving after a rapid skip to B (realtime-ui-stale Rule 1)."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert re.search(r"async function _fetchLyrics\(trackId\)", pb), (
        "_fetchLyrics must capture the track_id it was issued for as a parameter."
    )
    # TWO guards: one after `fetch` and one after `resp.json()` — both are
    # suspension points (code-review #5, 2026-06-18). A single guard before the
    # json parse still lets a rapid skip during the parse paint stale lyrics.
    guards = len(re.findall(r"if \(trackId !== _trackId\) return", pb))
    assert guards >= 2, (
        f"_fetchLyrics must re-check trackId !== _trackId after BOTH awaits "
        f"(fetch AND resp.json()); found {guards} guard(s)."
    )


def test_all_songs_fetch_has_catch():
    """Code-review #9: showAllSongs must .catch() the fetch so a true network
    failure (which rejects _api) doesn't strand the 'Loading…' spinner forever."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert re.search(r"/songs[\s\S]{0,600}\}\)\.catch\(", browse), (
        "showAllSongs's /songs fetch must chain a .catch() that clears the spinner "
        "on network failure."
    )


def test_surprise_dock_reacts_to_live_appearance_toggle():
    """Code-review #6: the surprise dock is created always (hidden when disabled),
    and the shared appearance handler toggles it on a live surprise_me_enabled
    change — so an admin toggling it mid-session reaches connected clients without
    a reload."""
    shared = SHARED_JS.read_text(encoding="utf-8")
    assert re.search(r"surprise_me_enabled[\s\S]{0,200}\.jp-surprise-dock", shared), (
        "shared.js onAppearanceChanged must toggle .jp-surprise-dock visibility "
        "from ev.surprise_me_enabled."
    )
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "btn.hidden = !enabled" in pb, (
        "playback/index.js must create the surprise button always and hide it when "
        "disabled (so a live toggle is a pure show/hide)."
    )


def test_lyrics_css_in_shared_queue_css_no_new_file():
    css = QUEUE_CSS.read_text(encoding="utf-8")
    assert ".np-lyrics-pill" in css and ".np-lyrics-panel" in css and ".np-lyric-line" in css, (
        "Lyric pill/panel/line styles must live in the shared static/playback/"
        "queue.css (linked by both templates) — not a new per-page stylesheet."
    )


def test_lyrics_synced_highlight_rides_position_tick():
    """U4: the active-line highlight is driven by the existing position repaint
    path (_renderProgress), NOT a new interval, and lyric state resets on track
    change. The pure picker is unit-tested separately (vm smoke test below)."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    # The highlight updates from the shared repaint path, not a dedicated timer.
    assert re.search(r"function _renderProgress[\s\S]{0,700}_updateActiveLine\(\)", pb), (
        "_updateActiveLine must be called from _renderProgress (the existing "
        "tick/sync/seek repaint path) so the karaoke highlight rides one clock."
    )
    # No lyric-specific interval: the only setInterval owners stay the tick+sync.
    assert pb.count("setInterval") == 2, (
        "Lyrics must not introduce a new setInterval — the highlight rides the "
        "existing 1s tick / 5s sync (the module's only two timers)."
    )
    # Active-line toggling + the pure picker.
    assert "lyricActiveIndex(" in pb and "classList.toggle('active'" in pb, (
        "The synced render must compute the active line via lyricActiveIndex and "
        "toggle the .active highlight class."
    )
    # State resets on track change (refetch path).
    assert re.search(r"_resetLyrics\(id\)", pb) and re.search(r"function _resetLyrics", pb), (
        "applyNowPlaying's track-change branch must call _resetLyrics(id) to clear "
        "+ refetch lyrics so a new track never shows the prior track's words."
    )


def test_lyric_active_index_picker_node_vm_smoke():
    """JS-runtime smoke test (the recurring escape this session): exercise the
    pure active-line picker in a real JS engine over a sample LRC + positions.
    Text-pattern pins can't prove the math; this can. Skips if node is absent."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; karaoke-index math covered only structurally")
    src_path = ROOT / "static/playback/index.js"
    harness = (
        "const fs=require('fs'),vm=require('vm');"
        f"const src=fs.readFileSync({json.dumps(str(src_path))},'utf8');"
        "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
        "const f=ctx.window.__jpLyricActiveIndex;"
        "const L=[{t_ms:1000},{t_ms:5000},{t_ms:12500}];"
        "const got=[f(L,0),f(L,1000),f(L,4999),f(L,5000),f(L,99999),f([],3000),f(null,3000)];"
        "const want=[-1,0,0,1,2,-1,-1];"
        "if(JSON.stringify(got)!==JSON.stringify(want)){"
        "console.error('got',got,'want',want);process.exit(1);}"
        "process.exit(0);"
    )
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (
        f"lyricActiveIndex picked the wrong line in a real JS engine:\n{result.stderr}"
    )


# ── Random-pick length filter admin control (2026-06-20 plan U4) ──────────────


def test_random_length_filter_control_present():
    """The Setup panel exposes the two length-band inputs with the fixed copy,
    and admin/app.js loads + saves both (always sending, empty → 0 = off)."""
    template = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'id="random-min-seconds"' in template and 'id="random-max-seconds"' in template, (
        "dashboard.html must render the random-min-seconds and random-max-seconds inputs."
    )
    for phrase in ("Exclude tracks shorter than", "or longer than",
                   "seconds from random choices"):
        assert phrase in template, f"dashboard.html must carry the fixed copy: {phrase!r}"

    admin = ADMIN_APP.read_text(encoding="utf-8")
    assert "random_min_seconds" in admin and "random_max_seconds" in admin, (
        "static/admin/app.js must load and save both random length bounds."
    )
    # Save path must always send both as integers with empty → 0 so clearing a box
    # turns the bound off (deliberately not the guest-n/m 'empty = unchanged').
    assert re.search(r"random_min_seconds\s*=\s*parseInt\([^)]*\)\s*\|\|\s*0", admin), (
        "app.js must send random_min_seconds as parseInt(...) || 0 (empty → off)."
    )
    assert re.search(r"random_max_seconds\s*=\s*parseInt\([^)]*\)\s*\|\|\s*0", admin), (
        "app.js must send random_max_seconds as parseInt(...) || 0 (empty → off)."
    )


# ── Browse grid: full DOM, no render containment (U7 reversed 2026-10-12) ─────

def test_browse_grid_keeps_every_cell_in_the_dom():
    """What plan U7/R12/R13 actually guarantees: the full ordered set stays in
    the DOM. The alpha rail's per-cell anchors and the cross-server dedup need
    every cell present, so no JS windowing and no display:none culling.

    U7 also added content-visibility containment; that part was reversed on
    2026-10-12 after it was measured costing 44-53 s on the first geometry read
    (see test_browse_rows_do_not_use_render_containment and the note at the top
    of rail.css). This test deliberately no longer asserts containment."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    # Cells are built for every item, never a windowed slice.
    assert "_renderCellsChunked(column, sorted.length" in browse, (
        "renders must cover the full sorted set, not a visible window."
    )
    # Both top-level lists render the whole set; a windowed render would pass
    # a slice length or a viewport count instead of `sorted.length`.
    assert browse.count("_renderCellsChunked(column, sorted.length") >= 2, (
        "Artists and Albums must both render the full sorted set."
    )


def test_browse_containment_lives_in_shared_css_only():
    """R13: the containment rule is single-source in the shared browse
    stylesheet — not forked into a per-page template's inline <style>."""
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        assert "content-visibility" not in src, (
            f"{tmpl.name} must not carry its own content-visibility rule — it "
            f"belongs in the shared static/browse/rail.css (plan U7/R13)."
        )


# ── Collation-derived non-Latin rail buckets (2026-06-22 plan U1/U2) ──────────
# The rail no longer dumps every non-A-Z name into a single '#' pinned to the
# A-end. A rule-independent first-char classifier splits into a leading catch-all
# (symbols/digits, sort before A), the A-Z letters, and a trailing region
# (non-Latin scripts, sort after Z). With no JS test runner, the math is proven
# by running the REAL computeBuckets pipeline in node (precedent:
# test_lyric_active_index_picker_node_vm_smoke) plus structural pins.

_RAIL_NODE_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpComputeBuckets;"
    "if(typeof f!=='function'){console.error('no __jpComputeBuckets hook');process.exit(2);}"
    "const titles=JSON.parse(process.argv[1]);"
    "const latin=JSON.parse(process.argv[2]);"
    "const mk=ts=>ts.map(t=>({title:t}));"
    "const asc=f(mk(titles),'alpha_asc','title');"
    "const desc=f(mk(titles),'alpha_desc','title');"
    "const keyByTitle={};asc.sorted.forEach((t,i)=>{keyByTitle[t]=asc.keyForItem[i];});"
    "const descKeyByTitle={};desc.sorted.forEach((t,i)=>{descKeyByTitle[t]=desc.keyForItem[i];});"
    "const countByKey={};asc.buckets.forEach(b=>{countByKey[b.key]=b.count;});"
    "const out={ascKeys:asc.buckets.map(b=>b.key),descKeys:desc.buckets.map(b=>b.key),"
    "ascSorted:asc.sorted,descSorted:desc.sorted,keyByTitle,descKeyByTitle,countByKey,"
    "latinKeys:f(mk(latin),'alpha_asc','title').buckets.map(b=>b.key)};"
    "console.log(JSON.stringify(out));process.exit(0);"
)


def _run_rail_buckets(titles, latin):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; rail bucket math covered only structurally")
    result = subprocess.run(
        [node, "-e", _RAIL_NODE_HARNESS, json.dumps(titles), json.dumps(latin)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"rail node harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    return json.loads(result.stdout)


_RAIL_LETTERS_AZ = list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def test_rail_leading_trailing_buckets_node_vm():
    """Covers AE1/AE2/AE5: leading + trailing classification, the asc→desc
    end-flip, monotonicity with the sort, and hidden empty catch-alls — run
    against the real computeBuckets in a JS engine (rules unloaded, so the
    classifier is exercised rule-independently)."""
    titles = ["!!!", "100 gecs", "ABBA", "Beyoncé", "Étienne", "Ångström",
              "Øystein Sevåg", "ßruno", "µ-Ziq", "大沢伸一", "Ωμέγα", "Яндекс", "Zhu"]
    latin = ["ABBA", "Beck", "Zappa"]
    data = _run_rail_buckets(titles, latin)

    # AE2 / R2 / R3: collation order [leading, A..Z, trailing]; desc exact reverse.
    assert data["ascKeys"] == ["#"] + _RAIL_LETTERS_AZ + ["trailing"], data["ascKeys"]
    assert data["descKeys"] == list(reversed(["#"] + _RAIL_LETTERS_AZ + ["trailing"]))

    # R2: classification. Accented Latin folds to its letter even with no rules;
    # non-decomposable Latin (ø, ß) uses the supplementary base map; genuine
    # non-Latin scripts go trailing.
    kbt = data["keyByTitle"]
    assert kbt["!!!"] == "#" and kbt["100 gecs"] == "#"
    assert kbt["Beyoncé"] == "B" and kbt["Étienne"] == "E" and kbt["Ångström"] == "A"
    assert kbt["Øystein Sevåg"] == "O" and kbt["ßruno"] == "S"
    assert kbt["Zhu"] == "Z"
    for t in ("µ-Ziq", "大沢伸一", "Ωμέγα", "Яндекс"):
        assert kbt[t] == "trailing", (t, kbt[t])

    # R7: every item lands in a bucket that exists in the rail (reachable).
    assert set(kbt.values()) <= set(data["ascKeys"])

    # R1: rail monotonic with the sort — the bucket index is non-decreasing
    # across the sorted item list (a stale/mis-placed catch-all would regress).
    idx = {k: i for i, k in enumerate(data["ascKeys"])}
    seq = [idx[kbt[t]] for t in data["ascSorted"]]
    assert seq == sorted(seq), (data["ascSorted"], seq)

    # R6 / AE5: empty catch-alls hidden — a pure-Latin set shows only A-Z.
    assert data["latinKeys"] == _RAIL_LETTERS_AZ, data["latinKeys"]


def test_rail_collation_buckets_structural():
    """Structural pins for the collation-derived bucketing (plan U1)."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "window.__jpComputeBuckets" in browse, (
        "static/browse/index.js must expose the window.__jpComputeBuckets test "
        "hook so the pure bucketing pipeline is verifiable in node."
    )
    assert "function _railCharClass" in browse, (
        "the rule-independent first-char classifier _railCharClass must exist."
    )
    assert "/[A-Z]/.test(ch) ? ch : '#'" not in browse, (
        "_computeLetterBuckets still uses the old single-'#' fallback; non-Latin "
        "names must split into leading + trailing buckets (plan U1)."
    )
    assert "_RAIL_LATIN_BASE" not in browse, (
        "the finite Latin base-letter map must be removed; letter classification "
        "is now comparator-derived against the A-Z anchors (plan 003 U1)."
    )


def test_rail_latin_extended_letters_bucket_among_az_node_vm():
    """Covers AE1/AE3: Latin-extended letters that neither NFD-decompose nor
    appear in the old supplementary map (ƒ U+0192, ŧ U+0167) must bucket under
    the A-Z letter they collate among (ƒIN→F, ŧrip→T), not the trailing 'Other
    scripts' region pinned past Z. Regression for the ƒIN-by-John-Talbot
    backward-jump bug. The non-decomposing letters the map used to cover (ø, ß)
    must stay correct after the map is removed, and genuine non-Latin scripts
    must still trail."""
    titles = ["Fugazi", "ƒIN", "Talk Talk", "ŧrip", "Øystein Sevåg", "ßruno",
              "µ-Ziq", "大沢伸一", "Zelda"]
    data = _run_rail_buckets(titles, ["Beck"])
    kbt = data["keyByTitle"]
    # The bug: these collate among the Latin letters, not after Z.
    assert kbt["ƒIN"] == "F", kbt["ƒIN"]
    assert kbt["ŧrip"] == "T", kbt["ŧrip"]
    # Map removal must not regress the non-decomposing letters it used to cover.
    assert kbt["Øystein Sevåg"] == "O" and kbt["ßruno"] == "S"
    # Genuine non-Latin scripts still trail (each below the per-group minimum,
    # so they collapse into the single 'trailing' bucket).
    assert kbt["µ-Ziq"] == "trailing" and kbt["大沢伸一"] == "trailing"
    # R7: every item lands in a bucket that exists in the rail (reachable).
    assert set(kbt.values()) <= set(data["ascKeys"])
    # R9: monotonic with the sort in BOTH directions — a ƒ-class item placed in
    # the trailing region would jump backward in asc (and the symmetric way in
    # desc), so assert non-decreasing bucket index across each sorted list.
    aidx = {k: i for i, k in enumerate(data["ascKeys"])}
    aseq = [aidx[kbt[t]] for t in data["ascSorted"]]
    assert aseq == sorted(aseq), ("asc", data["ascSorted"], aseq)
    didx = {k: i for i, k in enumerate(data["descKeys"])}
    dkbt = data["descKeyByTitle"]
    dseq = [didx[dkbt[t]] for t in data["descSorted"]]
    assert dseq == sorted(dseq), ("desc", data["descSorted"], dseq)


def test_rail_adaptive_per_script_trailing_node_vm():
    """Covers AE3/AE4/AE6: the trailing region splits per-script only when 2+
    script groups each clear the per-group minimum; a small/single-script tail
    stays one bucket; too many distinct groups collapse back to one. Run against
    the real adaptive logic in node."""
    # AE4 — multi-script tail (3 each) splits into per-script buckets, ordered by
    # appearance (= collation: Greek < Cyrillic < Han).
    multi = ["Ωμέγα", "Άλφα", "Βήτα", "Яндекс", "Борис", "Вера",
             "大沢伸一", "北京", "上海"]
    data = _run_rail_buckets(multi, ["Beck"])
    trailing = [k for k in data["ascKeys"] if k.startswith("trailing")]
    # Han + kana fold to one 'CJK' group (U3 grouping); Hangul would be separate.
    assert trailing == ["trailing:Greek", "trailing:Cyrillic", "trailing:CJK"], trailing
    kbt = data["keyByTitle"]
    assert kbt["Ωμέγα"] == "trailing:Greek"
    assert kbt["Яндекс"] == "trailing:Cyrillic"
    assert kbt["大沢伸一"] == "trailing:CJK"
    # Monotonic with the sort across the split buckets — BOTH directions. The
    # trailing region must collate after Z in asc and before Z in desc; an
    # accidental double-reverse passes asc but breaks desc, so assert both.
    idx = {k: i for i, k in enumerate(data["ascKeys"])}
    seq = [idx[kbt[t]] for t in data["ascSorted"]]
    assert seq == sorted(seq), ("asc", data["ascSorted"], seq)
    didx = {k: i for i, k in enumerate(data["descKeys"])}
    dkbt = data["descKeyByTitle"]
    dseq = [didx[dkbt[t]] for t in data["descSorted"]]
    assert dseq == sorted(dseq), ("desc", data["descSorted"], dseq)
    # Histogram parity: per-script counts sum to the full non-Latin tail (none lost).
    assert sum(data["countByKey"][k] for k in trailing) == len(multi)

    # AE3 — the reporter's small mixed tail (µ-Ziq + one CJK act) stays a SINGLE
    # trailing bucket, not a per-script split (each group below the minimum).
    small = _run_rail_buckets(["µ-Ziq", "大沢伸一", "Beck"], ["Beck"])
    small_trailing = [k for k in small["ascKeys"] if k.startswith("trailing")]
    assert small_trailing == ["trailing"], small_trailing
    assert small["keyByTitle"]["µ-Ziq"] == "trailing"
    assert small["keyByTitle"]["大沢伸一"] == "trailing"

    # AE6 — more distinct script groups than the cap collapses to one bucket even
    # though two groups qualify (Greek, Cyrillic ×3). Nine distinct groups under
    # the U3 grouping: Greek, Cyrillic, CJK, Hangul, Arabic, Hebrew, Thai,
    # Devanagari, Other(µ).
    over = ["Ωμέγα", "Άλφα", "Βήτα", "Яндекс", "Борис", "Вера",
            "大", "の", "한", "ع", "א", "ก", "अ", "µ-Ziq"]
    over_data = _run_rail_buckets(over, ["Beck"])
    over_trailing = [k for k in over_data["ascKeys"] if k.startswith("trailing")]
    assert over_trailing == ["trailing"], over_trailing


def test_rail_trailing_script_cap_is_distinct_from_time_cap():
    """The trailing-script split cap is its own constant — the pinned time cap
    (RAIL_BUCKET_CAP = 25) must not be repurposed for it."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert re.search(r"RAIL_TRAILING_SCRIPT_CAP\s*=\s*\d+", browse), (
        "U2 must define RAIL_TRAILING_SCRIPT_CAP (bounds the per-script split)."
    )
    assert "\\p{Script" in browse, (
        "per-script detection must use Unicode \\p{Script=…} property escapes."
    )
    assert "function _railScriptGroup" in browse, (
        "the per-script grouping helper _railScriptGroup must exist."
    )


# ── International rail (2026-06-22 plan 004 U4) ───────────────────────────────

_RAIL_INTL_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpComputeBuckets;"
    "if(typeof f!=='function'){console.error('no __jpComputeBuckets hook');process.exit(2);}"
    "const titles=JSON.parse(process.argv[1]);"
    "const threshold=JSON.parse(process.argv[2]);"
    "const mk=ts=>ts.map(t=>({title:t}));"
    "const alpha={mode:'international',threshold};"
    "const asc=f(mk(titles),'alpha_asc','title',alpha);"
    "const desc=f(mk(titles),'alpha_desc','title',alpha);"
    "const keyByTitle={};asc.sorted.forEach((t,i)=>{keyByTitle[t]=asc.keyForItem[i];});"
    "const descKeyByTitle={};desc.sorted.forEach((t,i)=>{descKeyByTitle[t]=desc.keyForItem[i];});"
    "const countByKey={};asc.buckets.forEach(b=>{countByKey[b.key]=b.count;});"
    "const out={ascKeys:asc.buckets.map(b=>b.key),descKeys:desc.buckets.map(b=>b.key),"
    "ascSorted:asc.sorted,descSorted:desc.sorted,keyByTitle,descKeyByTitle,countByKey};"
    "console.log(JSON.stringify(out));process.exit(0);"
)


def _run_rail_intl(titles, threshold):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; international rail math covered structurally")
    result = subprocess.run(
        [node, "-e", _RAIL_INTL_HARNESS, json.dumps(titles), json.dumps(threshold)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"intl rail harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    return json.loads(result.stdout)


def _assert_intl_monotonic(data):
    """The bucket index must be non-decreasing across the sorted list in BOTH
    directions, and descKeys must be the exact reverse of ascKeys (data-derived,
    single reversal — guards against the double-reverse class)."""
    aidx = {k: i for i, k in enumerate(data["ascKeys"])}
    aseq = [aidx[data["keyByTitle"][t]] for t in data["ascSorted"]]
    assert aseq == sorted(aseq), ("asc not monotonic", data["ascSorted"], aseq)
    didx = {k: i for i, k in enumerate(data["descKeys"])}
    dseq = [didx[data["descKeyByTitle"][t]] for t in data["descSorted"]]
    assert dseq == sorted(dseq), ("desc not monotonic", data["descSorted"], dseq)
    assert data["descKeys"] == list(reversed(data["ascKeys"])), (
        data["ascKeys"], data["descKeys"])


def test_rail_international_per_character_buckets_node_vm():
    """Covers AE2: International mode builds a bucket per first character that meets
    the threshold — incl. per-CJK-ideograph buckets, not one collapsed script
    bucket. 大/北 have 2 artists each (kept at threshold 2); 上 has 1 (suppressed
    but its item folds into a shown neighbour and stays in the list)."""
    titles = ["大壹", "大貳", "北壹", "北貳", "上海"]
    data = _run_rail_intl(titles, 2)
    assert set(data["ascKeys"]) == {"大", "北"}, data["ascKeys"]
    kbt = data["keyByTitle"]
    assert kbt["大壹"] == "大" and kbt["北壹"] == "北"
    assert kbt["上海"] in set(data["ascKeys"])        # suppressed → folded, reachable
    assert "上海" in data["ascSorted"]                 # still present in the list
    _assert_intl_monotonic(data)


def test_rail_international_suppresses_sparse_latin_node_vm():
    """Covers AE3: a lone Latin letter is suppressed at threshold 2; its item folds
    into the preceding shown bucket and remains in the list (reachable by scroll).
    Keys are lowercase (sortKey lowercases first)."""
    titles = ["Aaa", "Aab", "Quux", "Zaa", "Zab"]      # a:2, q:1, z:2
    data = _run_rail_intl(titles, 2)
    assert set(data["ascKeys"]) == {"a", "z"}, data["ascKeys"]
    kbt = data["keyByTitle"]
    assert kbt["Quux"] == "a"                           # folds into preceding shown bucket
    assert "Quux" in data["ascSorted"]
    _assert_intl_monotonic(data)


def test_rail_international_groups_symbols_under_hash_node_vm():
    """Covers AE4: symbols/digits collapse into a single '#' bucket (not per-char),
    and '#' shows whenever non-empty even below threshold (it is not gated)."""
    titles = ["!!!", "Aaa", "Aab"]                      # '#':1 (below threshold), a:2
    data = _run_rail_intl(titles, 2)
    assert data["ascKeys"] == ["#", "a"], data["ascKeys"]
    assert "!" not in data["ascKeys"] and "1" not in data["ascKeys"]
    assert data["keyByTitle"]["!!!"] == "#"
    _assert_intl_monotonic(data)


def test_rail_international_threshold_one_keeps_every_first_char_node_vm():
    """At threshold 1 nothing is suppressed — every present first character gets a
    bucket."""
    titles = ["Aaa", "Quux", "大海"]
    data = _run_rail_intl(titles, 1)
    assert set(data["ascKeys"]) == {"a", "q", "大"}, data["ascKeys"]
    _assert_intl_monotonic(data)


def test_rail_international_monotonic_mixed_scripts_node_vm():
    """The keystone (R5/R9): over a mixed symbols + Latin + Cyrillic + CJK library
    the rail stays monotonic with the sort in BOTH directions."""
    titles = ["!!!", "Aaa", "Aab", "Mmm", "Mno", "Яша", "Яна", "大壹", "大貳"]
    data = _run_rail_intl(titles, 2)
    _assert_intl_monotonic(data)


# ── Artist sort + artist-keyed rail (2026-06-22 plan 005 U1) ──────────────────
# The Year drilldown can sort/index by ARTIST, not just album title. The artist
# sort orders by the artist field with album title as the ascending tiebreak; the
# rail keys off the artist field via nameField='artist'. Proven against the real
# applySort + resolveRailDimension + computeBuckets pipeline in node. The hook
# returns `items` (the full sorted objects) so tests can read both title+artist.

_RAIL_ARTIST_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpComputeBuckets;"
    "if(typeof f!=='function'){console.error('no __jpComputeBuckets hook');process.exit(2);}"
    "const rows=JSON.parse(process.argv[1]);"          # [[title, artist], ...]
    "const intl=JSON.parse(process.argv[2]);"          # null | threshold int
    "const mk=rs=>rs.map(r=>({title:r[0],artist:r[1]}));"
    "const alpha=intl===null?undefined:{mode:'international',threshold:intl};"
    "const asc=f(mk(rows),'artist_asc','artist',alpha);"
    "const desc=f(mk(rows),'artist_desc','artist',alpha);"
    "if(!asc.items||!desc.items){console.error('hook missing items[]');process.exit(3);}"
    "const keyByTitle={};asc.items.forEach((it,i)=>{keyByTitle[it.title]=asc.keyForItem[i];});"
    "const descKeyByTitle={};desc.items.forEach((it,i)=>{descKeyByTitle[it.title]=desc.keyForItem[i];});"
    "const out={ascKeys:asc.buckets.map(b=>b.key),descKeys:desc.buckets.map(b=>b.key),"
    "ascTitles:asc.items.map(it=>it.title),descTitles:desc.items.map(it=>it.title),"
    "ascArtists:asc.items.map(it=>it.artist),descArtists:desc.items.map(it=>it.artist),"
    "keyByTitle,descKeyByTitle};"
    "console.log(JSON.stringify(out));process.exit(0);"
)


def _run_rail_artist(rows, intl=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; artist rail math covered structurally")
    result = subprocess.run(
        [node, "-e", _RAIL_ARTIST_HARNESS, json.dumps(rows), json.dumps(intl)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"artist rail harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    return json.loads(result.stdout)


def _assert_artist_monotonic(data):
    """Bucket index non-decreasing across the sorted list in BOTH directions, and
    descKeys is the exact reverse of ascKeys — same guard as the intl rail."""
    aidx = {k: i for i, k in enumerate(data["ascKeys"])}
    aseq = [aidx[data["keyByTitle"][t]] for t in data["ascTitles"]]
    assert aseq == sorted(aseq), ("asc not monotonic", data["ascTitles"], aseq)
    didx = {k: i for i, k in enumerate(data["descKeys"])}
    dseq = [didx[data["descKeyByTitle"][t]] for t in data["descTitles"]]
    assert dseq == sorted(dseq), ("desc not monotonic", data["descTitles"], dseq)
    assert data["descKeys"] == list(reversed(data["ascKeys"])), (
        data["ascKeys"], data["descKeys"])


def test_artist_sort_orders_by_artist_node_vm():
    """Covers AE2 / R5: artist_asc orders albums by their artist (not title)."""
    rows = [["Zoo", "ABBA"], ["Apple", "Beck"]]
    data = _run_rail_artist(rows)
    assert data["ascArtists"] == ["ABBA", "Beck"], data["ascArtists"]
    # Title order is irrelevant to artist sort — "Zoo" (ABBA) precedes "Apple" (Beck).
    assert data["ascTitles"] == ["Zoo", "Apple"], data["ascTitles"]


def test_artist_sort_title_tiebreak_node_vm():
    """R5 / Decision 2: within one artist, albums read title-ascending in BOTH
    directions (artist_desc flips only the artist comparison)."""
    rows = [["Bee", "X"], ["Ant", "X"], ["Cat", "X"]]
    data = _run_rail_artist(rows)
    assert data["ascTitles"] == ["Ant", "Bee", "Cat"], data["ascTitles"]
    assert data["descTitles"] == ["Ant", "Bee", "Cat"], data["descTitles"]


def test_artist_sort_desc_reverses_artist_node_vm():
    """R5: artist_desc reverses the artist ordering (Z→A by artist)."""
    rows = [["t1", "ABBA"], ["t2", "Beck"], ["t3", "Cher"]]
    data = _run_rail_artist(rows)
    assert data["ascArtists"] == ["ABBA", "Beck", "Cher"]
    assert data["descArtists"] == ["Cher", "Beck", "ABBA"], data["descArtists"]


def test_artist_rail_keys_off_artist_node_vm():
    """Covers AE2 / R6: the rail buckets by the ARTIST first character, not the
    album title's. English-friendly mode shows the fixed A–Z scaffold, so the
    keystone is the per-item keys: "Zoo"/ABBA buckets under A (NOT title Z);
    "Apple"/Beck and "Mango"/Beck under B."""
    rows = [["Zoo", "ABBA"], ["Apple", "Beck"], ["Mango", "Beck"]]
    data = _run_rail_artist(rows)
    assert data["ascKeys"] == _RAIL_LETTERS_AZ, data["ascKeys"]   # fixed A–Z scaffold
    kbt = data["keyByTitle"]
    assert kbt["Zoo"] == "A"            # artist ABBA, NOT title Z
    assert kbt["Apple"] == "B" and kbt["Mango"] == "B"
    _assert_artist_monotonic(data)


def test_artist_rail_international_node_vm():
    """Covers AE5 / R7: International mode builds the artist rail from the artist
    first characters present, suppressing those below threshold and folding their
    items into a shown neighbour (still reachable). 大 has 2 artists, 上 has 1."""
    rows = [["a1", "大壹"], ["a2", "大貳"], ["a3", "北京"], ["a4", "北方"], ["a5", "上海"]]
    data = _run_rail_artist(rows, intl=2)
    assert set(data["ascKeys"]) == {"大", "北"}, data["ascKeys"]
    kbt = data["keyByTitle"]
    assert kbt["a1"] == "大" and kbt["a3"] == "北"
    assert kbt["a5"] in set(data["ascKeys"])     # suppressed → folded, reachable
    assert "a5" in data["ascTitles"]             # still present in the list
    _assert_artist_monotonic(data)


def test_year_drilldown_sort_wiring_structural():
    """Plan 005 U2: the Year drilldown gains a sort control + scrubber rail.
    Structural pins on the year-pane render block — the DOM render isn't unit
    tested (no pane renders in a test runner today), and the behavioral
    correctness (sort order, artist-keyed buckets, monotonicity, intl
    suppression) is covered by the artist/intl node-vm tests above since the year
    pane reuses the same shared primitives."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    start = browse.index("function showYearAlbums(year)")
    end = browse.index("// ── Search", start)
    block = browse[start:end]

    # R1 / R2: themed sort control with the five labelled options.
    assert "createSortControl(" in block and "'year-albums-sort'" in block
    for tok in ("'alpha_asc', 'Title A → Z'", "'alpha_desc', 'Title Z → A'",
                "'artist_asc', 'Artist A → Z'", "'artist_desc', 'Artist Z → A'",
                "'popular', 'Most Played'"):
        assert tok in block, tok
    # R3: no year sort in the year drilldown (it would be a no-op in one year).
    assert "year_asc" not in block and "year_desc" not in block, \
        "year-sort must be excluded from the Year drilldown"
    # R6: rail wiring follows the sort.
    for tok in ("list-with-rail", "computeBuckets(", "_setBucketStart(",
                "_activateRail(", "_deactivateRail("):
        assert tok in block, tok
    # R6: rail keyed by artist for artist sorts, else title.
    assert "startsWith('artist')" in block and "'artist' : 'title'" in block
    # R7: international suppression uses the album threshold.
    assert "_alphaConfig('albums')" in block
    # R10: Most Played via album play-counts with a 0-play prune.
    assert "/api/play-counts?type=album" in block
    assert "countMap[a.title] || 0) > 0" in block
    # R9: the sort onChange re-renders items only — the year albums are fetched
    # exactly once (in the load path), never on a sort change.
    assert "_renderYearAlbumsItems()" in block
    assert block.count("/api/browse/years/") == 1, \
        "year albums must be fetched once (load only), not re-fetched on sort"


# ── Recently Added: relative add-date formatter (plan 006 U4) ─────────────────

_ADDED_AGO_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpAddedAgo;"
    "if(typeof f!=='function'){console.error('no __jpAddedAgo hook');process.exit(2);}"
    "const now=1000000000,day=86400;"
    "const cases=[[now,now],[now-1*day,now],[now-6*day,now],[now-7*day,now],"
    "[now-21*day,now],[now-30*day,now],[now-365*day,now],[now-730*day,now],"
    "[null,now],[0,now]];"
    "console.log(JSON.stringify(cases.map(c=>f(c[0],c[1]))));process.exit(0);"
)


def test_added_ago_relative_buckets_node_vm():
    """Plan 006 U4: the relative add-date formatter buckets at the
    today/Nd/Nw/Nmo/Ny boundaries deterministically (injected `now`); null/0
    yield an empty label. Run against the real function in a JS engine."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; added-ago formatter covered only structurally")
    result = subprocess.run(
        [node, "-e", _ADDED_AGO_HARNESS],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"added-ago harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    got = json.loads(result.stdout)
    assert got == ["today", "1d ago", "6d ago", "1w ago", "3w ago",
                   "1mo ago", "1y ago", "2y ago", "", ""]


def test_added_ago_hook_exposed():
    """Structural: the formatter hook is exposed for the node-vm test."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "window.__jpAddedAgo" in browse, (
        "static/browse/index.js must expose window.__jpAddedAgo so the relative "
        "add-date formatter is verifiable in node."
    )


# ── Recently Added: tab view + wiring (plan 006 U5) ──────────────────────────

def test_recently_added_loader_wiring():
    """The loader exists, is hooked into the tab-activation switch, reuses the
    shared album row + relative label, clears the rail, and has an empty state."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function loadRecentlyAdded" in browse
    assert "recentlyadded-view" in browse and "loadRecentlyAdded()" in browse
    assert "_appendAlbumRow" in browse
    assert "_addedAgo" in browse
    assert "_deactivateRail()" in browse
    assert "/api/recently-added" in browse
    assert "Nothing added yet." in browse


def test_recently_added_tab_present_on_both_pages():
    """Shared-UI standard: the tab + its view container land on Guest AND Admin."""
    guest = (ROOT / "app/templates/guest/index.html").read_text(encoding="utf-8")
    admin = (ROOT / "app/templates/admin/dashboard.html").read_text(encoding="utf-8")
    for tpl, label in ((guest, "guest"), (admin, "admin")):
        assert 'data-view="recentlyadded-view"' in tpl, f"{label} missing Recently Added tab"
        assert 'id="recentlyadded-list"' in tpl, f"{label} missing recentlyadded-list container"


def test_every_browse_view_registered_in_guest_browse_views():
    """The guest view-switch gate (BROWSE_VIEWS) must include every view the
    shared module renders or the tab is inert (admin forwards unconditionally;
    guest gates). Highest Rated was missing from the set since it shipped."""
    guest_app = (ROOT / "static/guest/app.js").read_text(encoding="utf-8")
    m = re.search(r"BROWSE_VIEWS = new Set\(\[([^\]]*)\]\)", guest_app)
    assert m, "BROWSE_VIEWS must stay a literal Set"
    registered = set(re.findall(r"'([a-z]+-view)'", m.group(1)))
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    fv = browse.index("const _FACET_VIEW")
    facet_views = set(re.findall(r"'([a-z]+-view)'", browse[fv:browse.index("};", fv)]))
    expected = {"search-view", "artists-view", "albums-view", "playlist-view"} | facet_views
    assert expected <= registered, f"missing from BROWSE_VIEWS: {sorted(expected - registered)}"


def test_recently_added_rows_navigate_via_nav_descriptor():
    """Regression (ce-debug): Recently Added rows must hand _appendAlbumRow a nav
    descriptor so the album drill-in renders into THIS list and back returns
    here. Passing null routes showAlbumTracks to the legacy hidden artists-list
    target, so the row looks unclickable. Model: showArtistAlbums."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    start = browse.index("async function loadRecentlyAdded")
    end = browse.index("let yearsData", start)
    block = browse[start:end]
    assert "_appendAlbumRow(el, album, nav)" in block, \
        "Recently Added must pass a nav descriptor to _appendAlbumRow"
    assert "_appendAlbumRow(el, album, null)" not in block, \
        "passing null nav misroutes the album drill-in to the hidden artists-list"
    assert "Recently Added" in block and "reenter" in block, \
        "the nav must carry a Recently Added origin + reenter so back returns here"


# ── Same-title disambiguator: track-count labels on colliding rows (U6) ───────
# Look-alike album rows (same title+artist, e.g. remasters/regional editions
# Plex filed under one title) carry a "N tracks" label ONLY when their track
# counts differ, so the user can tell them apart. Identical-count collisions and
# lone albums stay unlabeled. The pure batch helper is verified in node.

_COUNT_LABEL_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpAlbumCountLabels;"
    "if(typeof f!=='function'){console.error('no __jpAlbumCountLabels hook');process.exit(2);}"
    "console.log(JSON.stringify(f(JSON.parse(process.argv[1]))));process.exit(0);"
)


def _run_count_labels(albums):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; count-label math covered only structurally")
    result = subprocess.run(
        [node, "-e", _COUNT_LABEL_HARNESS, json.dumps(albums)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"count-label node harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    return json.loads(result.stdout)


def test_album_count_labels_flags_only_differing_count_collisions_node_vm():
    """Covers AE5. Same title+artist with DIFFERENT counts → both flagged with
    their counts; same-count collisions (identical-tracklist masters) and lone
    albums → nothing to show."""
    albums = [
        {"id": "A:US", "title": "Further Down the Spiral",
         "artist": "Nine Inch Nails", "track_count": 13},
        {"id": "A:JP", "title": "Further Down the Spiral",
         "artist": "Nine Inch Nails", "track_count": 15},
        {"id": "A:L1", "title": "Loveless", "artist": "My Bloody Valentine", "track_count": 11},
        {"id": "A:L2", "title": "Loveless", "artist": "My Bloody Valentine", "track_count": 11},
        {"id": "A:OK", "title": "OK Computer", "artist": "Radiohead", "track_count": 12},
    ]
    labels = _run_count_labels(albums)
    # FDS split by count; same-count Loveless pair and the lone OK Computer unlabeled.
    assert labels == {"A:US": 13, "A:JP": 15}


def test_album_count_labels_structural():
    """The hook exists and BOTH list renderers consult it — the user hit the
    collision on the Albums tab AND in an artist's releases."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "window.__jpAlbumCountLabels" in browse, (
        "static/browse/index.js must expose window.__jpAlbumCountLabels so the "
        "collision disambiguator is verifiable in node."
    )
    assert browse.count("_albumCountLabels(") >= 3, (
        "_albumCountLabels must be defined AND consulted by both album list "
        "renderers (renderAlbumsItems for the Albums tab and the artist-releases "
        "render that feeds _appendAlbumRow)."
    )


# ── Closing Time admin form (2026-06-24 plan U4) ─────────────────────────────

def test_admin_closing_time_controls_present_and_wired():
    """The Setup form exposes the four Closing Time controls, and admin/app.js
    references all four settings keys (hydrate in loadSettings + save handler)."""
    tmpl = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    for el_id in ("closing-time-enabled", "closing-time-title",
                  "closing-time-artist", "closing-time-message"):
        assert f'id="{el_id}"' in tmpl, f"dashboard.html missing #{el_id}"
    app_js = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    for key in ("closing_time_enabled", "closing_time_title",
                "closing_time_artist", "closing_time_message"):
        # Each key appears at least twice: hydrate (s.<key>) and save (body.<key>).
        assert app_js.count(key) >= 2, f"admin/app.js must hydrate AND save {key}"


def test_closing_banner_non_blocking_on_admin():
    """Lockout fix (2026-06-24): the admin banner must NOT trap interaction. Admin
    mounts playback as a control surface; the shared module renders the is-control
    variant + Resume button; the CSS makes that variant click-through so the host
    can keep queueing and skip/resume to restart."""
    admin = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    assert "controlSurface: true" in admin, "admin must mount playback as a control surface"
    assert "onClosingResume" in admin, "admin must wire the Resume action"
    shared = (ROOT / "static/playback/index.js").read_text(encoding="utf-8")
    assert "is-control" in shared and "closing-time-resume" in shared, (
        "shared module must render the non-blocking control variant + Resume button"
    )
    css = (ROOT / "static/playback/queue.css").read_text(encoding="utf-8")
    m = re.search(r"\.closing-time-overlay\.is-control\s*\{([^}]*)\}", css)
    assert m and "pointer-events: none" in m.group(1), (
        "the admin (is-control) banner container must be click-through "
        "(pointer-events: none) so it doesn't lock the host out"
    )


# ── Browse-load freeze (2026-06-24 ce-debug) ─────────────────────────────────
# Since the cross-server browse-index caching refactor, the warm index returns the
# FULL catalog instantly, so the old single synchronous forEach over every
# artist/album blocked the main thread for seconds on big libraries (frozen tab).
# The render now streams cells in rAF-yielded slices and the top-level rows use one
# delegated click listener instead of ~2 per row. Structural pins + a node VM run
# of the real _renderCellsChunked (precedent: the rail bucket node harnesses).


def test_browse_large_list_render_is_chunked_structural():
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function _renderCellsChunked(" in browse, (
        "the non-blocking chunked renderer must exist (browse-load-freeze fix)."
    )
    assert "window.__jpRenderCellsChunked" in browse, (
        "expose the __jpRenderCellsChunked test hook so the chunking is node-verifiable."
    )
    # Both top-level list views must stream through the chunked renderer rather
    # than a synchronous forEach — a sync build over the full cross-server catalog
    # is the freeze.
    assert browse.count("_renderCellsChunked(column, sorted.length") == 2, (
        "both renderArtistsItems and renderAlbumsItems must route through "
        "_renderCellsChunked; a synchronous forEach over the full list reintroduces "
        "the multi-second main-thread freeze."
    )
    assert "requestAnimationFrame(step)" in browse, (
        "the chunk loop must yield to the browser between slices via rAF."
    )
    # The chunk loop honours each view's generation guard so a superseded build aborts.
    assert "_artistsItemsGen !== gen" in browse and "_albumsItemsGen !== gen" in browse, (
        "the chunked build must abort when a newer render claims the pane."
    )


def test_browse_art_requests_sized_thumbnails():
    """Browse art must request a width-sized thumbnail (w=) + async decode, not the
    full cover — decoding a ~150KB cover to paint a 48px row was the deep-jump
    content-visibility reveal stall (2026-06-25, confirmed via live A/B in
    tools/perf/browse-bench: hiding art dropped the worst reveal task ~600ms→~70ms)."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "/api/art?path=" in browse
    assert "&w=" in browse, "art URLs must carry a width hint (&w=) for resized thumbnails"
    assert 'decoding="async"' in browse, "art must decode off the main thread"


def test_rail_tap_jump_is_instant_not_smooth():
    """The rail tap must jump instantly (direct scrollTop, like the drag-scrub),
    not via scrollIntoView({behavior:'smooth'}). Smooth animates *through* every
    band between origin and target, forcing render of the whole traversal — ~0.6–1s
    of main-thread long tasks per tap on a large library (confirmed live via
    tools/perf/browse-bench, A/B smooth vs instant; 2026-06-24 browse-stall)."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "behavior: 'smooth'" not in browse and 'behavior: "smooth"' not in browse, (
        "no smooth-scroll jumps in the browse module: the rail tap must set "
        "scrollTop directly (instant) so it renders only the destination, not "
        "every band in the traversal."
    )
    # The tap handler resolves the scroll container and sets scrollTop on it.
    assert "scrollRoot.scrollTop = target.offsetTop" in browse, (
        "rail tap-to-jump must position via direct scrollTop on the scroll ancestor."
    )


def test_rail_geometry_is_containment_safe_structural():
    """Rail geometry must not trust one-shot offset reads.

    PREMISE CORRECTED 2026-10-12. This guard was written for
    content-visibility render containment, which 94860db deleted — so its
    original reason is gone and it was flagged three times as possibly
    vestigial. Measured before deciding: it is not. With containment gone,
    a rail tap on the deployed build still needs exactly one correction of
    exactly 40px, on 6 of 7 letters sampled across the whole library
    (the 7th was the final bucket, where scrollTop clamps at max and absorbs
    the error). A constant error at wildly different scroll positions is
    systematic, not drift.

    The cause is the one-shot formula itself, not deferred layout:
    _settleJump's initial write is `target.offsetTop - col.offsetTop`, which
    subtracts the COLUMN's own offset but nothing for the column's ancestors
    between it and the scroller. Measured chain: .list-item offsetTop 0 inside
    .alpha-items-column, which is offsetTop 0 inside .list-with-rail — which is
    itself offsetTop 39 inside .browse-surface. So the formula evaluates to 0
    for the first bucket while the true flush position is 40px down, and the
    convergence loop silently pays that difference on every jump. The loop's
    own correction is rect-based (`target.getBoundingClientRect().top -
    scrollRoot.getBoundingClientRect().top`) and is exact in any offsetParent
    arrangement, which is why it lands.

    So: keep the loop, and treat the 40px as a separate open bug in the
    initial write — making that write rect-based would land flush on the first
    frame instead of visibly nudging one frame later.

    Original 2026-08-04 rationale, retained for history: off-screen cells
    occupied their contain-intrinsic-size ESTIMATE (rail.css) until first
    rendered, so:
    - a single scrollTop write from target.offsetTop lands past the bucket
      start (~4 rows deep on a large library) once the destination band
      realizes at true sizes — jumps must go through _settleJump, which
      re-corrects across frames until the target is flush;
    - an activation-time snapshot of marker offsets drifts by thousands of px
      as cells realize while scrolling (highlight lagged 2-3 letters) — the
      highlight handler must cache marker ELEMENTS (_alphaMarkers) and read
      offsetTop live each firing.
    Behavioral proof: tools/perf/browse-bench.html driven headless (drift
    -266px -> -0.1px with the fix)."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function _settleJump" in browse, (
        "rail jumps need the _settleJump convergence loop. Not for the "
        "containment reason this guard was written for (94860db removed that) "
        "but because the one-shot write `target.offsetTop - col.offsetTop` "
        "ignores the column's ancestors: .list-with-rail sits offsetTop 39 "
        "inside .browse-surface, so every jump lands 40px short and the loop "
        "is what makes it flush (measured 2026-10-12, 6 of 7 letters)."
    )
    call_sites = browse.count("_settleJump(scrollRoot")
    assert call_sites >= 2, (
        f"_settleJump must run on BOTH jump paths (tap handler + drag release); "
        f"found {call_sites} call site(s)."
    )
    assert "_alphaMarkers" in browse, (
        "the highlight handler must keep the marker-element cache (_alphaMarkers) "
        "and read offsets live per firing."
    )
    assert "offsets.push([el.offsetTop" not in browse and "_alphaSortedOffsets" not in browse, (
        "no frozen offset snapshots: an activation-time [offsetTop, key] table "
        "goes stale as content-visibility cells realize their true size."
    )


def test_rail_jump_tap_is_swallowed_wrong_artist_guard():
    """A tap that interrupts an in-flight rail jump must NOT drill in
    (2026-08-08 wrong-artist debug).

    Tapping a letter starts _settleJump, which converges the landing across
    frames as content-visibility cells realize their true size — content is
    still MOVING under the finger. A fast follow-up artist tap during that
    window lands on whatever row is at that pixel mid-motion (R.E.M. instead of
    the aimed-at Rachel Goswell) and, without a guard, drills into it. The
    guard: _settleJump's abort stamps _settleAbortedAt on a tap interrupt, and
    every browse nav entry point (list delegation + artist/release tiles +
    name-links + the year-albums row builder) swallows a drill while
    _tapInterruptedJump() holds; the user's next tap, on settled content, opens
    the right item. Behavioral proof: the guard-verify harness (jump→immediate
    tap = no drill; jump→settle→tap = drill). Hardened 2026-08-08 after code
    review caught the year-albums rail-bearing view as an un-guarded 4th surface."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function _tapInterruptedJump(" in browse and "_settleAbortedAt" in browse, (
        "the wrong-artist guard must exist: _settleJump stamps _settleAbortedAt on "
        "a tap interrupt and _tapInterruptedJump() gates the nav entry points."
    )
    # Only a TAP (pointerdown/touchstart) arms the guard — a wheel/key interrupt
    # means the user took over scrolling, not selecting a row. Assert the code
    # form directly (robust to arrow-fn reformatting; the closure-body regex was
    # brittle and could match the explanatory comment instead of the conditional).
    assert re.search(r"t === 'pointerdown' \|\| t === 'touchstart'", browse), (
        "_settleJump's abort must gate the _settleAbortedAt stamp on pointerdown/touchstart only."
    )
    assert re.search(r"_settleAbortedAt = _nowMs\(\)", browse), (
        "the abort must stamp _settleAbortedAt = _nowMs() (the guard's arming write)."
    )
    # Init must be -Infinity, not 0: a 0 init arms the guard for the first
    # _JUMP_TAP_GUARD_MS of page load (performance.now() starts near 0).
    assert re.search(r"_settleAbortedAt = -Infinity", browse), (
        "_settleAbortedAt must init to -Infinity so the guard is inert before the first jump."
    )
    # Pin the behavioral constants — reducing either silently guts the fix.
    assert re.search(r"_JUMP_TAP_GUARD_MS\s*=\s*250\b", browse), (
        "the tap-guard window must be 250ms; a smaller value evaporates the guard."
    )
    assert re.search(r"_STABLE_FRAMES\s*=\s*3\b", browse) and "++stable >= _STABLE_FRAMES" in browse, (
        "_settleJump must early-exit after 3 consecutive flush frames (reset on any shift)."
    )
    # Guard POLARITY: the gate must bail on true (if (...) return), not the
    # inverted sense. Count the guarded-bail form — it must cover every drill
    # entry point: delegated list handler, artist tile, release tile, BOTH
    # name-link handlers, and the year-albums row (the surface review caught).
    bail_sites = len(re.findall(r"if \(_tapInterruptedJump\(\)\) return", browse))
    assert bail_sites >= 6, (
        "the guard-and-bail (`if (_tapInterruptedJump()) return`) must gate every "
        "rail-bearing drill path (list delegation, artist tile, release tile, both "
        f"name-links, year-albums row); found {bail_sites}."
    )
    # The year-albums view activates a rail (_activateRail) AND builds its own
    # per-row click handler — it must carry the guard (regression: it didn't).
    m = re.search(r"function _renderYearAlbumsItems\(.*?\n  \}", browse, re.S)
    assert m and "_tapInterruptedJump()" in m.group(0), (
        "the year-albums row builder activates a rail, so its row click must be guarded."
    )


def test_browse_top_level_rows_use_event_delegation_structural():
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "function _wireListDelegation(" in browse, (
        "top-level Artists/Albums lists must delegate clicks (throughput half of "
        "the browse-load-freeze fix)."
    )
    assert "_jpItem" in browse, (
        "delegated rows must stash their item object on _jpItem for the handler."
    )
    # The inline list builders must NOT attach a per-row click listener anymore;
    # ~2N listeners + closures were a large share of the build cost. (Drill-in /
    # year / search builders use `row.addEventListener`, not `cell.`.)
    assert "cell.addEventListener('click'" not in browse, (
        "the inline Artists/Albums row builders must be listener-less (delegated); "
        "a per-row click listener reintroduces the 2N-listener build cost."
    )


_CHUNK_NODE_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    # Each performance.now() call advances 100ms (> the 10ms budget), so exactly
    # one cell is built per slice — deterministic proof of yielding + completeness.
    "let clock=0;const rafQ=[];"
    "const mkFrag=()=>({items:[],appendChild(x){this.items.push(x);}});"
    "const ctx={window:{},performance:{now:()=>{clock+=100;return clock;}},"
    "requestAnimationFrame:(cb)=>{rafQ.push(cb);},"
    "document:{createDocumentFragment:mkFrag}};"
    "vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpRenderCellsChunked;"
    "if(typeof f!=='function'){console.error('no __jpRenderCellsChunked hook');process.exit(2);}"
    "const drain=()=>{let n=0;while(rafQ.length){rafQ.shift()();if(++n>100000)break;}return n;};"
    # Case A: full build streams to completion across frames; onComplete once.
    "const builtA=[];const colA={total:0,appendChild(fr){this.total+=fr.items.length;}};let doneA=0;"
    "f(colA,5,(i)=>{builtA.push(i);return{i};},()=>false,()=>{doneA++;});"
    "const framesA=drain();"
    # Case B: a stale guard mid-build aborts and suppresses onComplete.
    "const builtB=[];const colB={total:0,appendChild(fr){this.total+=fr.items.length;}};let doneB=0;"
    "f(colB,5,(i)=>{builtB.push(i);return{i};},()=>builtB.length>=3,()=>{doneB++;});"
    "drain();"
    "console.log(JSON.stringify({a:{built:builtA,total:colA.total,done:doneA,frames:framesA},"
    "b:{built:builtB,total:colB.total,done:doneB}}));process.exit(0);"
)


def test_browse_chunked_render_completes_and_aborts_node_vm():
    """Run the REAL _renderCellsChunked in a JS engine: it must build every cell,
    yield across frames (not block), fire onComplete exactly once — and abort
    cleanly (no onComplete) when a superseding render flips the stale guard."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; chunked render covered only structurally")
    result = subprocess.run(
        [node, "-e", _CHUNK_NODE_HARNESS],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    assert result.returncode == 0, (
        f"chunk node harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    data = json.loads(result.stdout)
    a = data["a"]
    assert a["built"] == [0, 1, 2, 3, 4], a["built"]   # every cell built, in order
    assert a["total"] == 5                              # all appended to the column
    assert a["done"] == 1                               # onComplete fired exactly once
    assert a["frames"] >= 2, "render must yield across rAF frames, not block in one pass"
    b = data["b"]
    assert b["built"] == [0, 1, 2], b["built"]          # stale guard stopped the build
    assert b["done"] == 0                               # and suppressed onComplete


# ── U15: onboarding & scan empty states (shared module + admin badge) ─────────

def test_browse_empty_state_picks_source_aware_message():
    """The shared browse module must distinguish the three R19/R20 empty states
    (zero-source, scan-in-progress, scanned-empty) off /api/scan-status, not a
    single generic 'nothing here'. Lives in the shared module (discipline)."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "_renderBrowseEmptyState" in js, "the shared empty-state helper must exist"
    assert "/api/scan-status" in js, "empty state must consult the scan-status surface"
    # The three distinct states are present.
    assert "No music sources connected" in js
    assert "being prepared" in js
    assert "No music found." in js
    # Wired into BOTH top-level browse lists (artists + albums).
    assert js.count("_renderBrowseEmptyState(el,") >= 2


def test_admin_scan_status_badge_wired():
    """The admin Sources panel renders a scan-status badge (scanning /
    scanned-empty) from /admin/scan-status — in static/admin/app.js (admin
    chrome) with its target element in the dashboard template."""
    js = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    assert "renderSourceScanStatus" in js
    assert "/admin/scan-status" in js
    assert "renderSourceScanStatus()" in js  # called from loadSources
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'id="sources-scan-status"' in html


def test_skip_notification_lives_in_shared_playback_module():
    """R22/U16: the skip toast is a single-source shared-playback feature — both
    pages dispatch the track_skipped WS event to the shared module's showSkipped,
    never a per-page renderer (shared-module discipline)."""
    js = (ROOT / "static/playback/index.js").read_text(encoding="utf-8")
    assert "function showSkipped" in js
    assert "skip-note" in js                       # the overlay element/class
    assert "showSkipped," in js                    # exported on the handle
    # Both per-page WS handlers route track_skipped to the shared module.
    for page in ("static/guest/app.js", "static/admin/app.js"):
        src = (ROOT / page).read_text(encoding="utf-8")
        assert "track_skipped" in src and "playbackHandle.showSkipped" in src, page
    # The toast has CSS.
    css = (ROOT / "static/playback/queue.css").read_text(encoding="utf-8")
    assert ".skip-note-overlay" in css


# ── Play-data curation UI (2026-07-03 plan U5/U6) ────────────────────────────

BROWSE_JS = ROOT / "static/browse/index.js"
PLAYBACK_JS = ROOT / "static/playback/index.js"


def test_most_played_admin_remove_item_is_source_pinned():
    """U5 (R4/R7/R8): an admin-only 'Remove from Most Played' kebab item, scoped
    to the Most Played context, with an inline two-step confirm (never native
    confirm) and a non-optimistic POST — all in the shared browse module."""
    js = BROWSE_JS.read_text(encoding="utf-8")
    assert "Remove from Most Played" in js
    assert "ctx.mostPlayed" in js                 # scoped to the Most Played list only
    assert "authMode === 'admin'" in js           # admin-gated on the client
    assert "mostPlayed: true" in js               # loadMostPlayed threads the ctx
    assert "/admin/most-played/remove" in js      # POSTs the admin endpoint
    assert "Confirm: remove" in js                # inline two-step confirm
    assert "window.confirm(" not in js            # never native confirm (blocks the loop)


def test_history_admin_remove_play_is_source_pinned():
    """Play-data curation relocation (2026-07-03 plan, R1/R5/R7): the admin
    "remove this play" affordance moved OFF the shared history strip into the
    Setup -> Recent Plays panel. The strip is now read-only for everyone; the
    panel (admin Setup chrome) owns the POST /admin/history/remove-play call and
    reads each play's added_at, and the strip-scoped chip CSS is gone."""
    admin = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    css = (ROOT / "static/playback/queue.css").read_text(encoding="utf-8")
    dashboard = (ROOT / "app/templates/admin/dashboard.html").read_text(encoding="utf-8")
    # Strip is read-only: the admin mountPlayback history config carries only `el`,
    # with no removePlan hook (the guest strip never passed one either).
    assert "history: { el: '#history-strip' }" in admin
    # The Recent Plays panel is admin-only Setup chrome that owns the removal.
    assert 'id="recent-plays"' in dashboard
    assert "renderRecentPlays" in admin
    assert "/admin/history/remove-play" in admin
    assert "added_at" in admin
    # The strip-scoped chip CSS was removed (base .qi-remove stays for queue-remove).
    assert ".qs-history .qi-remove" not in css


# ── Broad search tier: observer root, abort, stale-chain bound (2026-07-17) ────
# ce-debug of the guest/admin search bifurcation. Three load-bearing behaviors
# in static/browse/index.js's Tier-2 machinery, each pinned against the exact
# regression that caused (or hid) the "guest search is much slower" report:
#   1. The sentinel observer roots on _scrollOwner(el) — the element that
#      ACTUALLY scrolls #search-results (guest: ancestor #content; admin:
#      #search-results' own overflow box, which _findScrollAncestor skips).
#      With the wrong root the tier silently never fired on admin (fixed
#      2026-07-02 in 20b7520, lost in the 546cd36 revert, re-applied here).
#   2. _teardownBroadTier aborts the in-flight page and the fetch carries the
#      signal, so per-keystroke re-queries stop consuming server capacity.
#   3. The forced re-observe self-chain is bounded by _BROAD_STALE_CHAIN so
#      all-duplicates pages (catalog installs: every broad row dedups against
#      Tier 1) and failing sources cannot spin an unbounded serial cascade.


def _broad_tier_source():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    st = browse.index("function _teardownBroadTier")
    en = browse.index("// ── Tab activation hooks", st)
    return browse[st:en]


def test_broad_observer_uses_scroll_owner_root():
    src = _broad_tier_source()
    assert "_scrollOwner(el)" in src, (
        "_setupBroadTier's sentinel observer must root on _scrollOwner(el) so the "
        "broad tier auto-loads on admin, where #search-results is its own scroller "
        "(_findScrollAncestor starts at parentElement and skips it)."
    )
    assert "root: _findScrollAncestor(el)" not in src, (
        "Rooting on _findScrollAncestor(el) leaves admin's sentinel clipped inside "
        "its own scroll box — the tier never fires there (the 546cd36 regression)."
    )


def test_broad_teardown_aborts_inflight_page():
    src = _broad_tier_source()
    teardown = src[:src.index("function _setupBroadTier")]
    assert "_broad.abort" in teardown and ".abort()" in teardown, (
        "_teardownBroadTier must abort the in-flight broad fetch — a stale "
        "keystroke's page otherwise keeps burning per-source semaphore slots."
    )
    assert "signal: b.abort.signal" in src, (
        "The broad-page fetch must carry the tier's AbortController signal."
    )
    assert "AbortError" in src, (
        "The page loader must swallow its own teardown abort (not count it as a "
        "stale/failed page)."
    )


def test_broad_stale_chain_is_bounded():
    src = _broad_tier_source()
    assert "_BROAD_STALE_CHAIN" in src, (
        "The forced re-observe self-chain must be bounded: all-duplicates pages "
        "chained up to BROAD_MAX_PAGES serial live-source calls per query on "
        "catalog installs (2026-07-17 ce-debug)."
    )
    assert "b.stale < _BROAD_STALE_CHAIN" in src, (
        "The finally-block re-observe must gate on the stale counter."
    )
    # Failures count toward the chain so a dead source can't retry-loop forever.
    assert "if (_broad === b) b.stale++;" in src


# ── Plex-player source-lock gray-out (2026-08-04-002 plan U5) ────────────────
# Structural pins for the shared gray-out surface: row class emission in the
# shared renderers, the body-level CSS switch in BOTH templates, the
# dataset.sourceLock wiring in the shared output channel, and the two client
# copies (rejection toast + album partial-add toast).


def test_shared_renderer_stamps_playability_class():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "plex_held === false" in browse and "no-plex-hold" in browse, (
        "makeTrackRow must ALWAYS stamp the no-plex-hold class from the U4 "
        "plex_held flag (backend-independent — dimming is CSS-only via the "
        "body attribute, so an output flip needs no refetch)."
    )


def test_queue_and_history_rows_stamp_playability_class():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert pb.count("no-plex-hold") >= 2 and "plex_held === false" in pb, (
        "applyQueue must stamp no-plex-hold on queue AND history rows — "
        "pre-switch leftovers (until U6 removes them) dim like browse rows, "
        "and the queue_changed WS payload carries plex_held for exactly this."
    )


def test_source_lock_css_switch_in_both_templates():
    for tpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tpl.read_text(encoding="utf-8")
        assert 'body[data-source-lock="plex"]' in src, (
            f"{tpl.name}: dimming must activate ONLY via the body-level "
            "render switch (css-attribute-render-switch shape) — chrome "
            "per-template, behavior shared."
        )
        assert ".no-plex-hold" in src, (
            f"{tpl.name}: the switch must target the shared renderers' "
            "playability class."
        )


def test_source_lock_dataset_wiring_covers_push_and_snapshot():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "dataset.sourceLock" in pb, (
        "applyOutputSession must set body.dataset.sourceLock from the "
        "output_session channel's source_lock field."
    )
    assert "delete document.body.dataset.sourceLock" in pb, (
        "A null source_lock must REMOVE the attribute (clean-absence "
        "selector contract, the body[data-vol-orient] precedent) — not set "
        "an empty string."
    )
    # Both pages funnel EVERY output_session path (WS push + load/reconnect
    # snapshot hydration via resume()/refreshQueueState) through the shared
    # applyOutputSession, so the one wiring above covers reload + reconnect +
    # live flip on guest and admin alike.
    for page in (GUEST_APP, ADMIN_APP):
        src = page.read_text(encoding="utf-8")
        assert "applyOutputSession" in src, (
            f"{page.name}: the output_session event/snapshot must route "
            "through the shared playback module's applyOutputSession."
        )


def test_output_source_lock_toast_is_shared_single_source():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "output_source_lock" in browse, (
        "The shared module must branch the 409 rejection on the "
        "output_source_lock detail (mirroring the 423 queue_locked toast "
        "precedent) — status alone collides with the Flood Control 409."
    )
    assert "This output can only play Plex tracks" in browse, (
        "The client copy for the source-lock rejection lives in the shared "
        "module (one copy for guest + admin)."
    )
    # Single source: the copy must not be forked into the per-page files.
    for page in (GUEST_APP, ADMIN_APP):
        assert "can only play Plex tracks" not in page.read_text(encoding="utf-8")


def test_album_partial_add_toast_reports_filtered_count():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "tracks_filtered" in browse, (
        "addAlbum must read the server's added-vs-filtered counts from the "
        "extended tracks_added response shape."
    )
    assert "unavailable on this output" in browse, (
        'The partial-add toast ("Added N of M — K unavailable on this '
        'output") lives in the shared module.'
    )


# ── Output-switch stranded-tracks confirm dialog (2026-08-04-002 plan U6) ────
# Structural pins for the two-phase switch flow in the admin chrome: the
# structured-409 branch in the Apply handler, the in-page dialog's loading
# discipline, both outcome toast copies, and the cancel no-op.


def test_output_switch_confirm_dialog_wired_on_structured_409():
    src = ADMIN_APP.read_text(encoding="utf-8")
    # api() must surface status + parsed detail — without these the Apply
    # handler cannot distinguish the structured 409 from any other failure.
    assert "err.status = resp.status" in src and "err.detail = detail" in src, (
        "The admin api() helper must attach status and the parsed JSON "
        "detail to thrown errors (the U6 dialog branches on them)."
    )
    assert "d.reason === 'output_switch_confirm'" in src, (
        "The Apply handler must open the confirm dialog ONLY on the "
        "structured 409 (detail.reason === 'output_switch_confirm') — a "
        "plain-string 409 (stale verdict / activate failure) must keep its "
        "existing recheck path, never the dialog."
    )
    assert "showOutputSwitchConfirm(d.stranded_count" in src, (
        "The dialog must receive the server's stranded_count for its copy."
    )
    assert "can't play on this device and will be removed" in src, (
        "The dialog copy must warn what the confirm does."
    )
    tpl = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert ".switch-confirm-overlay" in tpl and ".switch-confirm-card" in tpl, (
        "The dialog styles live in the admin template (admin-only chrome)."
    )


def test_output_switch_confirm_loading_state_disables_controls():
    src = ADMIN_APP.read_text(encoding="utf-8")
    assert "if (inFlight) return;" in src, (
        "The Confirm click must be guarded against double-submit while the "
        "second POST is in flight."
    )
    assert "confirmBtn.disabled = true" in src and "cancelBtn.disabled = true" in src, (
        "Both dialog controls must disable during the in-flight POST (the "
        "dialog is not dismissable mid-flight)."
    )
    assert "confirmBtn.disabled = false" in src and "cancelBtn.disabled = false" in src, (
        "A failed confirm must re-enable the controls so the admin can "
        "retry or cancel."
    )


def test_output_switch_confirm_toast_copies():
    src = ADMIN_APP.read_text(encoding="utf-8")
    assert "res.removed_count" in src, (
        "The success toast must report the server's ACTUAL removed count "
        "(recomputed at confirm time), never the warned count."
    )
    assert "Removed ${removed} unplayable track" in src, (
        'Success toast copy ("Removed N unplayable tracks") must live in '
        "the dialog's confirm path."
    )
    assert "Could not switch output — queue was not changed" in src, (
        "Failure toast copy must state that the queue was not changed."
    )


def test_output_switch_confirm_cancel_is_noop():
    src = ADMIN_APP.read_text(encoding="utf-8")
    assert ("cancelBtn.addEventListener('click', () => { "
            "if (!inFlight) overlay.remove(); });") in src, (
        "Cancel must be a pure dismiss — no request, no state change "
        "(AE2: reject leaves queue and output untouched) — and refuse "
        "dismissal mid-flight."
    )
    assert "e.target === overlay && !inFlight" in src, (
        "The backdrop click-dismiss must carry the same mid-flight guard."
    )


# ── Review fixes JFR-1 / JFR-3 (feat/plex-player-output consolidated pass) ───


def test_output_session_snapshot_paths_guarded_by_generation():
    """JFR-1: the output_session snapshot/push ordering guard. A WS push
    landing during a snapshot fetch's await bumps the generation; the stale
    snapshot must skip its applyOutputSession (never re-locking UI the push
    just unlocked). Pins the guard symbol plus BOTH snapshot paths — the
    shared module's resume() and admin's refreshQueueState."""
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert "let _osGen = 0;" in pb, (
        "The shared playback module must own the output_session generation "
        "counter (_recentPlaysGen house pattern)."
    )
    assert "_osGen++" in pb, (
        "Every applied output_session payload must bump the generation so "
        "in-flight snapshot fetches see it moved."
    )
    assert "const osGen = _osGen;" in pb, (
        "resume() must capture the generation BEFORE its fetch await."
    )
    assert "osGen === _osGen) applyOutputSession(" in pb, (
        "resume()'s snapshot apply must be generation-guarded post-await."
    )
    assert "outputSessionGen" in pb, (
        "The handle must expose the generation for the admin page's own "
        "snapshot path."
    )
    admin = ADMIN_APP.read_text(encoding="utf-8")
    assert "const osGen = playbackHandle.outputSessionGen();" in admin, (
        "refreshQueueState must capture the generation before its fetch."
    )
    assert "osGen === playbackHandle.outputSessionGen()" in admin, (
        "refreshQueueState's snapshot apply must be generation-guarded."
    )


def test_output_switch_confirm_overlay_is_singleton():
    """JFR-3a: showOutputSwitchConfirm removes any existing overlay before
    appending — last intent wins; two dialogs can never stack and both be
    confirmed."""
    src = ADMIN_APP.read_text(encoding="utf-8")
    fn = src.split("function showOutputSwitchConfirm", 1)[1]
    create = fn.index("document.createElement")
    assert ("querySelectorAll('.switch-confirm-overlay')" in fn[:create]
            and ".remove()" in fn[:create]), (
        "showOutputSwitchConfirm must remove existing .switch-confirm-overlay "
        "elements BEFORE building the new dialog (singleton, last intent wins)."
    )


def test_apply_output_click_has_inflight_guard():
    """JFR-3b: the Apply handler carries an in-flight busy guard (the house
    _surpriseBusy pattern) so a double-click cannot race two POSTs (and
    two structured 409s → two dialogs)."""
    src = ADMIN_APP.read_text(encoding="utf-8")
    assert "let _applyOutputBusy = false;" in src
    assert "if (_applyOutputBusy) return;" in src, (
        "The Apply click must bail while a press is in flight."
    )
    assert "_applyOutputBusy = true;" in src
    handler = src.split("btn-apply-output", 2)[-1]
    assert "finally" in handler and "_applyOutputBusy = false;" in handler, (
        "The busy flag must clear in a finally so a failed Apply re-enables "
        "the button path."
    )


# ── Foreign-controller banner copy (2026-08-04-002 plexplayer plan U7) ───────
# The plexplayer backend yields to a foreign Plex controller by landing the
# session IDLE_PAUSED with idle_paused_reason="foreign_controller"; the admin
# banner must render the dedicated re-activate copy for that reason (not the
# generic "is back but playback stays paused" outage phrasing — the device
# never went away).


def test_admin_banner_has_foreign_controller_copy():
    js = ADMIN_APP.read_text(encoding="utf-8")
    fn = js.split("function renderOutputSessionBanner", 1)[1]
    fn = fn.split("\nfunction ", 1)[0] if "\nfunction " in fn else fn
    assert "foreign_controller" in fn, (
        "renderOutputSessionBanner must branch on "
        "idle_paused_reason === 'foreign_controller'"
    )
    assert "Another Plex controller took the device" in fn
    assert "re-activate to " in fn and "resume jukeplox control" in fn


# ── admin scan badge surfaces refresh failures (fresh-install audit F2) ──────
# A failed catalog/browse refresh was logs-only while the rescan endpoint
# returned ok — the badge stayed green over a broken refresh. The badge must
# have a refresh_failed branch, and 'scanning' must take precedence over it
# (a running retry is the more useful signal).

def test_admin_scan_badge_has_refresh_failed_branch():
    src = ADMIN_APP.read_text(encoding="utf-8")
    fn = src[src.index("async function renderSourceScanStatus"):]
    fn = fn[:fn.index("\n}")]
    assert "refresh_failed" in fn, (
        "renderSourceScanStatus must render the scan-status refresh_failed field"
    )
    assert "refresh failed" in fn.lower()
    # Precedence: the scanning branch must be checked before the failure branch.
    assert fn.index("s.scanning") < fn.index("refresh_failed")


# ── guest search explains the first-crawl indexing window (audit F10) ────────
# During the initial catalog crawl the browse index fills in seconds while the
# track catalog takes ~30 minutes: search showed albums with silently absent
# tracks, or a bare "No results." when nothing matched yet. The shared search
# renderer must consult /api/scan-status BEFORE assembling the DOM and explain
# indexing in BOTH shapes (empty tracks with other hits, and all-empty).

BROWSE_JS = ROOT / "static/browse/index.js"


def test_search_renderer_consults_scan_status_before_dom_assembly():
    src = BROWSE_JS.read_text(encoding="utf-8")
    fn = src[src.index("async function renderSearchResults"):]
    fn = fn[:fn.index("\n  // ── Tier 2")]
    # Status is awaited before the DOM wipe (single render pass, no reflow).
    assert fn.index("_searchScanStatus") < fn.index("el.innerHTML = ''")
    # Mixed-results shape: hint rendered in the Tracks slot while scanning.
    assert "Tracks are still being indexed" in fn
    # All-empty (!any) shape: scanning-aware replacement for "No results."
    assert "still being indexed" in fn[fn.index("if (!any)"):]


def test_search_indexing_hint_is_single_source_shared_module():
    for rel in ("static/guest/app.js", "static/admin/app.js"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "still being indexed" not in src, (
            f"{rel} must not fork the search indexing hint — it lives in "
            "static/browse/index.js (shared-module discipline)"
        )


# ── Added-to-queue: in-place sweep + persistent ♪ ember ──────────────────────
# 2026-08-10 plan (docs/plans/2026-08-10-002): tapping a track row confirms the
# queue-add ON the row (scheme-colored Spark Sweep) and leaves a persistent ♪
# ember while the track is queued, live for every client via queue_changed and
# auto-clearing when the track plays. All rendering lives in the shared browse
# module. These pins lock the load-bearing invariants a text scan can see.

QUEUE_BROWSE_JS = ROOT / "static/browse/index.js"


def test_queue_ember_decoration_mirrors_ratings_pattern():
    """Membership-driven ember: an idempotent per-row applier + a full-list sweep
    over the same selector the ratings decoration uses, applied at build in
    makeTrackRow, and an applyQueue handle that rebuilds the set (so a played/
    removed track drops out → auto-clear)."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    assert "function _applyQueuedEmber(row)" in browse
    assert "function _redecorateQueued()" in browse
    assert ".list-item.track-row[data-track-id]" in browse
    # rebuilt wholesale (not merged) so clearing happens by set-rebuild
    assert "applyQueue: (queueItems) =>" in browse
    assert "_queuedIds = next" in browse
    # applied at build time so fresh renders (navigation/search) self-correct
    m = re.search(r"function makeTrackRow\b.*?\n  \}", browse, re.S)
    assert m and "_applyQueuedEmber(row)" in m.group(0), (
        "makeTrackRow must decorate the row with the queued ember at build time."
    )


def test_queue_ember_is_at_visible_element_with_accessible_name():
    """The ember must be a real, AT-visible element with an accessible name
    (aria-label 'in queue'), never a pseudo-element (invisible to AT)."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    assert "createElement('span')" in browse and "'jp-qember" in browse
    assert "em.setAttribute('aria-label', playing ? 'playing now' : 'in queue')" in browse, (
        "the ♪ ember must carry aria-label 'in queue', or 'playing now' for the current "
        "track (the glyph is decorative to AT)."
    )


def test_queue_add_inplace_replaces_success_toast():
    """On a 200 single-track add the in-place sweep + AT announcement fire on the
    tapped row; the corner success toast is only the no-visible-row fallback.
    Error/lock/source-lock toasts remain (a bare _config.toast scan can't tell
    success from error — they share the call form — so pin the specific success
    string's position instead)."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    fn = browse[browse.index("async function addTrack"):browse.index("async function addAlbum")]
    assert "_playQueueMorph(" in fn and "_announceQueue(" in fn
    assert "_queuedIds.add(trackId)" in fn, "the add path must optimistically mark membership."
    # in-place fires before the corner success toast (which is the fallback branch)
    assert fn.index("_playQueueMorph(") < fn.index("_config.toast('Added to queue!')"), (
        "the in-place morph must be the primary success path; the success toast is the fallback."
    )
    # error/lock paths keep their toasts
    assert "'Queuing is paused by the host'" in fn
    assert "_SOURCE_LOCK_MSG" in fn
    # makeTrackRow hands the tapped row to addTrack so the correct row animates
    assert "addTrack(track.track_id || track.id, track.title, track, null, null, row)" in browse


def test_queue_retap_shortcircuits_duplicate_without_toast():
    """Re-tapping an already-queued row is a client-side no-op: skip the POST and
    the duplicate toast, pulse the ember. Only for a plain add — a source-
    specified 'Play From Source…' reorder still POSTs."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    fn = browse[browse.index("async function addTrack"):browse.index("async function addAlbum")]
    assert "!sourceServerName && trackId && _isQueuedOrPlaying(trackId)" in fn, (
        "queued OR playing now: the playing track is not re-queueable either")
    assert "_emberPulse(" in fn
    # the short-circuit returns before the POST
    assert fn.index("_isQueuedOrPlaying(trackId)") < fn.index("_api('POST'"), (
        "the re-tap no-op must return before the enqueue POST."
    )


def test_queue_morph_reduced_motion_and_timer_hygiene():
    """The morph is dual-gated for reduced motion (JS guard skips the sweep; the
    ember/announcement still fire) and uses a cancelable per-row timer cleared
    before start (no stacked sweeps on re-tap / re-render)."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    assert "function _prefersReducedMotion()" in browse
    assert "prefers-reduced-motion: reduce" in browse
    morph = browse[browse.index("function _playQueueMorph"):browse.index("function _emberPulse")]
    assert "_prefersReducedMotion()" in morph, "the morph must skip animating under reduced motion."
    assert "_queueMorphTimers" in morph and "clearTimeout(prev)" in morph, (
        "the per-row morph timer must be cancelable and cleared before start."
    )


def test_queue_indicator_css_scheme_following_and_single_source():
    """Sweep/ember CSS is injected once from the shared browse module (no new
    <link>) and re-colors with the active scheme (accent-grad / on-accent /
    accent-ui), with a reduced-motion CSS fallback."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    assert "id = 'jp-queue-styles'" in browse or "jp-queue-styles" in browse
    assert "var(--accent-grad" in browse, "the sweep must ride the scheme accent gradient."
    assert "var(--on-accent" in browse, "the confirm text must use --on-accent."
    assert "var(--accent-ui" in browse, "the ember must use --accent-ui."
    assert "@media (prefers-reduced-motion: reduce)" in browse
    # no new stylesheet <link> introduced in either template
    for tmpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        src = tmpl.read_text(encoding="utf-8")
        assert "jp-queue-styles" not in src, (
            f"{tmpl.name}: queue-indicator CSS ships from the browse module, not the template."
        )
    # the indicator lives in the shared module, not forked into per-page files
    for rel in ("static/guest/app.js", "static/admin/app.js"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "_applyQueuedEmber" not in src and "jp-qember" not in src, (
            f"{rel} must not fork the queue ember — it lives in static/browse/index.js."
        )


def test_queue_membership_fed_from_pages_live_and_snapshot():
    """Both pages push membership into browse from the queue_changed branch AND
    refreshQueueState (load / ws.onopen / visibilitychange) — four call sites —
    so live updates, fresh-nav hydration, and reconnect resync all converge.
    No new top-level symbol is added (edits inside existing handlers)."""
    guest = GUEST_APP.read_text(encoding="utf-8")
    admin = ADMIN_APP.read_text(encoding="utf-8")
    assert guest.count("browseHandle.applyQueue(") >= 2, (
        "guest must feed browse from both queue_changed and refreshQueueState."
    )
    assert admin.count("browseHandle.applyQueue(") >= 2, (
        "admin must feed browse from both queue_changed and refreshQueueState."
    )
    # null-guarded (browse mounts in an IIFE; a broadcast can race first paint)
    assert "if (browseHandle) browseHandle.applyQueue" in guest
    assert "if (browseHandle) browseHandle.applyQueue" in admin


def test_queue_live_region_is_polite_status():
    """A visually-hidden polite live region carries the AT confirmation — the sole
    confirmation on the reduced-motion path (sweep skipped, toast suppressed)."""
    browse = QUEUE_BROWSE_JS.read_text(encoding="utf-8")
    assert "function _announceQueue" in browse
    assert "setAttribute('role', 'status')" in browse
    assert "setAttribute('aria-live', 'polite')" in browse
    assert "jp-sr-only" in browse
def test_gapless_toggle_lives_in_output_section():
    """2026-10-05 save-model U1. The toggle sat in Settings, where it only took
    effect on a Save Settings press that an operator can scroll past — the
    reported failure was a production instance running with gapless off because
    the box was ticked and the button never pressed. It now lives in Output,
    which commits on change."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert html.count('id="gapless-enabled"') == 1, (
        "the gapless toggle must appear exactly once — a duplicate id means the "
        "move copied rather than relocated."
    )
    output_at = html.index('<section id="output">')
    gapless_at = html.index('id="gapless-enabled"')
    # The first section opening after Output bounds it.
    next_section = html.index("<section id=", output_at + 1)
    assert output_at < gapless_at < next_section, (
        "the gapless toggle must sit inside the Output section, not Settings."
    )


def test_gapless_commits_on_change_and_left_the_save_batch():
    """Commit-on-change, and — the half that actually prevents a regression —
    removed from the batched Save collector. Leaving the read in place would let
    a Save Settings press re-send whatever the checkbox showed at page load,
    silently reverting a toggle made since."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert "body.gapless_enabled" not in js, (
        "the Save Settings collector must not read the gapless checkbox — the "
        "Output section owns it now."
    )
    assert "'gapless-enabled', 'gapless_enabled'" in js, (
        "gapless must be registered in the shared commit-on-change helper, not "
        "wired by a second hand-rolled copy of the same sequence."
    )


# The 15 controls admitted to commit-on-change, as [element, settings key]. All
# three admission rules hold for each: the value is final the instant it
# changes, committing it does not change what the box does on its own, and its
# key is not in the server's appearance-broadcast set.
COMMIT_ON_CHANGE = [
    ("gapless-enabled", "gapless_enabled"),
    ("queue-end-length-limit", "queue_end_length_limit"),
    ("lyrics-contribute-enabled", "lyrics_contribute_enabled"),
    ("ratings-visible-to-guests", "ratings_visible_to_guests"),
    ("tags-visible-to-guests", "tags_visible_to_guests"),
    ("guest-radio-control", "guest_radio_control"),
    ("guest-bulk-add", "guest_bulk_add"),
    ("facet-genre", "facet_genre"),
    ("facet-years", "facet_years"),
    ("facet-mostplayed", "facet_mostplayed"),
    ("facet-recentlyadded", "facet_recentlyadded"),
    ("facet-highestrated", "facet_highestrated"),
    ("facet-radio", "facet_radio"),
    ("surprise-source-mode", "surprise_me_source_mode"),
    ("surprise-diversity", "surprise_me_diversity"),
    ("volume-orientation", "volume_orientation"),
    ("plex-refresh-hour", "plex_refresh_hour"),
]

# Deferred: the value is incomplete mid-edit (numbers, Closing Time texts),
# committing would change what the box does alone (end-behavior starts an
# auto-DJ), or the key repaints every guest through the appearance broadcast.
DEFERRED_KEYS = [
    "queue_end_behavior", "rail_mode", "default_scheme", "default_view",
    "rating_style", "surprise_me_enabled", "rail_alpha_mode",
    "rail_artist_threshold", "rail_album_threshold", "popular_random_threshold",
    "resume_window_minutes", "random_min_seconds", "random_max_seconds",
    "most_played_display_limit", "closing_time_enabled", "closing_time_title",
    "closing_time_artist", "closing_time_message",
]


@pytest.mark.parametrize("element,key", COMMIT_ON_CHANGE)
def test_admitted_control_commits_and_left_the_save_batch(element, key):
    """2026-10-05 save-model U2. Each admitted control is registered on the
    shared helper AND absent from the Save collector. Both halves matter: the
    first makes the press unnecessary, the second stops a later press from
    re-sending a page-load value over a commit made since (or made in a
    different tab)."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert "'%s', '%s'" % (element, key) in js, (
        "%s must be registered in the commit-on-change helper." % element
    )
    assert "body.%s" % key not in js, (
        "%s commits on change; the Save collector must not also send it." % key
    )


@pytest.mark.parametrize("key", DEFERRED_KEYS)
def test_deferred_key_still_travels_on_save(key):
    """The other half of the split: deferring is only safe while Save still
    sends these. A key that left the collector without joining the helper is
    silently unwritable from the UI."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert key in js, "%s must still be sent by the Save Settings collector." % key


def test_commit_helper_is_single_source_with_one_failure_behaviour():
    """One helper, one failure behaviour. A second hand-rolled copy is how the
    revert-on-failure half goes missing from one control and nobody notices."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert js.count("async function commit(") == 1, (
        "exactly one shared commit helper — a parallel copy is what the "
        "single-source standard exists to prevent."
    )
    helper = re.search(
        r"async function commit\((.*?)\n  \}\n", js, re.S
    )
    assert helper, "the commit helper must be findable for shape checks."
    body = helper.group(1)
    assert "'/admin/settings'" in body and "{ [key]: value }" in body, (
        "it must POST exactly one key per commit — a partial body."
    )
    assert "c.disabled = true" in body and "c.disabled = false" in body, (
        "the control must be locked for the duration of the write."
    )
    assert "revert()" in body, (
        "a rejected commit must put the control back where it was — the "
        "load-bearing half of the flood-control shape."
    )


def test_commit_toasts_coalesce_but_never_swallow_a_failure():
    """showToast is a singleton on one shared timer, so a burst of commits
    clobbers itself down to the last message. Successes collapse into a count;
    a failure displaces the pending success rather than being absorbed, because
    reporting '3 settings saved' when one was rejected is the one outcome
    coalescing must not produce."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert re.search(r"const COALESCE_MS = \d+;", js), (
        "the coalescing window must be one named constant, not a per-call-site "
        "literal."
    )
    assert "okKeys.size + ' settings saved'" in js and "okKeys.add(key)" in js, (
        "coalesced successes count DISTINCT controls, so one checkbox toggled twice "
        "says 'Setting saved' (rig review 2026-12-23), while three different "
        "controls still name the count."
    )
    failure = re.search(r"function noteFailure\((.*?)\n  \}\n", js, re.S)
    assert failure, "a distinct failure path must exist."
    body = failure.group(1)
    assert "okKeys.clear()" in body and "clearTimeout(okTimer)" in body, (
        "a failure must cancel the pending coalesced success, not queue behind it."
    )
    assert "label" in body, "the failure toast must name the control."


def test_info_icon_click_cannot_commit():
    """The ⓘ buttons sit inside these labels, and a label forwards its click to
    the control it wraps — which, now that these controls commit on change,
    would turn reading the help text into a write. preventDefault on the
    bubbling click is what stops it."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    popover = re.search(
        r"const icon = e\.target\.closest\('\.info-i'\);(.*?)\n", js, re.S
    )
    assert popover, "the ⓘ popover handler must exist."
    after = js[js.index("const icon = e.target.closest('.info-i');"):][:400]
    assert "e.preventDefault()" in after, (
        "clicking an ⓘ must not forward to the control its label wraps."
    )
# ── Pending-change state (2026-10-05 settings save-model U3) ────────────────

def test_static_cue_distinguishes_the_two_save_models():
    """R13. The question that caused the original bug — "is this control the
    commit?" — is answered before the operator touches anything, by a tag that
    is present whether or not something is pending. Pending-state chrome alone
    answers it only after the mistake."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert "'save-tag is-instant'" in js or "is-instant" in js, (
        "committing rows must carry a static cue."
    )
    assert "'instant'" in js and "'needs save'" in js, (
        "both cue labels must exist — one alone cannot distinguish two "
        "populations."
    )
    assert ".save-tag.is-instant" in html and ".save-tag.is-deferred" in html, (
        "both cue variants need styles in the template's inline <style>."
    )
    # Single source: the admitted list lives in the commit block, which stamps
    # its rows; the cue pass reads the stamp rather than keeping a second copy.
    assert "row.dataset.saveMode = 'instant'" in js, (
        "the commit block must stamp the rows it owns."
    )
    assert "dataset.saveMode === 'instant'" in js, (
        "the cue pass must read that stamp, not re-list the admitted controls."
    )


def test_cue_widens_the_leading_label_to_keep_one_control_column():
    """The cue sits inside the leading label, so the old `min-width: 168px`
    would let it push each row's controls to a different x. This is the one
    pre-existing rule the save-model work modifies; if it reverts, the Setup
    page's control column goes ragged rather than breaking visibly."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    rule = re.search(
        r"#settings \.panel-row > label:first-child,\s*"
        r"#output \.panel-row > label:first-child \{([^}]*)\}",
        html,
    )
    assert rule, "the leading-label rule must cover both Settings and Output."
    body = rule.group(1)
    # A fixed basis, not a floor. Measured in a real engine, the longest label
    # ("Default browse/search view:") comes to 247px: under a min-width it
    # simply pushes that one row's controls out of the column, which is the
    # exact failure this rule exists to prevent.
    assert "flex: 0 0 248px" in body, (
        "the label must be a FIXED-width flex item, not a min-width floor."
    )
    assert "inline-flex" in body and "space-between" in body, (
        "text left, tag right — otherwise the tag does not right-align."
    )
    assert "min-width: 168px" not in html, (
        "the old narrower rule must be gone, not shadowed."
    )


def test_unsaved_flag_is_a_reserved_column_so_geometry_cannot_shift():
    """The marker is a slot present on every deferred row from load, hidden
    with `visibility` so its box stays in layout. Going pending only reveals
    it. An inline marker inserted on change pushes the controls right and, on a
    wrapping flex row, can add a line and change the row's height — so this is
    'reflow is impossible', not 'reflow is small'."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    rule = re.search(r"\.row-status \{([^}]*)\}", html)
    assert rule, "the reserved slot needs a style."
    assert "visibility: hidden" in rule.group(1), (
        "the slot must be hidden with visibility, not display — display:none "
        "removes the box from layout and reintroduces the reflow."
    )
    assert "display: none" not in rule.group(1), "that would vacate the box."
    assert ".panel-row.is-pending .row-status { visibility: visible; }" in html, (
        "going pending must only reveal the existing box."
    )
    assert "slot.className = 'row-status'" in js and "row.appendChild(slot)" in js, (
        "the slot is created at tag time, for every deferred row, not on change."
    )
    assert "slot.textContent = 'unsaved'" in js, (
        "the marker must carry text — colour alone is not a cue."
    )


def test_pending_marker_sits_on_the_row_never_inside_the_label():
    """The ⓘ buttons live in these labels and a label forwards clicks to its
    control; a marker added inside one is a hijack waiting to happen. The row
    is also the element that already carries `is-inactive`, so this reuses a
    shape the template has."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert "r.classList.add('is-pending')" in js, (
        "the marker must be a class on the .panel-row."
    )
    assert "lead.appendChild(tag)" in js, "only the static cue goes in the label."
    assert "lead.appendChild(slot)" not in js, (
        "the pending marker must not be appended inside the label."
    )


def test_pending_baseline_is_the_get_response_not_the_dom():
    """Hydration defaults are deliberately inconsistent (`!== false` for
    default-on flags, `!!` for default-off) and numerics hydrate `|| ''`, so a
    stored 0 renders empty. A DOM baseline would report changes nobody made.
    The snapshot is published after the full hydrate and inside the same try —
    a throw mid-hydrate leaves the form half-populated, and a baseline taken
    outside would record defaults for the fields that never got written."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    hydrate = re.search(r"async function loadSettings\(\) \{(.*?)\n\}\n", js, re.S)
    assert hydrate, "loadSettings must be findable."
    body = hydrate.group(1)
    dispatch = "jp:settings-hydrated"
    assert dispatch in body, "the baseline must be published from loadSettings."
    # Inside the try: the publish must precede the handler's own `} catch {}`.
    assert body.index(dispatch) < body.index("} catch {}"), (
        "the snapshot must be taken inside the hydrate's try, so a throw "
        "mid-hydrate publishes no baseline at all rather than a partial one."
    )
    # After the hydrate: every field write must come first.
    assert body.index("resumeWindow.value") < body.index(dispatch), (
        "the snapshot must be taken after the full hydrate."
    )
    assert "base = e.detail" in js, "the pending block must consume it."


def test_failed_save_keeps_marks_and_success_rebases():
    """State is set after the outcome, never before: the server applies nothing
    on a 4xx, so a rejected Save must leave every mark exactly where it was."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    handler = re.search(
        r"getElementById\('btn-save-settings'\)\.addEventListener\('click'.*?\n\}\);",
        js,
        re.S,
    )
    assert handler, "the Save handler must be findable."
    body = handler.group(0)
    ok = body.index("showToast('Settings saved')")
    assert "loadSettings();" in body and body.index("loadSettings();") > ok, (
        "the rebase must happen on the success path only — re-reading on "
        "failure would clear marks for changes the server rejected."
    )
    catch_at = body.index("catch")
    assert body.index("loadSettings();") < catch_at, (
        "the rebase must sit in the try, not the catch."
    )


def test_pending_bar_is_opaque_reduced_motion_aware_and_count_gated():
    """A translucent fixed bar smears the content scrolling under it. And it
    must still APPEAR under a reduced-motion preference — dropping the slide is
    the accommodation; dropping the bar is a bug."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    rule = re.search(r"#pending-bar \{([^}]*)\}", html)
    assert rule, "the bar needs a style."
    assert "background: var(--surface2)" in rule.group(1), (
        "the bar needs its own opaque background."
    )
    assert "calc(100vw - 112px)" not in rule.group(1), (
        "do not inherit .undo-snack's clearance — it was tuned for the "
        "appearance gear, which Setup never renders."
    )
    assert re.search(
        r"@media \(prefers-reduced-motion: reduce\) \{ #pending-bar \{ transition: none; \} \}",
        html,
    ), "reduced motion must drop the slide, not the bar."
    assert "bar.classList.toggle('show', out.count > 0)" in js, (
        "the bar exists only when something is pending."
    )
    assert 'id="pending-save"' in html and 'id="pending-cancel"' in html, (
        "the bar carries its own Save and Cancel."
    )


def test_bar_save_drives_the_existing_save_and_cancel_restores():
    """One save path. The bar duplicating the collector is how the two drift."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert re.search(
        r"pending-save'\)\) \{.*?getElementById\('btn-save-settings'\).*?\.click\(\)",
        js,
        re.S,
    ), "the bar's Save must drive the page's Save button, not re-collect."
    assert re.search(
        r"pending-save'\)\) \{.*?btn-save-pattern-rules.*?btn-save-exclusions",
        js,
        re.S,
    ), (
        "a bar counting the rule editors must also save them — otherwise it "
        "reports three changes and saves two."
    )
    assert re.search(
        r"pending-cancel'\)\) \{.*?loadSettings\(\);.*?loadRuleEditors\(\);", js, re.S
    ), "Cancel restores by re-reading, so 'original' has one definition."


def test_toast_and_bar_carry_live_regions():
    """#toast had no aria-live, so every save outcome was silent to assistive
    tech — the same 'looked fine, wasn't saved' failure for a different user."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(
        r'<div class="toast" id="toast"[^>]*aria-live="polite"', html
    ), "the toast must announce save outcomes."
    assert re.search(r'id="pending-bar"[^>]*aria-live="polite"', html), (
        "a change in pending count must be announced."
    )


# The counting rule, exercised in a real JS engine rather than pinned by text.
# Text patterns cannot prove the dedupe, and the dedupe is exactly where the
# mockup was wrong: it showed "1 Unsaved Change" while two rows were marked.
_PENDING_CASES = [
    # (dirty keys, expected "count:rows")
    ([], "0:"),
    # One field of a four-field group that shares ONE row: one change.
    (["a1"], "1:0"),
    # Two fields of that same group: still one change, not two.
    (["a1", "a2"], "1:0"),
    # The mockup's bug: a group edit plus an unrelated edit must report TWO.
    (["a1", "e"], "2:0,4"),
    # A group spanning two rows marks both and counts once.
    (["b1"], "1:1,2"),
    # Two UNGROUPED fields sharing a row (the guest-n / guest-m shape): one.
    (["c", "d"], "1:3"),
    (["c", "e"], "2:3,4"),
    (["a1", "b2", "e"], "3:0,1,2,4"),
]


def test_pending_unit_counting_in_node():
    """Runs the real pendingUnits over the row shapes that actually occur:
    a four-field single-row group (Closing Time), a multi-row group (the
    alpha-mode trio), and two ungrouped fields sharing a row (guest-n/m)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; pending counting covered only structurally")
    src = ADMIN_APP.read_text(encoding="utf-8")
    fn = re.search(
        r"\n  function pendingUnits\(groups, rowOf, dirty\) \{.*?\n  \}\n", src, re.S
    )
    assert fn, (
        "pendingUnits must stay extractable — it is the only part of the "
        "pending bookkeeping that can be run outside a browser."
    )
    cases = [c[0] for c in _PENDING_CASES]
    harness = (
        fn.group(0)
        + "const G=[['a1','a2','a3','a4'],['b1','b2']];"
        "const R={a1:0,a2:0,a3:0,a4:0,b1:1,b2:2,c:3,d:3,e:4};"
        "const out=JSON.parse(process.argv[1]).map(d=>{"
        "const o=pendingUnits(G,R,d);return o.count+':'+o.rows.join(',');});"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(
        [node, "-e", harness, json.dumps(cases)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"pendingUnits threw:\n{result.stderr}"
    got = json.loads(result.stdout)
    want = [c[1] for c in _PENDING_CASES]
    assert got == want, f"pendingUnits miscounted:\ngot  {got}\nwant {want}"


def test_every_deferred_key_is_tracked_for_pending():
    """A deferred key that Save still sends but the pending tracker does not
    watch is the original bug with extra steps: the operator edits it, nothing
    says so, and navigating away loses it silently."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    block = re.search(r"const FIELDS = \[(.*?)\n  \];", js, re.S)
    assert block, "the tracked-field table must be findable."
    for key in DEFERRED_KEYS:
        assert "key: '%s'" % key in block.group(1), (
            "%s is sent by Save but not tracked for pending state." % key
        )


def test_admitted_keys_are_not_tracked_for_pending():
    """The control arm. A committing control that also showed a pending marker
    would tell the operator to press Save for something already saved."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    block = re.search(r"const FIELDS = \[(.*?)\n  \];", js, re.S)
    assert block
    for _element, key in COMMIT_ON_CHANGE:
        assert "key: '%s'" % key not in block.group(1), (
            "%s commits on change; it must not also be tracked as pending." % key
        )
# ── Navigate-away protection (2026-10-05 save-model U4) ─────────────────────

def test_tab_guard_reads_the_one_pending_count():
    """One guard, one source. The .ptab handler used to confirm on the rule
    editors' own dirty flag; adding a second guard for the settings form would
    prompt twice on a single click, and a parallel flag would drift from the
    count the bar renders."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    guard = re.search(
        r"querySelectorAll\('\.ptab'\)\.forEach\(btn => \{(.*?)\n\}\);", js, re.S
    )
    assert guard, "the .ptab guard must be findable."
    body = guard.group(1)
    assert "window.__jpPendingCount" in body, (
        "the tab guard must read the same count the unsaved-changes bar does."
    )
    assert "confirm(" in body, "it must still ask before leaving."
    assert "editorsDirty" not in body, (
        "the editors are folded into the count now — a second condition here "
        "is how one click produces two prompts."
    )
    # A declined prompt must return WITHOUT touching the hash, or the page
    # navigates anyway and the confirmation was theatre.
    assert re.search(r"\)\) return;\n\s*location\.hash = ", body), (
        "declining must return before the hash is set."
    )


def test_beforeunload_guards_close_and_reload_only_when_pending():
    """The .ptab guard only ever covered in-page navigation; there was no
    beforeunload listener anywhere in this file, so closing the tab on a page
    of unsaved edits lost them without a word. It must stay silent at zero, or
    it prompts on every exit and gets ignored."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    handler = re.search(
        r"addEventListener\('beforeunload', \(e\) => \{(.*?)\n\}\);", js, re.S
    )
    assert handler, "a beforeunload guard must exist."
    body = handler.group(1)
    assert "window.__jpPendingCount > 0" in body, (
        "it must fire only when something is pending, and read the same count."
    )
    assert "return;" in body.split("\n")[1], (
        "the zero case must bail out before preventDefault."
    )
    assert "e.preventDefault()" in body and "e.returnValue" in body, (
        "both are needed for the prompt across browsers."
    )


# ── Save-path reporting (2026-10-05 save-model U6) ──────────────────────────

def test_save_button_exists_and_is_wired():
    """No test referenced the Save button at all — not its existence, not its
    behaviour. Renaming or deleting it broke nothing at test time, which is how
    a save path quietly stops working."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert 'id="btn-save-settings"' in html, "the Save Settings button must exist."
    assert "getElementById('btn-save-settings').addEventListener('click'" in js, (
        "it must be wired."
    )
    assert "api('POST', '/admin/settings', body)" in js, (
        "the handler must POST the collected body."
    )


def test_failed_save_names_the_rejected_field():
    """The server validates everything before persisting, so one bad field
    fails the whole Save and applies nothing. The old bare catch threw away the
    status and detail api() attaches, leaving the operator with N marked rows,
    no way to tell which is wrong, and a retry that fails identically."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    handler = re.search(
        r"getElementById\('btn-save-settings'\)\.addEventListener\('click'.*?\n\}\);",
        js, re.S,
    )
    assert handler
    body = handler.group(0)
    assert "catch {" not in body, "the bare catch discarded the detail."
    assert "err.detail" in body or "err && err.detail" in body, (
        "the handler must read the detail api() attaches."
    )
    # FastAPI's validation shape is a list whose loc ends with the field name;
    # a plain-string detail and a dict detail both also occur on this endpoint.
    assert "Array.isArray(d)" in body and "first.loc" in body, (
        "the FastAPI validation shape must be unpacked to reach the field."
    )
    assert "typeof d === 'string'" in body, "a plain-string detail must report."
    assert "Save rejected" in body, "the toast must say the save was refused."
    assert "jp:settings-rejected" in body, (
        "the rejected field must reach the row-marking block."
    )


def test_rejected_row_is_marked_distinctly_from_pending():
    """'Still pending' and 'refused' are different states. Painting them the
    same leaves the operator re-pressing Save on a value the server will refuse
    again."""
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    js = ADMIN_APP.read_text(encoding="utf-8")
    assert ".panel-row.is-rejected" in html, "a rejected row needs its own style."
    rule = re.search(r"\.panel-row\.is-rejected \{([^}]*)\}", html)
    assert rule and "--danger" in rule.group(1), (
        "rejection reads as danger, not as accent."
    )
    assert ".reject-detail" in html, "the server's message needs somewhere to go."
    assert "row.classList.add('is-rejected')" in js, "the row must be marked."
    assert "det.textContent = d.message" in js, (
        "the server's own message must be shown, not a paraphrase."
    )
    # Editing the refused row clears the complaint it no longer describes.
    assert "r.classList.remove('is-rejected')" in js


def test_save_collector_unguarded_reads_are_enumerated():
    """Six reads in the Save collector dereference an element without a guard,
    so moving any of those controls throws at runtime and the whole Save dies
    silently. Gapless was guarded, which is why it was safe to relocate. This
    test is the tripwire for the next relocation: it fails at test time rather
    than at the operator's next Save press."""
    js = ADMIN_APP.read_text(encoding="utf-8")
    handler = re.search(
        r"getElementById\('btn-save-settings'\)\.addEventListener\('click'.*?\n\}\);",
        js, re.S,
    )
    assert handler
    body = handler.group(0)
    # Named explicitly so a reader sees WHICH controls carry the hazard.
    unguarded = {
        "[name=end-behavior]": "queue_end_behavior",
        "[name=rail-mode]": "rail_mode",
        "[name=default-view]": "default_view",
        "[name=rating-style]": "rating_style",
        "getElementById('guest-n')": "queue_display_n",
        "getElementById('guest-m')": "queue_display_m",
    }
    for probe in unguarded:
        assert probe in body, (
            "%s is no longer read by the Save collector — if it moved, this "
            "list and the collector must change together." % probe
        )
    # And the count is six: a seventh unguarded read is a new hazard that
    # should be added deliberately, not drift in.
    found = re.findall(
        r"(?:querySelector\('\[name=[a-z-]+\]:checked'\)\.value"
        r"|getElementById\('[a-z-]+'\)\.value)",
        body,
    )
    assert len(found) == 6, (
        "expected exactly 6 unguarded reads, found %d: %s" % (len(found), found)
    )


# ── Chromecast gapless warning (2026-10-10, issue #68) ───────────────────────

def test_gapless_cast_warning_present_and_hidden_by_default():
    """The Setup page warns, next to the Gapless checkbox, that Cast skip and
    seek are slow -- measured acoustically at 10-22 s on a WiiM Pro. Hidden
    until the selected connection is Chromecast."""
    tmpl = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'id="gapless-cast-warning"' in tmpl, (
        "dashboard.html must render #gapless-cast-warning beside the Gapless "
        "checkbox"
    )
    warn_at = tmpl.index('id="gapless-cast-warning"')
    gapless_at = tmpl.index('id="gapless-enabled"')
    assert warn_at > gapless_at, (
        "the warning belongs immediately AFTER the Gapless checkbox -- it is "
        "about that decision, and placing it elsewhere orphans it"
    )
    # Starts hidden. display:none rather than [hidden]: sibling rows toggle
    # style.display, and an author display rule of equal specificity beats
    # [hidden] (the 2026-08-12 radio-tab fix).
    frag = tmpl[warn_at:warn_at + 260]
    assert "display:none" in frag, (
        "#gapless-cast-warning must start hidden via style display:none, the "
        "idiom the surrounding rows toggle"
    )
    for phrase in ("skip and seek", "Chromecast"):
        assert phrase in tmpl[warn_at:warn_at + 700], (
            f"the warning copy must name {phrase!r} so the admin knows what is "
            f"slow and where"
        )


def test_gapless_cast_warning_is_toggled_on_the_chromecast_backend():
    """Toggled from updateConnectionHint, which already runs on every device and
    connection change and at the end of updateConnectionSelect -- the three
    moments the answer can change. A warning wired to a narrower event would be
    stale exactly when it matters."""
    app_js = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    assert "gapless-cast-warning" in app_js, (
        "admin/app.js must toggle #gapless-cast-warning"
    )
    hint_at = app_js.index("function updateConnectionHint()")
    body = app_js[hint_at:hint_at + 1400]
    assert "gapless-cast-warning" in body, (
        "the toggle must live inside updateConnectionHint -- that is what is "
        "already called on every change that can alter the answer"
    )
    assert "'chromecast'" in body, (
        "the toggle must key on the chromecast backend of the SELECTED "
        "connection"
    )


def test_gapless_cast_warning_does_not_depend_on_the_checkbox():
    """It informs the decision rather than reporting it, so it must show
    whenever Chromecast is selected -- including before the box is ticked. A
    warning that only appears once gapless is already on arrives too late to
    prevent the surprise it describes."""
    app_js = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    hint_at = app_js.index("function updateConnectionHint()")
    body = app_js[hint_at:hint_at + 1400]
    assert "gapless-enabled" not in body, (
        "updateConnectionHint must NOT gate the Cast warning on the Gapless "
        "checkbox state"
    )
# -- The chunked render must not append to the LIVE column every frame --------
# _RENDER_FRAME_BUDGET_MS bounds only the JS spent building cells. It does not
# bound the layout each append provokes, and appending to an attached container
# makes the browser re-lay-out everything already in it -- O(rows so far) per
# frame, O(n^2) overall. Measured on 11,451 rows at phone-class CPU
# (2026-10-11 debug): appending every frame took 80,193 ms with per-frame cost
# growing 45 ms -> 256 ms, while building off-DOM took 8,845 ms with frames flat
# at 18 ms. Cells-per-frame and JS-per-frame were flat in both arms, so 93% of
# the old cost was browser layout rather than cell building.
#
# The invariant is therefore about HOW OFTEN the live column is appended to,
# which is observable without a real browser: under the harness clock below one
# cell is built per slice, so a per-frame append would be one append per cell.

_CHUNK_APPEND_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    # Advancing the clock 100ms per reading (> the 10ms budget) means exactly
    # one cell per slice, so frames == cells and the append count is the only
    # free variable.
    "let clock=0;const rafQ=[];"
    "const mkFrag=()=>({items:[],appendChild(x){this.items.push(x);}});"
    "const ctx={window:{},performance:{now:()=>{clock+=100;return clock;}},"
    "requestAnimationFrame:(cb)=>{rafQ.push(cb);},"
    "document:{createDocumentFragment:mkFrag}};"
    "vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpRenderCellsChunked;"
    "if(typeof f!=='function'){console.error('no __jpRenderCellsChunked hook');process.exit(2);}"
    "const N=JSON.parse(process.argv[1]);"
    # The live column counts how many times it is appended to, and how many
    # cells arrived in total (completeness must survive the batching).
    "const col={appends:0,cells:0,appendChild(fr){this.appends++;this.cells+=fr.items.length;}};"
    "const built=[];let done=0;"
    "f(col,N,(i)=>{built.push(i);return{i};},()=>false,()=>{done++;});"
    "let frames=0;while(rafQ.length){rafQ.shift()();if(++frames>1000000)break;}"
    "console.log(JSON.stringify({appends:col.appends,cells:col.cells,"
    "built:built.length,ordered:built.every((v,k)=>v===k),done:done,frames:frames}));"
    "process.exit(0);"
)


def test_browse_chunked_render_appends_to_live_column_logarithmically():
    """One append per frame is what made big lists quadratic. Batching must keep
    the live-column appends to O(log n) while still delivering every cell, in
    order, exactly once, with onComplete fired once.

    At n=1000 with one cell per slice, a per-frame append is 1000 appends; the
    doubling schedule is ~12. The bound below is deliberately generous about the
    exact schedule and still an order of magnitude under the per-frame count, so
    it fails loudly on a regression without pinning the batch sizes."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; chunk batching covered only structurally")
    n = 1000
    result = subprocess.run(
        [node, "-e", _CHUNK_APPEND_HARNESS, json.dumps(n)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, (
        f"chunk-append harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    data = json.loads(result.stdout)

    # Completeness first: batching must not lose or duplicate a cell, and the
    # rail's per-cell anchors depend on every cell reaching the column before
    # onComplete runs.
    assert data["built"] == n, data
    assert data["ordered"] is True, "cells must be built in index order"
    assert data["cells"] == n, (
        f"only {data['cells']} of {n} cells reached the live column; the tail "
        f"batch must be flushed before onComplete")
    assert data["done"] == 1, data

    # The invariant. 2*log2(1000) + 6 == 26; a per-frame append is 1000.
    # n-1, not n: the first slice runs synchronously rather than in a frame.
    assert data["frames"] >= n - 1, (
        "harness clock should force one cell per slice; frames "
        f"({data['frames']}) < cells-1 ({n - 1}) means the budget assumption broke")
    assert data["appends"] <= 26, (
        f"appended to the live column {data['appends']} times for {n} cells. "
        f"Each append re-lays-out everything already in the column, so a "
        f"per-frame append is O(n^2) overall (2026-10-11 debug: 80,193 ms vs "
        f"8,845 ms on 11,451 rows). Batch the appends.")


# -- applySort normalizes once per item, not once per comparison (2026-10-11) --
# sortKey() walks every compiled pattern rule, and a comparator runs ~n log n
# times, so calling sortKey INSIDE the comparator normalized each name ~2 log n
# times over. On the live deployment (11,451 albums, 16 pattern rules) that was
# 2,957 ms of frozen main thread on phone-class CPU per sort -- long enough that
# a tap on the Sort control could not be serviced until it finished, which is
# how it got reported ("the menu takes forever to appear"). Keying once per item
# measured 203 ms with byte-identical ordering.
#
# Two guards, because either alone would miss the defect:
#   - the orderings, so a faster sort that reorders the library fails;
#   - the number of sortKey CALLS, so a correct-but-quadratic implementation
#     fails too.
#
# The call count is taken by injecting a counter into sortKey in the harness's
# copy of the source, not by instrumenting the shipped file. An earlier version
# of this guard counted property READS off accessor fixtures instead, and a
# mutant that hoisted the read out of the comparator but kept normalizing
# inside it passed -- reads stayed at n while the work stayed at n log n. The
# invariant is about normalization, so count normalization.

_SORT_KEY_NEEDLE = "function sortKey(name) {"

_SORT_NODE_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"let src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    f"const needle={json.dumps(_SORT_KEY_NEEDLE)};"
    "const hits=src.split(needle).length-1;"
    "if(hits!==1){console.error('sortKey signature found '+hits+' times; the "
    "call-count injection below needs updating');process.exit(3);}"
    "src=src.replace(needle,needle+'__skCalls++;');"
    "const ctx={window:{},__skCalls:0};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpApplySort;"
    "if(typeof f!=='function'){console.error('no __jpApplySort hook');process.exit(2);}"
    "const spec=JSON.parse(process.argv[1]);"
    "if(spec.rules){ctx.window.__jpSetPatternRules(spec.rules);}"
    "const out={};"
    "for(const sort of spec.sorts){"
    "  const reads={title:0,artist:0};"
    "  const items=spec.rows.map(function(row){"
    "    const o={};"
    "    Object.defineProperty(o,'title',{enumerable:true,get:function(){reads.title++;return row[0];}});"
    "    Object.defineProperty(o,'artist',{enumerable:true,get:function(){reads.artist++;return row[1];}});"
    "    if(row[2]!==null)o.year=row[2];"
    "    o._t=row[0];"
    "    return o;"
    "  });"
    "  ctx.__skCalls=0;"
    "  const sorted=f(items,sort,'title');"
    # Snapshot the counters BEFORE reporting the order: reading .title to build
    # the order would otherwise inflate the very numbers under test. _t carries
    # the title as a plain property for exactly that reason.
    "  const counted={title:reads.title,artist:reads.artist,sortKey:ctx.__skCalls};"
    "  out[sort]={order:sorted.map(function(o){return o._t;}),"
    "             reads:counted,n:items.length};"
    "}"
    "console.log(JSON.stringify(out));process.exit(0);"
)


def _run_apply_sort(rows, sorts, rules=None):
    """Run the REAL applySort in node. rows are [title, artist, year|None].
    `rules` (optional) installs admin pattern rules via the test hook; the vm
    has no fetch, so without it sortKey runs rule-less."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; applySort covered only structurally")
    spec = json.dumps({"rows": rows, "sorts": sorts, "rules": rules})
    result = subprocess.run(
        [node, "-e", _SORT_NODE_HARNESS, spec],
        capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, (
        f"applySort node harness failed (rc={result.returncode}):\n"
        f"STDOUT:{result.stdout}\nSTDERR:{result.stderr}"
    )
    return json.loads(result.stdout)


# Arrival order matters: items 0 and 5 share the sort key "cure" (a leading
# "The " is stripped), which is what makes the stability assertions below bite.
_SORT_FIXTURE = [
    ["The Cure", "Cure", 1989],
    ["abbey road", "The Beatles", 1969],
    ["Disintegration", "Cure", 1980],
    ["ABBA Gold", "ABBA", None],          # no year at all -> sorts as 0
    ["An Awesome LP", "zz top", 1975],
    ["Cure", "Cure", 1992],
]


def test_apply_sort_orderings_are_unchanged_node_vm():
    """Pins all six orderings of the real applySort, including the two
    properties a decorate-sort-undecorate rewrite is most likely to break:
    equal-key items must keep arrival order in BOTH alpha directions (so
    "descending" has to invert the comparison, never reverse the ascending
    result), and the album-title tiebreak of the artist sorts must stay
    ASCENDING even when the artist key descends. Both are mutation-verified.

    Pattern rules are unloaded in the vm, so sortKey here is "strip a leading
    The/A/An, trim, lowercase" -- deterministic. That is sufficient for this
    guard: sortKey is pure, so calling it once per item instead of once per
    comparison cannot change ordering, with or without rules loaded."""
    sorts = ["alpha_asc", "alpha_desc", "year_asc", "year_desc",
             "artist_asc", "artist_desc", "popular"]
    data = _run_apply_sort(_SORT_FIXTURE, sorts)

    assert data["alpha_asc"]["order"] == [
        "ABBA Gold", "abbey road", "An Awesome LP", "The Cure", "Cure",
        "Disintegration"], data["alpha_asc"]["order"]
    # "The Cure" still precedes "Cure" -- reversing the ascending array would
    # swap them, since they share a key.
    assert data["alpha_desc"]["order"] == [
        "Disintegration", "The Cure", "Cure", "An Awesome LP", "abbey road",
        "ABBA Gold"], data["alpha_desc"]["order"]
    assert data["year_asc"]["order"] == [
        "ABBA Gold", "abbey road", "An Awesome LP", "Disintegration",
        "The Cure", "Cure"], data["year_asc"]["order"]
    assert data["year_desc"]["order"] == [
        "Cure", "The Cure", "Disintegration", "An Awesome LP", "abbey road",
        "ABBA Gold"], data["year_desc"]["order"]
    # Artist asc: ABBA, Beatles, then the three Cure releases by title A->Z.
    assert data["artist_asc"]["order"] == [
        "ABBA Gold", "abbey road", "The Cure", "Cure", "Disintegration",
        "An Awesome LP"], data["artist_asc"]["order"]
    # Artist desc: artist Z->A, but the within-artist titles still read A->Z.
    assert data["artist_desc"]["order"] == [
        "An Awesome LP", "The Cure", "Cure", "Disintegration", "abbey road",
        "ABBA Gold"], data["artist_desc"]["order"]
    # An unrecognised sort (e.g. "popular", which callers resolve themselves)
    # returns a copy in arrival order rather than throwing or reordering.
    assert data["popular"]["order"] == [r[0] for r in _SORT_FIXTURE]


@pytest.mark.parametrize("n", [120, 480])
def test_apply_sort_calls_sortkey_once_per_item_not_once_per_comparison(n):
    """The performance invariant, stated as a count rather than a timing.

    A comparator-side sortKey normalizes each name on every comparison it
    takes part in: ~2*n*log2(n) calls (~1,400 at n=120, ~6,000 at n=480
    measured). Keying once per item is exactly one call per key. Asserting
    equality -- not a loose bound -- is what makes this reject the defect
    rather than merely notice it, and the two sizes show the count does not
    track n log n."""
    rows = [["Album %04d" % (i * 7919 % n), "Artist %04d" % (i * 104729 % n),
             1970 + i % 40] for i in range(n)]
    data = _run_apply_sort(rows, ["alpha_asc", "alpha_desc", "artist_asc",
                                  "artist_desc", "year_asc"])

    # One key per item for the name sorts...
    for sort in ("alpha_asc", "alpha_desc"):
        assert data[sort]["reads"]["sortKey"] == n, (
            f"{sort} called sortKey {data[sort]['reads']['sortKey']} times for "
            f"{n} items; applySort must normalize each name once per ITEM, not "
            f"once per comparison (2026-10-11 debug: 2,957 ms of frozen main "
            f"thread on the live library)")
        # The alpha sorts key on nameField only -- touching .artist would be
        # work that cannot affect the result.
        assert data[sort]["reads"]["artist"] == 0, sort

    # ...and two per item for the artist sorts (artist key + title tiebreak).
    for sort in ("artist_asc", "artist_desc"):
        assert data[sort]["reads"]["sortKey"] == 2 * n, (
            f"{sort} called sortKey {data[sort]['reads']['sortKey']} times for "
            f"{n} items; expected one artist key and one title key per item")

    # Year sorts compare a plain number and must not normalize names at all.
    assert data["year_asc"]["reads"]["sortKey"] == 0
    assert data["year_asc"]["reads"]["title"] == 0
    assert data["year_asc"]["reads"]["artist"] == 0


def test_apply_sort_test_hook_is_exposed():
    """Structural pin: the node guards above are only possible while the hook
    exists, and a silently-removed hook would skip them, not fail them."""
    browse = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "window.__jpApplySort" in browse, (
        "static/browse/index.js must expose the window.__jpApplySort test hook "
        "so applySort's orderings and its per-item key count stay verifiable "
        "in a real JS engine."
    )
    assert _SORT_KEY_NEEDLE in browse, (
        "the harness injects its sortKey call counter at "
        f"{_SORT_KEY_NEEDLE!r}; that signature changed, so the call-count "
        "guard would no longer be measuring anything."
    )


# -- sortKey skips leading punctuation (2026-10-28 plan 001) ------------------
# "…And You Will Know Us by the Trail of Dead" and '"Weird Al" Yankovic' keyed
# on their ellipsis / quote, which collate before "a": both sorted ahead of
# every letter and sat in the '#' rail bucket. The key now skips a leading run
# of non-letter, non-digit characters when a letter or digit follows (then the
# article strip, then normalization), so they land under A and W. All-symbol
# names ("!!!", "†††") have nothing to key on and stay in '#'. This matches
# Plex's generated titleSort for the ellipsis / article / all-symbol cases and
# deliberately diverges for symbol-prefixed names ("*shels" -> S, "$uicideboy$"
# -> U), which Plex leaves at the head of the list.

_PUNCT_TITLES = [
    "…And You Will Know Us by the Trail of Dead", "And So I Watch You From Afar",
    "Andain", "Aaa", "Âge|Total.",
    "\"Weird Al\" Yankovic", "Weezer", "Wilco",
    "!!!", "†††", "...", "10,000 Maniacs",
    "(What's the Story) Morning Glory?", "Wha", "Who",
    "Soft Cell", "…The Something", "Sonic Youth",
    "*shels", "Shellac", "Sigur Rós",
    "$uicideboy$", "U2",
]


def _before(order, *names):
    idx = [order.index(n) for n in names]
    assert idx == sorted(idx), (names, idx, order)


def test_sort_key_skips_leading_punctuation_node_vm():
    """Covers AE1-AE6, AE8, AE9: punctuation-led names sort under their first
    letter; all-symbol and digit-led names keep their place ahead of A; display
    strings are untouched; descending is the exact reverse (no equal keys)."""
    rows = [[t, "", None] for t in _PUNCT_TITLES]
    data = _run_apply_sort(rows, ["alpha_asc", "alpha_desc"])
    asc = data["alpha_asc"]["order"]

    # AE1 / AE2: the two reported artists land in the A and W runs.
    _before(asc, "And So I Watch You From Afar",
            "…And You Will Know Us by the Trail of Dead", "Andain")
    _before(asc, "Weezer", "\"Weird Al\" Yankovic", "Wilco")
    # AE3 / AE6: nothing to key on (or a digit) -> still ahead of every letter.
    for t in ("!!!", "†††", "...", "10,000 Maniacs"):
        _before(asc, t, "Aaa")
    # AE4: albums use the same key.
    _before(asc, "Wha", "(What's the Story) Morning Glory?", "Who")
    # AE5: punctuation skip happens BEFORE the article strip ("something").
    _before(asc, "Soft Cell", "…The Something", "Sonic Youth")
    # AE9: symbol-prefixed names with letters inside file under their letter.
    _before(asc, "Shellac", "*shels", "Sigur Rós")
    _before(asc, "U2", "$uicideboy$")
    # A diacritic first letter is a letter: not skipped, sorts among the A's.
    _before(asc, "Aaa", "Âge|Total.", "Andain")
    # AE8: the items come back with their original titles, punctuation intact.
    assert sorted(asc) == sorted(_PUNCT_TITLES)
    # No two fixture names share a key, so desc is the exact reverse.
    assert data["alpha_desc"]["order"] == list(reversed(asc))


def test_sort_key_rules_see_raw_name_before_punctuation_skip_node_vm():
    """Pattern rules normalize the RAW name first, then the punctuation skip
    runs. A rule whose member is punctuation-led (the workaround an admin would
    have written for this very bug) therefore still matches, exactly as the
    server's normalize() does on raw titles, and a rule whose CANONICAL is
    symbol-led still merges both spellings under one letter. Review finding
    (2026-10-28): with the skip first, both rules silently stopped matching on
    the client while the server kept merging."""
    rows = [[t, "", None] for t in [
        "…And You Will Know Us by the Trail of Dead", "Tool", "Tribe Called Quest",
        "$uicideboy$", "Suicideboys", "U2", "Underworld", "Aaa"]]
    rules = [["Trail of Dead", "…And You Will Know Us by the Trail of Dead"],
             ["$uicideboy$", "Suicideboys"]]
    asc = _run_apply_sort(rows, ["alpha_asc"], rules)["alpha_asc"]["order"]
    # Member punctuation-led: the ellipsis title keys "trail of dead" -> T run.
    _before(asc, "Tool", "…And You Will Know Us by the Trail of Dead", "Tribe Called Quest")
    # Canonical symbol-led: both spellings key "uicideboy$" -> adjacent, after U2.
    _before(asc, "U2", "$uicideboy$", "Suicideboys", "Underworld")
    assert abs(asc.index("$uicideboy$") - asc.index("Suicideboys")) == 1
    # Rule-less control: without the rules, the ellipsis title is in the A run.
    plain = _run_apply_sort(rows, ["alpha_asc"])["alpha_asc"]["order"]
    _before(plain, "Aaa", "…And You Will Know Us by the Trail of Dead", "Tool")


def test_rail_buckets_punctuation_led_names_node_vm():
    """Covers AE1, AE2, AE3, AE7, AE9 on the rail: the bucket follows the sort
    key, so the moved names sit in A / W / S / U while all-symbol names keep
    '#', in both directions and monotonic with the list."""
    titles = ["…And You Will Know Us by the Trail of Dead",
              "And So I Watch You From Afar", "Andain", "Beck", "Bjork",
              "\"Weird Al\" Yankovic", "Weezer", "Wilco", "!!!", "†††",
              "*shels", "Shellac", "Sigur Rós", "$uicideboy$", "U2", "Underworld"]
    data = _run_rail_buckets(titles, ["ABBA", "Beck", "Zappa"])
    kbt = data["keyByTitle"]
    assert kbt["…And You Will Know Us by the Trail of Dead"] == "A"
    assert kbt["\"Weird Al\" Yankovic"] == "W"
    assert kbt["*shels"] == "S" and kbt["$uicideboy$"] == "U"
    assert kbt["!!!"] == "#" and kbt["†††"] == "#"
    assert data["ascKeys"][0] == "#"
    assert data["descKeyByTitle"] == kbt
    # Monotonic in both directions.
    for keys, sorted_titles, by in ((data["ascKeys"], data["ascSorted"], kbt),
                                    (data["descKeys"], data["descSorted"], data["descKeyByTitle"])):
        pos = {k: i for i, k in enumerate(keys)}
        seq = [pos[by[t]] for t in sorted_titles]
        assert seq == sorted(seq), (sorted_titles, seq)
    # With no all-symbol names left, '#' disappears from the rail entirely.
    data2 = _run_rail_buckets([t for t in titles if t not in ("!!!", "†††")],
                              ["ABBA", "Beck", "Zappa"])
    assert "#" not in data2["ascKeys"], data2["ascKeys"]


def test_rail_international_punctuation_led_name_counts_toward_letter_node_vm():
    """International mode: the ellipsis-led name counts toward "a" (three A
    items at threshold 2) and no '#' bucket appears."""
    titles = ["…And You Will Know Us by the Trail of Dead",
              "And So I Watch You From Afar", "Andain", "Beck", "Bjork"]
    data = _run_rail_intl(titles, 2)
    assert data["ascKeys"] == ["a", "b"], data["ascKeys"]
    assert data["keyByTitle"]["…And You Will Know Us by the Trail of Dead"] == "a"
    assert data["countByKey"]["a"] == 3
    _assert_intl_monotonic(data)
# -- No render containment on list rows; no forced geometry in open() ---------
# Measured on a Pixel 10 Pro XL (Chrome 155) against 11,451 albums, 2026-10-12.
#
# `content-visibility: auto` on every row let Chrome DEFER each row's layout.
# Nothing resolved that debt during normal painting -- but the first call that
# demanded exact geometry had to resolve all 11,451 rows in one synchronous
# pass. createSortControl's open() demands geometry twice (scrollIntoView for
# the active option, getBoundingClientRect for the viewport clamp), so the
# first tap on the sort menu after each list render froze the main thread:
#
#   content-visibility      first tap -> menu visible      layout in that frame
#   auto (as shipped)                     52,398 ms                  44,363 ms
#   visible                                  321 ms                       1 ms
#   auto (return arm)                     61,147 ms                  53,186 ms
#
# Script time in those frames was 1-2 ms: none of it was our JavaScript. What
# the containment bought on the initial render, same device, was ~450 ms of
# layout and one 520 ms frame instead of ~100 ms -- total render time unchanged
# at ~3 s. Half a second of draw jank is not worth a 50-second freeze.
#
# Desktop Chrome pays the same forced resolve in 7 ms, which is why this was
# invisible until it was measured on a phone. Nothing in this suite can catch
# it directly: the node harness has no layout engine. These guards therefore
# pin the two shapes that caused it.

def test_browse_rows_do_not_use_render_containment():
    """Row/tile render containment must stay OFF: it defers layout that the
    first geometry read then resolves all at once (44-53 s on a real phone)."""
    css = (ROOT / "static/browse/rail.css").read_text(encoding="utf-8")
    # Strip comments so the explanatory note above the rules can mention the
    # property without tripping this guard.
    bare = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    # Match any rule whose SELECTOR targets a browse row or a tile, not just
    # the two exact selectors the properties happened to sit on in 2026-06-21:
    # a bare `.list-item { content-visibility: auto }`, or a descendant /
    # :is() / media-query variant, is the identical defect. The negative
    # lookahead keeps `.tile` from matching `.tile-grid`.
    row_sel = re.compile(r"\.(?:list-item|tile)(?![\w-])")
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", bare):
        sel, rule = " ".join(m.group(1).split()), m.group(2)
        if not row_sel.search(sel):
            continue
        assert "content-visibility" not in rule, (
            f"{sel} reintroduces content-visibility. On 11,451 rows this defers "
            f"layout that the first geometry read resolves synchronously: "
            f"measured 52,398 ms to open the sort menu versus 321 ms without "
            f"it (Pixel 10 Pro XL, 2026-10-12). It bought ~450 ms on the "
            f"initial render."
        )
        assert "contain-intrinsic-size" not in rule, (
            f"{sel} reintroduces contain-intrinsic-size. Besides the stall, the "
            f"estimate OVER-reported the column by 29%: 998,177 px against a "
            f"true 774,008 px (87.2 vs 67.6 px/row), skewing the scrollbar and "
            f"every offsetTop the rail reads. contain-intrinsic-size sizes the "
            f"CONTENT box, and .list-item adds 23.4 px of padding plus border "
            f"on top of it."
        )


# ── Rail touch-drag gesture ownership ──────────────────────────────────────
#
# Drag-to-scrub is R5/R6 of the 2026-06-06 rail plan and it never worked on a
# phone, because the rail did not claim the gesture. `touch-action` had never
# appeared anywhere in static/ in the repo's whole history. Measured on the
# device with real touch events (Pixel, Chrome 155, 11,451 albums):
#
#   as-deployed                 1 of 14 moves delivered, pointercancel @ 40 ms
#   touch-action: none          14 of 14 delivered, no cancel, letter G -> W
#   as-deployed (return arm)    1 of 14, identical 262,025 px landing
#
# This suite cannot observe it: the node harness has no browser input pipeline,
# so gesture arbitration does not exist there and a drag test would pass either
# way. The guard therefore pins the declaration itself.

def test_rail_owns_vertical_touch_gestures():
    """The rail must claim vertical touch gestures, or Chrome takes them and
    drag-scrubbing silently dies on every phone."""
    css = (ROOT / "static/browse/rail.css").read_text(encoding="utf-8")
    bare = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    start = bare.index(".alpha-rail {")
    base = bare[start:bare.index("}", start)]
    assert re.search(r"touch-action\s*:\s*none", base), (
        "the base .alpha-rail rule must set touch-action: none. Without it "
        "Android Chrome arbitrates a drag starting on the rail as a page "
        "scroll and fires pointercancel 40 ms in: measured 1 of 14 finger "
        "movements delivered and the rail's letter frozen at the press point, "
        "versus 14 of 14 and G -> W with it (2026-10-12). Nothing else in "
        "this suite can catch the regression — node has no input pipeline."
    )
    # It belongs on the base rule, not a per-look override: all five rail looks
    # share one drag handler and must all scrub.
    for mode in ("mode-vanilla", "mode-magnetic", "mode-waveform",
                 "mode-loupe", "mode-vu"):
        sel = ".alpha-rail.%s {" % mode
        if sel not in bare:
            continue
        blk = bare[bare.index(sel):]
        blk = blk[:blk.index("}")]
        assert not re.search(r"touch-action\s*:\s*(auto|pan-y)", blk), (
            "%s re-enables browser scrolling on the rail, which breaks "
            "drag-scrubbing for that look only." % mode
        )


# ── Magnetic flare must be reachable on a touchscreen (2026-10-12) ─────────
#
# Magnetic is specified as "Mac-Dock-style scale-on-proximity HOVER" (plan
# 003 line 14), and plan 003 line 209 had the touch path early-return while
# _railDragging is true. But touch pointermove is only ever delivered with a
# finger down, and _railDragging is true for exactly that window (set at
# pointerdown, cleared at release) — so the branch was unreachable on every
# browser with pointer capture, and magnetic rendered identically to vanilla
# on a phone for four months.
#
# Plan 003's own acceptance check (AE-NEW-6, "cascade pauses during drag;
# resumes on release") passed VACUOUSLY: it did pause, and nothing ever
# resumed on touch because there was nothing to resume to. A manual smoke test
# cannot distinguish "correctly suppressed" from "permanently dead".
#
# The desktop mouse path keeps its own _railDragging guard, so plan 003's
# "drag takes priority" behaviour is unchanged there.


def _rail_pointermove_touch_handler():
    """The magnetic touch pointermove handler's source, brace-matched. There
    are two pointermove listeners on the rail; this is the one that filters to
    touch and drives the flare, not the drag-scrub one."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    needle = "rail.addEventListener('pointermove'"
    for start in [m.start() for m in re.finditer(re.escape(needle), js)]:
        i = js.index("{", start)
        depth = 0
        for j in range(i, len(js)):
            if js[j] == "{":
                depth += 1
            elif js[j] == "}":
                depth -= 1
                if depth == 0:
                    body = js[start:j + 1]
                    break
        if "_magneticUpdate" in body and "pointerType" in body:
            return body
    raise AssertionError("could not find the magnetic touch pointermove handler")


def _magnetic_update_body():
    """_magneticUpdate's source, brace-matched."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    start = js.index("  function _magneticUpdate(")
    i = js.index("{", start)
    depth = 0
    for j in range(i, len(js)):
        if js[j] == "{":
            depth += 1
        elif js[j] == "}":
            depth -= 1
            if depth == 0:
                return js[start:j + 1]
    raise AssertionError("could not brace-match _magneticUpdate")


def test_magnetic_flare_is_reachable_during_a_touch_drag():
    """The touch path must not bail on _railDragging — that flag is true for
    the entire window in which touch pointermove is delivered."""
    body = _rail_pointermove_touch_handler()
    # Both the bare and the braced form -- `if (_railDragging) { return; }`
    # evaded the original pattern and reintroduces the defect verbatim.
    assert not re.search(r"if\s*\(\s*_railDragging\s*\)\s*\{?\s*return", body), (
        "the magnetic touch handler bails while _railDragging is true. That "
        "flag is set at pointerdown and cleared at release, and touch "
        "pointermove only arrives between those two, so this guard makes the "
        "flare unreachable on any touchscreen — magnetic renders identically "
        "to vanilla. Plan 003's AE-NEW-6 passes vacuously against it."
    )
    assert "_magneticUpdate" in body, "the touch handler must drive the flare"


def test_magnetic_mouse_path_still_defers_to_a_drag():
    """Plan 003's desktop behaviour is deliberately preserved: with a mouse,
    hover and drag are distinct gestures, so the drag keeps priority."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    start = js.index("rail.addEventListener('mousemove'")
    body = js[start:js.index("});", start)]
    assert re.search(r"if\s*\(\s*_railDragging\s*\)\s*return", body), (
        "the mousemove path should still defer to an in-flight drag; only the "
        "touch path is exempted, because touch has no hover."
    )


def test_magnetic_update_reads_no_geometry_per_pointer_move():
    """_magneticUpdate runs on every pointer movement. A geometry read there
    is a forced synchronous layout per frame, and with render containment
    removed each one walks all 11,451 rows rather than the visible handful."""
    body = _magnetic_update_body()
    assert "getBoundingClientRect" not in body, (
        "_magneticUpdate reads geometry on every pointer movement. It is "
        "called once per finger movement during a drag, so ~30 rect reads per "
        "frame force a full layout of an 11,451-row column each time — the "
        "same defect shape as the sort-menu stall (47,639 ms). Measure the "
        "button centres once per gesture and cache them."
    )
    assert "_magneticCentersFor" in body, (
        "_magneticUpdate must source its centres from the cache"
    )


_MAGNETIC_NODE_HARNESS = (
    "const fs=require('fs'),vm=require('vm');"
    f"const src=fs.readFileSync({json.dumps(str(ROOT / 'static/browse/index.js'))},'utf8');"
    "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
    "const f=ctx.window.__jpMagneticFalloffs;"
    "if(typeof f!=='function'){console.error('no __jpMagneticFalloffs hook');process.exit(2);}"
    "const spec=JSON.parse(process.argv[1]);"
    "console.log(JSON.stringify(f(spec.centers, spec.y)));process.exit(0);"
)


def _run_magnetic_falloffs(centers, y):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; magnetic falloff curve covered only structurally")
    payload = json.dumps({"centers": centers, "y": y})
    proc = subprocess.run(
        [node, "-e", _MAGNETIC_NODE_HARNESS, payload],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"node harness failed: {proc.stderr[:800]}"
    return json.loads(proc.stdout)


def test_magnetic_falloff_curve_node_vm():
    """Pins the Gaussian curve and the sigma it is computed against. The curve
    is split into a pure function precisely so it is testable here — the node
    harness has no layout engine, so anything reading geometry cannot be."""
    # 50px apart, which is exactly one sigma.
    centers = [100.0, 150.0, 200.0, 250.0, 300.0]
    out = _run_magnetic_falloffs(centers, 200.0)

    assert len(out) == len(centers)
    # Peak sits on the button under the pointer.
    assert out[2] == pytest.approx(1.0), out
    # Symmetric about the pointer.
    assert out[1] == pytest.approx(out[3]), out
    assert out[0] == pytest.approx(out[4]), out
    # Monotonic away from the peak — a sign error or a squared-distance slip
    # would break this while leaving the peak intact.
    assert out[2] > out[1] > out[0], out
    assert out[2] > out[3] > out[4], out
    # Absolute values pin sigma at 50: exp(-0.5) at 1 sigma, exp(-2) at 2.
    assert out[1] == pytest.approx(0.60653, abs=1e-4), out
    assert out[0] == pytest.approx(0.13534, abs=1e-4), out
    # Far away the flare is effectively off, so distant letters sit at base
    # scale rather than being faintly nudged.
    far = _run_magnetic_falloffs([0.0], 400.0)
    assert far[0] < 1e-6, far


def _sort_control_open_body():
    """The source of createSortControl's open(), brace-matched."""
    js = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    start = js.index("  function open() {")
    i = js.index("{", start)
    depth = 0
    for j in range(i, len(js)):
        if js[j] == "{":
            depth += 1
        elif js[j] == "}":
            depth -= 1
            if depth == 0:
                return js[start:j + 1]
    raise AssertionError("could not brace-match createSortControl open()")


def _raf_callback_body(src):
    """The body of the requestAnimationFrame callback inside `src`,
    brace-matched. A string-index comparison is not enough: a NON-deferred
    read placed after the rAF call still compares as "later" and passes."""
    start = src.index("requestAnimationFrame")
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[i:j + 1]
    raise AssertionError("could not brace-match the requestAnimationFrame callback")


def test_sort_menu_open_forces_no_synchronous_geometry():
    """open() must not read geometry synchronously. A forced layout inside the
    tap handler is what turned a deferred-layout debt into a visible freeze,
    and it blocks the menu from painting at all until it completes.

    scrollIntoView must not appear: the panel opens scrolled to the top, so the
    active option is already visible. getBoundingClientRect may only appear
    after a requestAnimationFrame, so the menu paints first."""
    body = _sort_control_open_body()
    js = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    # open() calls setActive(), and the scrollIntoView lives THERE -- so pin
    # that open() passes the non-scrolling form and that setActive accepts it.
    # Checking only open()'s own body would miss the call it delegates to.
    # Match the call's own line: the argument list contains nested parentheses
    # (setActive(Math.max(...), false)), so a [^)]* pattern stops at the first
    # inner ")" and never reaches the flag.
    call_lines = [ln for ln in body.splitlines() if "setActive(" in ln]
    assert call_lines, "open() must set the active option"
    assert any(re.search(r",\s*false\s*\)\s*;?\s*$", ln) for ln in call_lines), (
        "createSortControl.open() must call setActive(..., false): the default "
        "path scrolls the active option into view, which forces a synchronous "
        f"document layout before the menu can paint. Found: {call_lines!r}"
    )
    assert re.search(r"function setActive\(\s*i\s*,\s*scroll", js), (
        "setActive must take a `scroll` flag so open() can skip the "
        "scrollIntoView; without the parameter the call above is a no-op."
    )
    assert re.search(r"function setActive\(\s*i\s*,\s*scroll\s*=\s*true\s*\)", js), (
        "setActive's `scroll` parameter must DEFAULT to true. open() is the "
        "one caller that opts out (explicitly, with false); every keyboard "
        "caller -- ArrowDown/ArrowUp/Home/End -- relies on the default to "
        "scroll the active option into view. Flipping the default would "
        "silently kill keyboard scroll-into-view while leaving open()'s "
        "explicit `false` looking perfectly correct."
    )
    assert "scrollIntoView" not in body, (
        "createSortControl.open() calls scrollIntoView, which forces a "
        "synchronous document layout before the menu can paint. The panel is "
        "freshly opened at the top, so the active option needs no scrolling; "
        "keyboard navigation can still scroll, where the layout is already warm."
    )
    if "getBoundingClientRect" in body:
        assert "requestAnimationFrame" in body, (
            "createSortControl.open() reads getBoundingClientRect "
            "synchronously. Defer the viewport clamp to a requestAnimationFrame "
            "so showing the menu never waits on a forced layout (2026-10-12: a "
            "forced layout with 11,451 rows mounted took 44-53 s)."
        )
        # Brace-match the callback and require EVERY read to sit inside it.
        # Comparing string indices only proved one read came after the rAF
        # call, which a second synchronous read lower in open() satisfies.
        deferred = _raf_callback_body(body)
        assert body.count("getBoundingClientRect") == deferred.count("getBoundingClientRect"), (
            "createSortControl.open() reads getBoundingClientRect outside its "
            "requestAnimationFrame callback. Every geometry read must sit "
            "inside it so showing the menu never waits on a forced layout "
            "(2026-10-12: a forced layout with 11,451 rows mounted took "
            f"44-53 s). Reads in open(): {body.count('getBoundingClientRect')}, "
            f"of which deferred: {deferred.count('getBoundingClientRect')}."
        )

# ── Report #3: rail ownership belongs to the visible column ──────────────────
# Behavioural coverage lives in tests/test_clientrig_browse_guards.py, which
# needs a real engine: Node has no layout engine, so offsetParent, visibility
# and rail presence are unanswerable here. These are the source-shape pins that
# run on every pass, in the spirit of "know what CI cannot see, and pin the code
# shapes instead".


def _activate_rail_body():
    """The source of _activateRail, brace-matched."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    start = js.index("  function _activateRail(column, buckets) {")
    i = js.index("{", start)
    depth = 0
    for j in range(i, len(js)):
        if js[j] == "{":
            depth += 1
        elif js[j] == "}":
            depth -= 1
            if depth == 0:
                return js[start:j + 1]
    raise AssertionError("could not brace-match _activateRail")


def test_activate_rail_refuses_a_column_that_is_not_rendered():
    """Rail activation must bail on a hidden column BEFORE claiming ownership.

    Every appearance setter ends by re-rendering both cached lists without
    awaiting either. Each render drives its own rAF-paced chunked builder, so
    they race, and Albums -- far longer than Artists -- reliably finishes last.
    Whoever finished last used to claim the rail, which parked it in the Albums
    pane; with Artists on screen the user then had NO rail until a tab switch
    re-rendered the visible list.

    Measured on the unfixed build (300 artists / 1500 albums): rail hosted in
    `albums-view` in both arms, visible only when Albums was the visible pane.
    """
    body = _activate_rail_body()
    claim = body.index("_activeColumn = column")
    guard = body[:claim]
    assert "return" in guard, (
        "_activateRail claims _activeColumn with no preceding early return: a "
        "render completing against a hidden column will take ownership of the "
        "rail and strand it in a pane the user cannot see (report #3)"
    )
    assert "offsetParent" in guard or "getClientRects" in guard, (
        "_activateRail must test whether the column is actually RENDERED before "
        "taking ownership. `isConnected` alone is not enough -- a column inside "
        "an inactive tab is still connected, which is exactly the case that "
        "produced report #3. Both templates hide inactive views with "
        "`display: none`, so offsetParent === null is the exact test."
    )


def test_the_appearance_setters_share_one_ownership_seam():
    """The double-render shape appears at several call sites, and the fix must
    live at the seam they share rather than in any one of them.

    A caller-local patch would leave the identical defect reachable from the
    other controls -- the view toggle and the international-rail toggle both
    reproduced it before the fix.
    """
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    sites = js.count("if (artistsData) renderArtistsList();")
    assert sites >= 3, (
        f"expected several appearance setters to re-render both cached lists; "
        f"found {sites}. If this dropped, confirm the ownership guard in "
        f"_activateRail still covers every caller."
    )
    body = _activate_rail_body()
    assert "offsetParent" in body, (
        "the ownership guard has left _activateRail -- if it moved into an "
        "individual setter, the other setters reintroduce report #3"
    )

# ── Report #2: restore the album the user opened, not a pixel offset ────────
# Behavioural coverage is in tests/test_clientrig_browse_guards.py (it needs a
# real engine for geometry). These pins are the half that runs everywhere.
#
# Report #2 does not reproduce on a desktop engine: measured 2026-10-19 across
# list mode, tile mode, a narrow viewport and late-arriving art, with the
# browser's scroll-anchoring correction on and off, every arm restored the exact
# row at the exact sub-row offset and scrollHeight was identical before and
# after. The remaining candidates are iOS-only -- Safari's own history
# restoration, the URL bar collapsing and changing the visible height, and
# momentum scrolling still gliding when the tap lands so the recorded offset is
# one the list was merely passing through.
#
# The fix is justified without a reproduction because it is correct on its own
# terms: you opened an album, you should come back to it.


def _fn_body(path, signature):
    """A brace-matched function body from a static JS file."""
    js = (ROOT / path).read_text(encoding="utf-8")
    start = js.index(signature)
    i = js.index("{", start)
    depth = 0
    for j in range(i, len(js)):
        if js[j] == "{":
            depth += 1
        elif js[j] == "}":
            depth -= 1
            if depth == 0:
                return js[start:j + 1]
    raise AssertionError(f"could not brace-match {signature!r}")


def _capture_scroll_body():
    return _fn_body("static/browse/index.js",
                    "  function _captureScroll(elId, key, anchorId) {")


def _restore_scroll_body():
    return _fn_body("static/browse/index.js",
                    "  function _restoreScroll(elId, key) {")


def test_capture_scroll_records_the_item_not_only_the_offset():
    """The capture must remember WHICH row, not just where it sat.

    An offset alone is only meaningful while the content above it keeps exactly
    the height it had. That holds for a deterministic rebuild and stops holding
    the moment the list reorders, shrinks, relayouts, or the capture happens
    mid-fling on a platform with momentum scrolling.
    """
    body = _capture_scroll_body()
    assert "anchorId" in body, (
        "_captureScroll no longer records an anchor id -- the restore is back "
        "to remembering a pixel offset, which is report #2's shape"
    )
    assert "anchorOffset" in body, (
        "_captureScroll records the anchor but not its offset within the "
        "scroller, so the restore can only be approximate"
    )
    assert "scroll:" in body, (
        "the pixel offset must still be captured as the fallback for panes that "
        "pass no anchor (search, genres, years)"
    )


def test_restore_scroll_prefers_the_anchor_and_reads_back():
    """The restore must try the item first, and verify rather than assume.

    A write that got clamped because the list had not finished growing must be
    retried, not accepted -- "browsers clamp scrollTop" was the old comment, and
    a clamp is exactly when the user loses their place.
    """
    body = _restore_scroll_body()
    assert "anchorId" in body, (
        "_restoreScroll ignores the captured anchor and uses the offset only"
    )
    # Compare the ANCHOR ATTEMPT against the PIXEL FALLBACK specifically. An
    # earlier version of this pin compared the first occurrence of
    # "snap.scroll", which is the separate window-scrolling branch for panes
    # with no scroll owner -- so it failed against a correct implementation.
    # A guard that can reject a correct result is one of the five failure
    # shapes this rig exists to catch, and it should not live in the rig's own
    # tests.
    attempt_at = body.index("if (place())")
    fallback_at = body.index("owner.scrollTop = snap.scroll")
    assert attempt_at < fallback_at, (
        "the pixel fallback is written before the anchor is attempted; the "
        "anchor must be preferred or the fix does nothing in the cases it "
        "exists for"
    )
    assert "requestAnimationFrame" in body, (
        "no retry after layout settles -- a restore clamped against a list that "
        "was still growing is silently accepted"
    )


def test_the_album_and_artist_drills_pass_an_identity_to_the_capture():
    """A capture with no anchor falls back to the old behaviour, so the drill
    sites have to supply one or the fix is inert where it matters."""
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    assert "_captureScroll('albums-list', 'albums', albumId)" in js, (
        "the album drill captures no identity, so backing out of an album "
        "falls back to the pixel offset"
    )
    assert "_captureScroll('artists-list', 'artists', artistId)" in js, (
        "the artist drill captures no identity"
    )


def test_row_identity_uses_the_existing_item_reference():
    """Finding the row again must not require new markup.

    Rows already carry their data object on `_jpItem` for the delegated click
    handler, so identity is available without touching the row template -- which
    matters because the template is built by a single innerHTML parse for
    thousands of rows.
    """
    js = (ROOT / "static/browse/index.js").read_text(encoding="utf-8")
    body = _fn_body("static/browse/index.js",
                    "  function _rowForItemId(container, id) {")
    assert "_jpItem" in body, (
        "_rowForItemId does not use the existing _jpItem reference -- if it "
        "needs a new data attribute, the row template changed"
    )
    assert js.count("cell._jpItem = album") >= 1
    assert js.count("cell._jpItem = artist") >= 1


# ── Playlist browse tab (2026-12-23) ──────────────────────────────────────────
# A guest's exported Spotify playlist shown in order with exact / probable /
# unavailable rows, loaded from a file, stored on the device, matched when the
# view first renders and whenever a playlist is loaded or picked, with an
# admin-gated "Add N/M tracks" button. It is a top-level browse view with its own
# container. The whole view lives in the shared browse module; the repo has no
# JS runner, so these pins hold the structural decisions the plans settled.

def _playlist_section(browse: str) -> str:
    start = browse.index("// ── Playlist tab (browse view)")
    end = browse.index("function _wireSearch()")
    return browse[start:end]


def _spotify_item_pattern(sec: str):
    """The Spotify album-and-track pattern, run in Python (no lookbehind)."""
    m = re.search(r"const _PL_SPOTIFY_ITEM_IN_TEXT = /(.*)/i;", sec)
    assert m, "Spotify album and track links need a single regex literal of their own"
    return re.compile(m.group(1), re.I)


def test_playlist_tab_is_a_browse_tab_between_highest_rated_and_radio():
    """The Playlist tab is a top-level browse view, not a Search filter: it sits
    between Highest Rated and Radio on both pages with its own mount point, and
    the Search filter strip no longer offers it."""
    for name, path in (("guest", GUEST_TEMPLATE), ("admin", ADMIN_TEMPLATE)):
        src = path.read_text(encoding="utf-8")
        views = re.findall(r'data-view="([a-z]+-view)"', src)
        assert views[-3:] == ["highestrated-view", "playlist-view", "radio-view"], (
            f"{name}: the Playlist tab must sit after Highest Rated and before Radio; got {views}")
        assert 'id="playlist-view"' in src and 'id="playlist-list"' in src, (
            f"{name}: the Playlist view needs its own container")
        assert 'data-filter="playlist"' not in src, (
            f"{name}: the Search filter strip must no longer offer Playlist")
        assert re.findall(r'data-filter="([a-z]+)"', src) == [
            "all", "artists", "tracks", "albums", "genres", "tags"], (
            f"{name}: the Search filter strip is back to its pre-playlist order")
    guest = GUEST_TEMPLATE.read_text(encoding="utf-8")
    assert not re.search(r'data-view="playlist-view"[^>]*display:none', guest), (
        "the Playlist tab is default-on: no inline display:none (that is Radio's opt-in shape)")
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(r"\.admin-shell #search-results,[^{]*#playlist-list[^{]*\{[^}]*max-height", admin, re.S), (
        "the admin Playlist container needs the same viewport-relative scroll cap as #search-results")
    assert 'id="facet-playlist"' in admin, "Setup needs the Playlist tab checkbox"
    assert "['facet-playlist', 'facet_playlist', 'Playlist tab']" in ADMIN_APP.read_text(encoding="utf-8"), (
        "the Setup checkbox must write facet_playlist through CHECKBOXES")


def test_playlist_bulk_add_files_receipts_and_marks_rows():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    m = re.search(r"async function _playlistAddAll\([^)]*\)\s*\{(.*?)\n  \}\n", sec, re.S)
    assert m, "the bulk-add handler must exist in the Playlist section"
    body = m.group(1)
    assert "_config.onQueued({ entries })" in body, (
        "the batch path must hand the server's entries to onQueued as one group, "
        "the way an album add does, or the guest cannot remove what it bulk-added")
    assert "_queuedIds.add(" in body and "_redecorateQueued()" in body, (
        "added rows must be marked queued (ember) from the receipts, not left for the next snapshot")
    assert "_config.reserveOwnerToken()" in body and "body.owner_token = token" in body, (
        "the ownership token is reserved and persisted by the page before the request "
        "(the Surprise Me store) so a lost response still leaves the rows removable")
    assert "bulk_add_disabled" in body, "a 403 from the setting must be named to the guest"


def test_playlist_row_controls_stop_propagation():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    for fn in ("_plPickerRow", "_playlistRedecorateBulk"):
        m = re.search(rf"function {fn}\([^)]*\)\s*\{{(.*?)\n  \}}\n", sec, re.S)
        assert m and "e.stopPropagation()" in m.group(1), (
            f"{fn} adds a control inside a tappable region; its click must stop propagation")


def test_playlist_unavailable_row_searches_the_library_or_stays_inert():
    """A "Not in library" row is a button that searches the library for its
    title and artist (the matcher can miss); a video removed from YouTube has
    nothing to search for and stays inert. Neither carries a track id or goes
    through the shared track row, which wires queueing."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    m = re.search(r"function _playlistUnavailableRow\([^)]*\)\s*\{(.*?)\n  \}\n", sec, re.S)
    assert m, "unavailable rows need their own builder"
    body = m.group(1)
    assert "dataset.trackId" not in body and "data-track-id" not in body, (
        "an unavailable row carries no track id, so the queued-ember and rating decorators skip it")
    assert "makeTrackRow(" not in body, "the unavailable builder must not go through makeTrackRow (it wires queueing)"
    assert "aria-disabled" in body and "pl-na" in body, (
        "a removed video stays inert and says so: aria-disabled plus the label where the kebab sits")
    assert "document.createElement(removed ? 'div' : 'button')" in body, (
        "a Not-in-library row is a real button; a removed video is not")
    assert "Search the library for ${title}" in body and " by ${who}" in body, (
        "the button's accessible name says what a tap does")
    assert "addEventListener('click'" in body and "_plSearchFor(" in body
    search = _pl_fn_body(sec, "function _plSearchFor(")
    assert "_showPane('search-view')" in search and "getElementById('search-input')" in search
    assert "dispatchEvent(new Event('input', { bubbles: true }))" in search, (
        "the search runs through the same input path a typed search uses")
    assert "doSearch(" not in search, "no second search path"
    rail = RAIL_CSS.read_text(encoding="utf-8")
    assert ".list-item.track-row.pl-unavailable:not(.pl-miss) { cursor: default; }" in rail, (
        "only the inert rows drop the shared rows' pointer and hover cue")
    assert re.search(r":where\(button\.pl-miss\)\s*\{[^}]*min-height: 44px", rail), (
        "the search row is at least 40px tall and keeps the page's own row look")


def test_playlist_render_bumps_generation_before_its_await_and_checks_after():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    m = re.search(r"async function renderPlaylistTab\(\)\s*\{(.*?)\n  \}\n", sec, re.S)
    assert m, "renderPlaylistTab must exist"
    body = m.group(1)
    bump = body.index("const gen = ++_plGen;")
    await_pos = body.index("await _api('POST', '/api/playlist/match'")
    check = body.index("if (gen !== _plGen) return;", await_pos)
    # A switch mid-match keeps what landed (same shape as the failed-chunk path).
    assert body.index("if (gen !== _plGen) _plPartial = {", await_pos) < check
    assert bump < await_pos < check, (
        "picker changes and file loads re-render the view: bump the generation before the "
        "first await and bail after it, or a stale match paints over a newer render")
    for teardown in ("_searchRenderGen++", "_searchStyleView.cancel()", "_cancelTagDrill()", "_teardownBroadTier()"):
        assert teardown not in body, (
            f"{teardown} tore down the Search pane the view used to share; in its own "
            "container opening Playlist must leave Search untouched")
    assert "getElementById('playlist-list')" in body, "the view renders into its own container"
    assert "_plRendered = true" in body, "the first render marks the view rendered"


def test_playlist_picker_capped_and_summary_reserves_height():
    rail = RAIL_CSS.read_text(encoding="utf-8")
    pop = re.search(r"\.pl-picker \.jp-sortctl-pop\s*\{([^}]*)\}", rail)
    assert pop and "max-height" in pop.group(1) and "overflow-y: auto" in pop.group(1), (
        "the loaded-playlists popover must cap its height so thirty playlists fit a phone")
    summ = re.search(r"\.pl-summary\s*\{([^}]*)\}", rail)
    assert summ and "min-height" in summ.group(1), (
        "the summary strip arrives after the match call; reserve its height so rows do not reflow")
    assert re.search(r"\.pl-unavailable \.list-title\s*\{[^}]*color", rail), (
        "unavailable rows dim via the shared stylesheet, not a template")


def test_playlist_url_pattern_accepts_playlist_links_only():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    assert "_PL_URL_RE" not in sec, "one live pattern: the anchored copy was dead code once the in-text pattern took over"
    m = re.search(r"const _PL_URL_IN_TEXT = /(.*)/i;", sec)
    assert m, "the search-box URL pattern must be a single regex literal"
    # Translate the JS literal to Python: the body is plain ECMAScript syntax
    # that re also accepts (no lookbehind, no named groups).
    pat = re.compile(m.group(1), re.I)
    accepted = [
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc123",
        "https://open.spotify.com/intl-de/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M",
        "https://spotify.link/AbCdEf123",
        "open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",   # many apps paste it without the scheme
    ]
    # Album and track links are not playlists: the playlist pattern stays
    # playlist-only and a second pattern routes them to the same export guidance.
    item = _spotify_item_pattern(sec)
    album_or_track = [
        "https://open.spotify.com/album/37i9dQZF1DXcBWIGoYBM5M",
        "open.spotify.com/album/37i9dQZF1DXcBWIGoYBM5M",
        "https://open.spotify.com/track/37i9dQZF1DXcBWIGoYBM5M",
        "spotify:track:4aZq9Lm2Np7Rt5Vx8Ky3Wb",
    ]
    ordinary = [
        "https://open.spotify.com/artist/37i9dQZF1DXcBWIGoYBM5M",
        "open.spotify.com/pl",
        "spotify playlist",
    ]
    for s in accepted:
        assert pat.search(s), f"should route to the Playlist tab: {s}"
    for s in album_or_track:
        assert not pat.search(s), f"not a playlist link: {s}"
        assert item.search(s), f"should get the export guidance: {s}"
    for s in ordinary:
        assert not pat.search(s) and not item.search(s), f"should run an ordinary search: {s}"


def test_playlist_link_is_recognised_before_the_search_debounce_and_never_fetched():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    wire = browse[browse.index("function _wireSearch()"):browse.index("async function doSearch(")]
    route = wire.index("_PL_URL_IN_TEXT.test(q)")
    debounce = wire.index("searchTimer = setTimeout(() => doSearch(q), 400)")
    assert route < debounce, "the link check must run before the search debounce is armed"
    sec = _playlist_section(browse)
    assert "spotify.com/" not in sec.replace("open\\.spotify\\.com", ""), (
        "the Playlist section must never build a Spotify URL to fetch; the only mention is the pattern")
    assert "fetch('/api/playlist/import'" in sec and sec.count("fetch(") == 1, (
        "the only fetch the Playlist section makes itself is the local upload")


def test_playlist_store_replaces_same_name_and_caps_at_ten():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    m = re.search(r"save\(name, entries, truncated, youtubeId\)\s*\{(.*?)\n    \},", sec, re.S)
    assert m, "the device store needs a save() that takes name, entries, truncated and a YouTube id"
    body = m.group(1)
    assert "this.keyForSource(youtubeId) || this.keyFor(name)" in body, (
        "a YouTube playlist is keyed by its identifier and an upload by its name, so an "
        "upload and a YouTube playlist with the same title never replace each other")
    assert "keyForSource(youtubeId) { return youtubeId ? 'yt:' + youtubeId : null; }" in sec
    assert ".filter(p => p.key !== key)" in body, (
        "loading a playlist with the same normalised name must replace the earlier copy")
    assert "slice(0, _PL_CAP)" in body and "const _PL_CAP = 10;" in sec, (
        "the store keeps the ten most recent and evicts the oldest")


def test_playlist_view_renders_from_activate_view_not_search():
    """The Playlist view is owned by the tab strip: it renders once on first
    activation, later activations only consume a pending link-guide request,
    and nothing in the Search pane knows the playlist exists any more."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    act = browse[browse.index("function activateView(viewId)"):]
    act = act[:act.index("\n  }\n")]
    assert "viewId === 'playlist-view'" in act, "activateView must have a playlist-view branch"
    branch = act[act.index("viewId === 'playlist-view'"):]
    assert "if (!_plRendered) renderPlaylistTab();" in branch, "render once per page load"
    assert "_plShowGuide" in branch and "_plApplyLinkGuide" in branch, (
        "a link pasted after the first visit must still open the export guidance")
    assert "_plClearLinkGuide(card)" in branch, (
        "the link message is transient: a later visit without a pending paste restores the "
        "normal lead and collapses a card the paste opened (rig UX review 2026-12-23)")
    clear = browse[browse.index("function _plClearLinkGuide(card)"):]
    clear = clear[:clear.index("\n  }\n")]
    restore = browse[browse.index("function _plRestoreLead(card)"):]
    restore = restore[:restore.index("\n  }\n")]
    assert "_plRestoreLead(card)" in clear and "pl-lead-link" in restore and "_PL_LEAD" in restore, (
        "only a paste-marked lead is reset")
    assert "_playlistRedecorateBulk" not in branch, (
        "the bulk count is kept current by the queue / now-playing / visibility pushes")
    for gone in ("searchFilter === 'playlist'", "_plPrevFilter", "_playlistLeaveForSearch",
                 "_plIsShowing", "#search-results .pl-", "nextFilter === 'playlist'"):
        assert gone not in browse, f"{gone} is Search-filter coupling the move removes"
    sec = _playlist_section(browse)
    for fn in ("function _plLoadParsed(p)", "function _plRefreshPicker()"):
        body = sec[sec.index(fn):]
        body = body[:body.index("\n  }\n")]
        assert "_plRendered" in body and "classList.contains('active')" not in body, (
            f"{fn} paints whenever the view has rendered, visible or not, so an upload "
            "finishing off-tab shows on return")
    assert "playlist: 'playlist-view'" in browse[browse.index("const _FACET_VIEW"):browse.index("function _ratingVisibleToViewer")], (
        "the host switch hides the tab through the facet map")


def test_hiding_the_active_tab_moves_the_guest_to_search_and_clears_playlist_state():
    """The host can hide a Browse tab while a guest is on it (the Playlist tab, or
    Radio). The guest must not be left on a pane whose tab is gone: once the tabs
    are hidden, _applyTabVisibility switches to Search through the page's own tab
    button, so the guest page's switchTab runs with no per-page code. When the
    Playlist tab goes, anything waiting to show on it is dropped."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    fn = browse[browse.index("function _applyTabVisibility()"):]
    fn = fn[:fn.index("\n  }\n")]
    assert "tab.classList.contains('active')" in fn, "only an active tab that hides moves the guest"
    assert "_showPane('search-view')" in fn
    assert fn.index("tab.style.display = show ? '' : 'none';") < fn.index("_showPane('search-view')"), (
        "the switch happens after the hide, so the guest lands on a visible tab")
    assert "facet === 'playlist'" in fn and "_plOnTabHidden()" in fn
    hidden = browse[browse.index("function _plOnTabHidden()"):]
    hidden = hidden[:hidden.index("\n  }\n")]
    assert "_plPendingLink = null;" in hidden and "_plShowGuide = false;" in hidden, (
        "a link or guide request from the search box must not surface if the tab comes back")
    assert ".pl-msg" in hidden, "the card's status line is cleared"
    assert "_plClearChooser();" in hidden, "an open multi-playlist chooser closes with the tab"
    refusal = browse[browse.index("function _plHiddenByServer()"):]
    refusal = refusal[:refusal.index("\n  }\n")]
    assert "_config.refreshFacets" in refusal, (
        "a playlist_hidden refusal re-reads the appearance so a page that slept through the "
        "live event still hides the tab; admin passes no callback and nothing happens")


def test_live_facet_event_updates_the_cached_facets_before_reapplying():
    """The guest_facets_changed event must go through the appearance engine, which
    caches browse_facets and hands that cache to setGuestVisibility on every
    appearance repaint. Updating only the browse module would let the host's next
    unrelated appearance save bring a hidden tab back."""
    shared = SHARED_JS.read_text(encoding="utf-8")
    on = shared[shared.index("onFacetsChanged: (facets) => {"):]
    on = on[:on.index("\n    },\n")]
    assert "defaults.browse_facets = facets;" in on
    assert on.index("defaults.browse_facets = facets;") < on.index("_apply();"), (
        "the cache is updated before the re-apply that reads it")
    guest = GUEST_APP.read_text(encoding="utf-8")
    ws = guest[guest.index("function connectWS()"):guest.index("\nconnectWS();\n")]
    assert "msg.type === 'guest_facets_changed'" in ws
    assert "appearanceHandle.onFacetsChanged(msg.browse_facets)" in ws
    mount = guest[guest.index("browseHandle = mountBrowser('#browse-container', {"):
                  guest.index("appearanceHandle = mountAppearance(")]
    assert "refreshFacets:" in mount and "appearanceHandle.onReconnect()" in mount, (
        "the refusal path refetches /api/appearance through the same engine")


def test_playlist_link_paste_jumps_through_the_tab_strip_and_reveals_the_tab():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    route = sec[sec.index("function _playlistRouteLink(input, youtubeLink)"):]
    route = route[:route.index("\n  }\n")]
    assert "_plShowGuide = true;" in route and "_showPane('playlist-view')" in route, (
        "the jump goes through the page's own tab wiring so BROWSE_VIEWS and activateView run")
    assert "_plPendingLink = youtubeLink" in route, (
        "a YouTube link rides to the view as the link itself, not only a flag")
    assert "filter-tab" not in route and "_plApplyLinkGuide" not in route, (
        "the search box lives inside the Search view, so there is no in-place branch")
    wire = browse[browse.index("function _wireSearch()"):browse.index("async function doSearch(")]
    assert "_PL_URL_IN_TEXT.test(q) && _plTabReachable()" in wire, (
        "a link pasted while the host has hidden the tab is plain text for guests")
    pane = browse[browse.index("function _revealTab(btn)"):]
    pane = pane[:pane.index("\n  }\n")]
    assert "scrollIntoView({ inline: 'nearest', block: 'nearest' })" in pane, (
        "a programmatic switch scrolls the strip without yanking the page")
    assert "smooth" not in pane
    assert ".appearance-tab" in pane and "scrollLeft +=" in pane, (
        "on browse tabs the guest strip ends in a sticky docked gear that overlays the right "
        "edge where 'nearest' parks the tab (rig UX review 2026-12-23): nudge past the overlap")


def test_playlist_renderer_names_forbidden_in_per_page_files():
    for path in (GUEST_APP, ADMIN_APP):
        src = path.read_text(encoding="utf-8")
        for name in ("renderPlaylistTab", "_playlistStore", "_playlistUnavailableRow", "_playlistAddAll",
                     "_plLoadLink", "_plPendingLink", "_PL_YT_IN_TEXT"):
            assert name not in src, f"{path.name} must not fork {name}; it lives in static/browse/index.js"


def test_playlist_bulk_add_skips_the_now_playing_track_and_dedupes_ids():
    """The queue snapshot holds UPCOMING items only: the track that is playing has
    already been popped, so it is absent from ``_queuedIds``. On the rig the first
    bulk add re-queued the now-playing track and counted a repeated catalog track
    twice. The bulk filter must union the queue Set with the now-playing id and
    dedupe its input, and both pages must push the now-playing id into the browse
    module (docs/solutions/design-patterns/live-membership-set-row-decoration-and-in-place-confirmation.md)."""
    src = BROWSE_JS.read_text(encoding="utf-8")
    bulk = src[src.index("function _playlistRedecorateBulk"):]
    bulk = bulk[:bulk.index("\n  }\n")]
    assert "[...new Set(" in bulk, "bulk add must count distinct track ids (two playlist rows can resolve to one track)"
    assert re.search(r"!_queuedIds\.has\(id\)\s*&&\s*id !== _nowPlayingId", bulk), (
        "bulk add must skip the now-playing track as well as queued ones; the queue snapshot omits it")
    assert "applyNowPlaying: (trackId) =>" in src, "browse module must expose applyNowPlaying"
    for path in (GUEST_APP, ADMIN_APP):
        page = path.read_text(encoding="utf-8")
        handler = page[page.index("'now_playing_changed'"):][:400]
        assert "browseHandle.applyNowPlaying(msg.track_id)" in handler, (
            f"{path.name} now_playing_changed handler must push the track id into the browse module")


# ── Rig review fixes (2026-12-24): shared row + shared picker ────────────────
# The Playlist tab's queueing, mark, menu and keyboard behaviour is the shared
# track row's, so these pins sit on the shared builders, not the tab.

def test_shared_row_treats_the_playing_track_as_queued_and_is_keyboard_reachable():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "function _isQueuedOrPlaying(" in browse, "one predicate: upcoming in the queue, or playing now"
    ember = browse[browse.index("function _applyQueuedEmber(row)"):]
    ember = ember[:ember.index("\n  }\n")]
    assert "_isQueuedOrPlaying(" in ember, "the mark covers the playing track, not only upcoming rows"
    assert "playing now" in ember and "row-queue" in ember, (
        "the ember's label and the hidden Queue button's label follow the row's state")
    guard = browse[browse.index("async function addTrack("):]
    guard = guard[:guard.index("const body = { track_id: trackId };")]
    assert "_isQueuedOrPlaying(" in guard, "a re-tap on a queued OR playing row is a no-op"
    anp = browse[browse.index("applyNowPlaying: (trackId) =>"):]
    anp = anp[:anp.index("\n      }")]
    assert "_redecorateQueued()" in anp, "the mark moves with the track when the song changes"
    mount = browse[browse.index("function mountBrowser("):browse.index("function mountBrowser(") + 6000]
    assert "/api/now-playing" in mount, "hydrate the now-playing id at mount so a reload mid-song marks the row"
    row = browse[browse.index("function makeTrackRow("):]
    row = row[:row.index("\n  }\n")]
    assert 'class="row-queue' in row and "Queue ${" in row, "a visually hidden Queue button is the keyboard target"
    assert "Options for ${" in row, "the kebab names its track"
    rail = RAIL_CSS.read_text(encoding="utf-8")
    assert ".track-row:focus-within" in rail, "focus ring on the row when its hidden button has focus"
    assert ".row-queue" in rail, "the hidden button is styled (visually hidden) in the shared stylesheet"


def test_shared_picker_supports_a_per_option_action():
    shared = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    ctl = shared[shared.index("function createSortControl("):shared.index("function createGenreBrowser(")]
    assert "jp-sortctl-act" in ctl, "an option's fourth tuple element renders an action button"
    assert "stopPropagation" in ctl, "the action click must not select the option"
    assert "'Delete'" in ctl and "'Backspace'" in ctl, "keyboard users trigger the active option's action"
    styles = shared[shared.index("function _ensureSortControlStyles("):shared.index("function createSortControl(")]
    assert "min-height:44px" in styles.replace(" ", "") , "options are a 44px touch target"
    assert ".jp-sortctl-act" in styles, "the action button has its own hit area and focus ring"
    assert ".jp-sortctl-item.jp-sortctl-wrap-labels" in styles.replace(" ", ""), (
        "wrapLabels puts the class ON the option, so the rule is a compound selector; "
        "a descendant form (`.jp-sortctl-wrap-labels .jp-sortctl-item`) never matched")


def test_setup_names_the_next_load_rule_and_ties_bulk_add_to_the_tab():
    """Hosts watching a guest phone after unchecking a tab saw nothing change,
    and nothing said bulk add is moot while the tab is hidden (rig review
    2026-12-23). The tooltip states the next-load rule; a hint under bulk add
    cross-references the tab; the hint's style ships in the shared stylesheet
    the admin page already loads."""
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert "Guests pick up a change on their next page load." in admin
    hint = admin[admin.index('id="guest-bulk-add"'):admin.index('id="facet-genre"')]
    assert 'class="field-note" id="guest-bulk-add-note"' in hint and "shown to guests" in hint, (
        "the hint uses Setup's existing field-note style, not a playlist-only class")
    assert ".pl-hint" not in RAIL_CSS.read_text(encoding="utf-8"), "the browse stylesheet does not style Setup"
    # While the Playlist tab is hidden the bulk switch is inert; the note says so
    # on load and whenever the tab switch changes.
    admin_js = (ROOT / "static/admin/app.js").read_text(encoding="utf-8")
    assert "const syncBulkNote = (on) =>" in admin_js and "hidden from guests" in admin_js
    assert "id === 'facet-playlist' ? syncBulkNote : null" in admin_js
    assert "fPlaylist.dispatchEvent(new Event('note-sync'))" in admin_js


# ── Rig review fixes (2026-12-24): the Playlist section ──────────────────────

def test_playlist_link_inside_pasted_text_is_recognised_without_lookbehind():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    m = re.search(r"const _PL_URL_IN_TEXT = /(.*)/i;", sec)
    assert m, "a second, unanchored pattern finds a playlist link inside pasted text"
    pat = re.compile(m.group(1), re.I)   # no lookbehind, so Python can run it too
    for text in (
        "Check out this playlist https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M thanks",
        "try https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M.",
        "(https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc)",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        '"https://open.spotify.com/playlist/4aZq9Lm2Np7Rt5Vx8Ky3Wb"',
        "Link:https://open.spotify.com/playlist/4aZq9Lm2Np7Rt5Vx8Ky3Wb",
    ):
        assert pat.search(text), f"should jump: {text}"
    # An album or track link inside pasted text gets the export guidance
    # through its own pattern; plain words still search.
    item = _spotify_item_pattern(sec)
    for text in (
        "listen https://open.spotify.com/album/37i9dQZF1DXcBWIGoYBM5M",
        "https://open.spotify.com/track/37i9dQZF1DXcBWIGoYBM5M now",
        "Song:\u201chttps://open.spotify.com/track/4aZq9Lm2Np7Rt5Vx8Ky3Wb\u201d",
    ):
        assert not pat.search(text), f"not a playlist link: {text}"
        assert item.search(text), f"should get the export guidance: {text}"
    assert not pat.search("spotify playlist") and not item.search("spotify playlist")


def test_playlist_bulk_button_reads_available_over_rows():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    m = re.search(r"function _playlistRedecorateBulk\(\)\s*\{(.*?)\n  \}\n", sec, re.S)
    assert m, "the bulk decorator must exist"
    body = m.group(1)
    assert "`Add ${pending.length.toLocaleString()}/${_plRows.length.toLocaleString()} tracks`" in body, (
        "the button reads 'Add 15/200 tracks': available-to-add over the playlist's row count, "
        "formatted like the summary so 1,000 never sits beside 1000")
    assert body.index("if (_plAddAllBusy) { btn.textContent = 'Adding…'") < body.index("'All queued'"), (
        "a queue push mid-batch must not flash 'All queued' before the add resolves")
    assert "pl-addall jp-pill jp-pill-accent" in body, "the bulk button is the shared pill"
    assert "Add all" not in body, "the old 'Add all N available' wording is gone"
    assert "!_queuedIds.has(id) && id !== _nowPlayingId" in body


def _js_fn_body(src: str, name: str, indent: str = "  ") -> str:
    """The body of a named function, up to its closing brace at `indent`."""
    m = re.search(rf"function {name}\([^)]*\)\s*\{{(.*?)\n{indent}\}}\n", src, re.S)
    assert m, f"{name} must exist"
    return m.group(1)


def test_playlist_add_all_asks_before_a_large_batch_and_never_reaches_most_played():
    """More than 25 tracks asks first, through a second in-app sheet whose only
    item adds the batch. Confirm re-reads the live button and the pending count,
    and re-checks bulk add, the lock and the tab, so a queue push while the sheet
    is open adds the recomputed count. Hiding the tab or turning bulk add off
    closes the sheet."""
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    assert "const _PL_CONFIRM_OVER = 25;" in sec
    bulk = _js_fn_body(sec, "_playlistRedecorateBulk")
    assert "pending.length > _PL_CONFIRM_OVER" in bulk and "_openSheet([{" in bulk, (
        "a batch over the threshold opens the in-app sheet before anything is added")
    assert "tracks to the queue`" in bulk and "action: _plConfirmAddAll" in bulk
    assert "_removeFromMostPlayed" not in bulk
    confirm = _js_fn_body(sec, "_plConfirmAddAll")
    assert "_removeFromMostPlayed" not in confirm and "most-played" not in confirm
    assert "_playlistRedecorateBulk();" in confirm and ".pl-addall" in confirm, (
        "Confirm re-reads the live button after recomputing pending")
    for check in ("_plBulkAllowed()", "_config.isLocked", "_plTabReachable()", "'Already queued'"):
        assert check in confirm, f"Confirm must re-check {check}"
    assert "_playlistAddAll(btn, _plPendingIds, true)" in confirm, (
        "whatever count is left is added without a second prompt")
    browse = BROWSE_JS.read_text(encoding="utf-8")
    hidden = _js_fn_body(browse, "_plOnTabHidden")
    assert "_plCloseConfirm();" in hidden, "hiding the Playlist tab closes the confirm sheet"
    assert re.search(r"if \(!_plBulkAllowed\(\)\) \{ _plCloseConfirm\(\);", bulk), (
        "turning bulk add off closes the confirm sheet")
    close = _js_fn_body(sec, "_plCloseConfirm")
    assert "_overflowTrigger" in close and "pl-addall" in close and "hideOverflowMenu()" in close, (
        "only a sheet the Add button opened is closed")


def test_playlist_add_all_mints_a_token_when_the_page_has_no_reserver():
    """The host's batches carry an owner token too, so the queue can group them.
    The browse module mints it with getRandomValues: plain-http LAN installs have
    no crypto.randomUUID."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    body = _js_fn_body(sec, "_playlistAddAll")
    assert "const token = _config.reserveOwnerToken ? _config.reserveOwnerToken() : _plMintToken();" in body
    mint = _js_fn_body(sec, "_plMintToken")
    assert "crypto.getRandomValues(" in mint
    assert "randomUUID" not in browse


def test_playlist_add_all_toast_says_why_and_offers_an_undo_of_exactly_the_batch():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    body = _js_fn_body(sec, "_playlistAddAll")
    assert "_config.toast(" not in body, "every Add toast goes through _plToast"
    for field, words in (("skipped_full", "the queue is full"), ("skipped_queued", "already queued"),
                         ("skipped_missing", "no longer in the library"),
                         ("tracks_filtered", "unavailable on this output")):
        assert f"data.{field}" in body and words in body, f"the toast names {field}"
    assert "{ undo: () => _plUndoBatch(entries) }" in body, "the Add toast offers Undo for its own entries"
    assert "detail === 'playlist_hidden'" in body and "_plHiddenByServer()" in body
    undo = _js_fn_body(sec, "_plUndoBatch")
    assert "'/api/queue/undo', { entries }" in undo, "Undo redeems the batch's entries, never the token"
    assert "'Already gone'" in undo and "had already left the queue" in undo, (
        "the Undo result is worded from the server's removed count")


def test_playlist_add_all_reads_adding_and_keeps_keyboard_focus():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    body = _js_fn_body(sec, "_playlistAddAll")
    busy, first_await = body.index("_plAddAllBusy = true;"), body.index("await _api('POST', endpoint")
    redraw = body.index("_playlistRedecorateBulk();")
    assert busy < redraw < first_await, "the button reads Adding… while the request runs"
    focus = _js_fn_body(sec, "_plFocusBulk")
    assert "tabIndex = -1" in focus and "_plSummaryEl.focus()" in focus and "btn.focus()" in focus, (
        "focus stays on the button, or moves to the summary line once the button is disabled")
    bulk = _js_fn_body(sec, "_playlistRedecorateBulk")
    assert "_plSummaryEl.contains(document.activeElement)" in bulk and "_plFocusBulk(btn)" in bulk, (
        "a rebuild of the button keeps keyboard focus where it was")


def test_playlist_bulk_slot_says_why_the_count_differs():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    bulk = _js_fn_body(sec, "_playlistRedecorateBulk")
    for words in ("already queued", "repeated in the playlist", "playing now", "unavailable on this output"):
        assert words in bulk, f"the reason line names '{words}'"
    assert "note.className = 'pl-why pl-cut'" in bulk and "slot.appendChild(note)" in bulk, (
        "the reason sits in the bulk slot, beside the button")


def test_queue_remove_renderer_takes_a_group_label_and_the_queue_total():
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    fn = _js_fn_body(pb, "_renderRemovePlan")
    assert "planFn(items, { queueTotal })" in fn
    assert "bar.setAttribute('aria-label', label || 'Remove the whole album')" in fn, (
        "a group names itself; an album group keeps the album wording")
    assert "function applyQueue(queue, history, queueTotal)" in pb
    assert "_renderRemovePlan(queueRoot, items, q.removePlan, queueTotal)" in pb
    guest = GUEST_APP.read_text(encoding="utf-8")
    assert "playbackHandle.applyQueue(queue.queue, queue.history, queue.queue_total)" in guest
    assert "playbackHandle.applyQueue(msg.queue, msg.history, msg.queue_total)" in guest
    for store in ("queueReceipts", "surpriseTokens"):
        assert f"{store}.prune(queue.queue, queue.queue_total)" in guest
        assert f"{store}.prune(msg.queue, msg.queue_total)" in guest


def test_queue_remove_plans_group_a_token_run_before_albums():
    guest = GUEST_APP.read_text(encoding="utf-8")
    plan = guest[guest.index("function guestRemovePlan("):]
    plan = plan[:plan.index("\n}\n")]
    assert "surpriseTokens.forget" not in plan, (
        "removing one row never forgets the token the rest of its batch shares")
    assert plan.index("owner_token") < plan.index("queueReceipts.ownedFor(")
    admin = ADMIN_APP.read_text(encoding="utf-8")
    aplan = admin[admin.index("function adminRemovePlan("):]
    aplan = aplan[:aplan.index("\n}\n")]
    assert aplan.index("owner_token") < aplan.index("album_id"), (
        "the host's plan groups a same-token run before it groups by album")


_RECEIPT_CAP_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const full = fs.readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const start = full.indexOf('const queueReceipts = {');
const src = full.slice(start, full.indexOf('\n};\n', start) + 4);
const store = {};
const ctx = { localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } } };
vm.createContext(ctx);
vm.runInContext(src + '\n;this.Q = queueReceipts;', ctx);
const batch = (b) => ({ entries: Array.from({ length: 100 }, (_, i) => ({ track_id: b + i, added_at: 'at' })) });
for (const b of ['a', 'b', 'c', 'd', 'e', 'f', 'g']) ctx.Q.save(batch(b));
const list = ctx.Q.load();
process.stdout.write(JSON.stringify({
  entries: list.reduce((n, r) => n + (r.entries ? r.entries.length : 1), 0),
  first: list[0].entries[0].track_id, last: list[list.length - 1].entries[0].track_id,
}));
"""


def test_guest_receipts_never_hold_more_entries_than_the_queue_can():
    """While a truncated guest queue skips pruning, receipts can only grow. The
    queue holds at most 500 rows, so the store keeps at most that many entries
    and drops the oldest receipts first, leaving room in device storage."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    result = subprocess.run([node, "-e", _RECEIPT_CAP_HARNESS, str(GUEST_APP)],
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    out = json.loads(result.stdout.decode("utf-8"))
    assert out["entries"] <= 500
    assert out["last"] == "g0", "the newest receipt is kept"
    assert out["first"] != "a0", "the oldest receipts go first"


_GUEST_PLAN_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const full = fs.readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const start = full.indexOf('const queueReceipts = {');
const planAt = full.indexOf('function guestRemovePlan(');
const src = full.slice(start, full.indexOf('\n}\n', planAt) + 3);
const store = {};
const ctx = {
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } },
  crypto: require('crypto').webcrypto, calls: [], toasts: [], removed: null,
};
ctx.api = async (m, p, b) => {
  ctx.calls.push(b);
  const asked = b.entries ? b.entries.length : 1;
  return [200, { ok: true, removed: ctx.removed === null ? asked : ctx.removed }];
};
ctx.showToast = (m) => { ctx.toasts.push(m); };
vm.createContext(ctx);
vm.runInContext(src + '\n;this.Q = queueReceipts; this.S = surpriseTokens; this.plan = guestRemovePlan;', ctx);
const { Q, S, plan } = ctx;
const keys = (b) => (b.entries || [b]).map((e) => e.track_id).join(',');
const shape = (p) => ({
  singles: p.singles.map((s) => s.idx),
  groups: p.albums.map((g) => ({ idxs: g.idxs, label: g.label || null, perRow: (g.rowRemovers || []).length })),
});
(async () => {
  const out = {};
  const T = S.reserve();
  const row = (id, tok) => ({ track_id: id, added_at: 'at-' + id, owner_token: tok || null });
  const A = row('a', T), B = row('b', T), C = row('c', T), D = row('d', T), X = row('x');
  Q.save({ entries: [A, B, C, D].map((r) => ({ track_id: r.track_id, added_at: r.added_at })) });
  Q.save({ track_id: 'x', added_at: 'at-x' });

  // Whole queue on screen; the host moved X into the middle of the batch.
  let p = plan([A, B, X, C, D], { queueTotal: 5 });
  out.split = shape(p);
  await p.albums[0].remove();
  out.splitBar = keys(ctx.calls.pop());
  out.splitToast = ctx.toasts.pop();

  // Truncated: the guest sees X, A, B; C and D sit beyond the window.
  p = plan([X, A, B], { queueTotal: 5 });
  out.truncated = shape(p);
  await p.albums[0].remove();
  out.truncatedBar = keys(ctx.calls.pop());

  // One row's own remove takes that row only and keeps the shared token.
  await p.albums[0].rowRemovers[0]();
  out.rowBody = ctx.calls.pop();
  out.tokenKept = S.has(T);

  // Already gone / partly gone wording.
  ctx.removed = 0; await p.albums[0].remove(); out.goneToast = ctx.toasts.pop();
  ctx.removed = 1; await p.albums[0].remove(); out.partToast = ctx.toasts.pop();
  ctx.removed = null;

  // Prune: a truncated queue keeps ownership of rows beyond the window.
  store['jukeplox.surpriseTokens'] = JSON.stringify([{ t: T, ts: 0 }]);
  Q.prune([X], 5); S.prune([X], 5);
  out.keptTruncated = [Q.load().length, S.has(T)];
  Q.prune([X], 1); S.prune([X], 1);
  out.prunedWhole = [Q.load().length, S.has(T)];

  // The token store lost the token: the receipt still owns the run, and the
  // rows' echoed token still labels it a playlist. An album has no token.
  const E = row('e', 'lost'), F = row('f', 'lost'), G = row('g'), H = row('h');
  Q.save({ entries: [E, F].map((r) => ({ track_id: r.track_id, added_at: r.added_at })) });
  Q.save({ entries: [G, H].map((r) => ({ track_id: r.track_id, added_at: r.added_at })) });
  out.lostAndAlbum = shape(plan([E, F, G, H], { queueTotal: 4 }));

  // A Surprise pick is one row: a chip, never a group.
  const U = S.reserve();
  out.surprise = shape(plan([row('s', U), X], { queueTotal: 2 }));
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_guest_remove_plan_groups_own_playlist_batch_node_vm():
    """The guest's own playlist batch is one group with the full-height bar and a
    per-row remove. The bar takes the rows of its run, plus, on a truncated queue,
    the receipt's rows beyond the window; a row the host moved out of the run
    stays. One row's remove never forgets the batch's token, and a truncated
    queue never prunes ownership of rows it cannot see."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; the guest plan is covered only structurally")
    result = subprocess.run([node, "-e", _GUEST_PLAN_HARNESS, str(GUEST_APP)],
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    out = json.loads(result.stdout.decode("utf-8"))
    label = "Remove these playlist tracks"
    assert out["split"] == {"singles": [2], "groups": [
        {"idxs": [0, 1], "label": label, "perRow": 2}, {"idxs": [3, 4], "label": label, "perRow": 2}]}
    assert out["splitBar"] == "a,b", "a whole queue on screen: the bar takes its own run only"
    assert "playlist" in out["splitToast"] and "album" not in out["splitToast"]
    assert out["truncated"] == {"singles": [0], "groups": [{"idxs": [1, 2], "label": label, "perRow": 2}]}
    assert out["truncatedBar"] == "a,b,c,d", "a truncated queue: the bar also takes the batch rows beyond the window"
    assert out["rowBody"] == {"track_id": "a", "added_at": "at-a"}
    assert out["tokenKept"] is True
    assert out["goneToast"] == "Already gone"
    assert "had already left the queue" in out["partToast"]
    assert out["keptTruncated"] == [2, True]
    assert out["prunedWhole"] == [1, False]
    assert out["lostAndAlbum"] == {"singles": [], "groups": [
        {"idxs": [0, 1], "label": label, "perRow": 2}, {"idxs": [2, 3], "label": None, "perRow": 0}]}
    assert out["surprise"] == {"singles": [0, 1], "groups": []}


_ADMIN_PLAN_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const full = fs.readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const at = full.indexOf('function adminRemovePlan(');
const src = full.slice(at, full.indexOf('\n}\n', at) + 3);
const ctx = { calls: [], toasts: [], deleted: [] };
ctx.api = async (m, p, b) => { ctx.calls.push([p, b]); return { ok: true, removed: b.entries.length }; };
ctx.queueRemove = async (i) => { ctx.deleted.push(i); };
ctx.showToast = (m) => { ctx.toasts.push(m); };
vm.createContext(ctx);
vm.runInContext(src + '\n;this.plan = adminRemovePlan;', ctx);
(async () => {
  const row = (id, tok, album) => ({ track_id: id, added_at: 'at-' + id, owner_token: tok || null, album_id: album || null });
  // a2 shares its album with the batch's first row: the album run stops there.
  const items = [row('p1', 'k', 'al'), row('p2', 'k', 'al'), row('p3', 'k', 'al2'),
                 row('a1', null, 'al3'), row('a2', null, 'al3'), row('s1', 'one', 'al4'),
                 row('z1', null, 'al5'), row('q1', 'm', 'al5'), row('q2', 'm', 'al5')];
  const p = ctx.plan(items, {});
  const out = {
    singles: p.singles.map((s) => s.idx),
    groups: p.albums.map((g) => ({ idxs: g.idxs, label: g.label || null, perRow: (g.rowRemovers || []).length })),
  };
  await p.albums[0].remove();
  const [path, body] = ctx.calls.pop();
  out.path = path; out.bar = body.entries.map((e) => e.track_id).join(',');
  out.toast = ctx.toasts.pop();
  await p.albums[0].rowRemovers[1]();
  out.deleted = ctx.deleted.pop();
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_admin_remove_plan_groups_any_playlist_batch_node_vm():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; the admin plan is covered only structurally")
    result = subprocess.run([node, "-e", _ADMIN_PLAN_HARNESS, str(ADMIN_APP)],
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    out = json.loads(result.stdout.decode("utf-8"))
    assert out["groups"] == [
        {"idxs": [0, 1, 2], "label": "Remove these playlist tracks", "perRow": 3},
        {"idxs": [3, 4], "label": None, "perRow": 2},
        {"idxs": [7, 8], "label": "Remove these playlist tracks", "perRow": 2},
    ], "a same-token run is one playlist group even across albums; album grouping follows"
    assert out["singles"] == [5, 6], (
        "a one-row token (a Surprise pick) is a plain row, and an album run stops at a batch")
    assert out["path"] == "/api/queue/undo" and out["bar"] == "p1,p2,p3"
    assert out["toast"] == "Removed 3 playlist tracks"
    assert out["deleted"] == 1, "one track inside the group stays removable on its own"


def test_playlist_match_is_chunked_cached_and_survives_a_failed_chunk():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    assert "const _PL_CHUNK = " in sec and "const _PL_MATCH_CAP = 3;" in sec and "'jukeplox.playlists.matches'" in sec
    m = re.search(r"async function renderPlaylistTab\(\)\s*\{(.*?)\n  \}\n", sec, re.S)
    body = m.group(1)
    assert "'/api/scan-status'" in body, "the catalog stamp is read before deciding to match"
    assert "_matchCache.get(" in body and "_matchCache.put(" in body
    assert body.index("await _api('POST', '/api/playlist/match'") > body.index("_matchCache.get("), (
        "a cache hit renders without a match call")
    assert "Matching…" not in body, (
        "one line reports progress while matching: the summary no longer repeats the progress line")
    assert "couldn’t finish" in body or "couldn\u2019t finish" in body, "a failed chunk keeps the rows and offers Retry"
    # The cache is written once, after the loop, only when no chunk saw the stamp
    # move, and never on the failed path (which returns first and clears the
    # disabled bulk placeholder). A Retry resumes a partial only for the
    # same playlist, upload and stamp.
    loop = body.index("for (let i = rows.length; i < total; i += _PL_CHUNK)")
    failed = body.index("if (failed) {")
    put = body.index("if (!stampMoved) _matchCache.put(")
    assert loop < failed < body.index("return;", failed) < put, "cache write follows the loop and the failed return"
    assert "(body.catalog_version || null) !== version) stampMoved = true" in body
    assert body.index("slot.innerHTML = ''", failed) < put, "a failed chunk clears the disabled bulk placeholder"
    assert "_plPartial.key === shown.key && _plPartial.loaded_at === shown.loaded_at" in body
    assert "_plPartial.version === version" in body, "a partial resumes only under the same stamp"
    cache = sec[sec.index("const _matchCache = {"):]
    cache = cache[:cache.index("\n  };\n")]
    assert "loaded_at" in cache and "version" in cache, (
        "a cache entry is a hit only when the catalog stamp AND the playlist's loaded_at match "
        "(a same-name re-upload refreshes loaded_at)")
    assert "slice(0, _PL_MATCH_CAP)" in cache


def test_playlist_can_be_removed_and_restored_with_an_undo_toast():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    store = sec[sec.index("const _playlistStore = {"):]
    store = store[:store.index("\n  };\n")]
    assert "remove(key)" in store and "restore(entry, index)" in store
    restore = store[store.index("restore(entry, index)"):]
    assert "splice(" in restore and "slice(0, _PL_CAP)" in restore, (
        "undo puts the playlist back at its old index, then the ten-playlist cap is re-applied")
    picker = re.search(r"function _plPickerRow\([^)]*\)\s*\{(.*?)\n  \}\n", sec, re.S).group(1)
    assert "onAction" in picker and "_plRemove(" in picker, "each loaded playlist carries a remove action"
    assert "wrapLabels: true" in picker, "the full name wraps inside the popover"
    show = sec[sec.index("function _plShowToast(text, action, isUndo)"):]
    show = show[:show.index("\n  }\n")]
    assert "_config.toast(text, action ? { action: { label: action.label, onAction: action.onAction } } : undefined)" in show, (
        "the undo toast is the page's own toast with an action; the module has no second toast system")
    assert "_plActionToast" not in browse, "one helper, _plToast, carries every Playlist tab toast"
    assert "jp-action-toast" not in browse and "_actionToastEl" not in browse
    for page in ("static/guest/app.js", "static/admin/app.js"):
        pg = (ROOT / page).read_text(encoding="utf-8")
        st = pg[pg.index("function showToast(msg, opts)"):]
        st = st[:st.index("\n}\n")]
        assert "action.label" in st and "8000" in st and "3000" in st, page
        assert "mouseenter" in st and "focusin" in st, page + ": paused while hovered or focused"
        assert "return btn;" in st, page + ": hands back the action button so a keyboard remove can focus Undo"
        assert "'jp-pill toast-action'" in st, page + ": the action button is the shared pill"
    for tpl in (GUEST_TEMPLATE, ADMIN_TEMPLATE):
        assert ".toast .toast-action { pointer-events: auto" in tpl.read_text(encoding="utf-8")
    rm = sec[sec.index("function _plRemove("):]
    rm = rm[:rm.index("\n  }\n")]
    assert "_plToast(`Removed" in rm and "{ undo: () => {" in rm and "restore(" in rm
    # Removing a playlist that is not shown only refreshes the picker; undo
    # re-shows the removed one only when it was the shown one. Both decided
    # BEFORE the store changes.
    assert rm.index("const wasShown = ") < rm.index("_playlistStore.remove(key)")
    assert "if (wasShown) renderPlaylistTab(); else _plRefreshPicker();" in rm
    assert "if (wasShown) _playlistStore.setShown(key);" in rm
    # A keyboard removal replaces the focused trigger, so focus is moved on
    # deliberately: Undo first, then the new trigger, then the file input.
    assert "const fromKeyboard = !!(via && via.keyboard);" in rm, (
        "keyboard-ness comes from the picker; a tapped ✕ holds focus too, so activeElement cannot tell")
    assert rm.index("const undo = _plToast(") < rm.index("if (next) next.focus();")
    shared = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    assert "action.onAction(v, { keyboard: false })" in shared and "act.onAction(opts[activeIdx][0], { keyboard: true })" in shared
    # A stale undo never resurrects over a newer same-name upload, the pending
    # undo is superseded by that upload, and an eviction on undo is reported.
    assert "p.loaded_at > entry.loaded_at)) return { restored: false, evicted: [] }" in store
    assert "if (!restored) return;" in rm and "_plUndoKey = key;" in rm and "_plToast(_plEvictedMsg(evicted))" in rm
    load = sec[sec.index("function _plLoadParsed("):]
    load = load[:load.index("\n  }\n")]
    # The eviction toast is told only after a write that really happened: a
    # store that could not be written says so and returns before any toast.
    assert "else if (evicted.length) _plToast(_plEvictedMsg(evicted));" in load
    assert load.index("if (!saved.ok) {") < load.index("_plEvictedMsg(evicted)")
    assert "else if (_plUndoKey === key) _plToast(`Loaded" in load and "{ urgent: true }" in load, (
        "a re-load of the playlist whose Undo is pending supersedes that Undo")
    for fn in ("function _plRemove(", "function _plLoadParsed(", "async function _plLoadLink(",
               "async function _plImportFile(", "function _plPaintChooser("):
        body = sec[sec.index(fn):]
        body = body[:body.index("\n  }\n")]
        assert "_config.toast(" not in body, f"{fn} toasts through _plToast"


def test_playlist_sticky_header_pill_and_label_sizes():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    m = re.search(r"async function renderPlaylistTab\(\)\s*\{(.*?)\n  \}\n", sec, re.S)
    body = m.group(1)
    assert "'pl-sticky'" in body, "picker row + summary sit in a sticky header"
    assert body.index("'pl-sticky'") < body.index("_plIntakeCard(") , "the intake card sits below the sticky header"
    refresh = re.search(r"function _plRefreshPicker\(\)\s*\{(.*?)\n  \}\n", sec, re.S).group(1)
    assert ".pl-sticky" in refresh and "prepend(" not in refresh
    rail = RAIL_CSS.read_text(encoding="utf-8")
    # The header is docked with the search bar's own rule (one selector list),
    # so the opaque base --surface needs on translucent schemes is defined once.
    sticky = re.search(r"\.pl-sticky, #search-bar\s*\{([^}]*)\}", rail)
    assert sticky and "position: sticky" in sticky.group(1) and "elev-base" in sticky.group(1), (
        "--surface is translucent on some schemes; the header needs the opaque base "
        "#search-bar and the sort popover already use, or rows show through it")
    assert not re.search(r"\.pl-sticky\s*\{", rail), "no second copy of the docked-bar background"
    # The probable pill is a .trk-tag in the same selector list; its own rule
    # adds only the state colour and its placement.
    tag = re.search(r"\.trk-tag, \.pl-pill\s*\{([^}]*)\}", rail)
    assert tag, "the probable pill draws its geometry from .trk-tag"
    size = float(re.search(r"font-size:\s*\.?(\d*\.?\d+)rem", tag.group(1)).group(1))
    assert size >= 0.7, "the probable pill is at least 11px"
    own = re.search(r"^\.pl-pill\s*\{([^}]*)\}", rail, re.M).group(1)
    for copied in ("font-size", "padding", "border-radius", "line-height"):
        assert copied not in own, f".pl-pill re-declares .trk-tag's {copied}"
    assert re.search(r"\.pl-picker \.jp-sortctl-label\s*\{[^}]*text-overflow: ellipsis", rail), (
        "a long playlist name truncates on one line in the trigger")
    row = re.search(r"function _playlistRow\(r\)\s*\{(.*?)\n  \}\n", sec, re.S).group(1)
    assert "album_id: r.album_id" in row, "Go to album needs the album id on the track object"


def test_active_tab_is_re_revealed_on_width_change_and_admin_strip_never_orphans_radio():
    """Rotation left the active tab off-screen behind the docked gear, and at
    1280 wide the admin strip put Radio alone on a second row (rig review
    2026-12-23). The reveal is the shared nudge; it runs only when the viewport
    WIDTH changed, so a mobile URL bar collapsing during a scroll leaves a
    hand-scrolled strip alone. The admin grid is bounded to the widths where
    one row cannot fit; wider screens widen the page so it does."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert "function _revealTab(btn)" in browse
    pane = browse[browse.index("function _showPane(viewId)"):]
    pane = pane[:pane.index("\n  }\n")]
    assert "_revealTab(btn)" in pane
    mount = browse[browse.index("function mountBrowser("):browse.index("function mountBrowser(") + 8000]
    assert "addEventListener('resize'" in mount and "innerWidth" in mount and "_revealTab(" in mount
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    # A 1440p screen showed the ten tabs as two rows of five (owner report
    # 2026-12-28): the page was capped at 1280px, so the browse panel never
    # grew past ~808px while one row needs ~820px of strip. The Jukebox view's
    # cap now lets a wide screen give browse the room, and the balanced grid covers only the
    # widths below that, where one row still cannot fit.
    cap = re.search(r"@media \(min-width: 960px\)\s*\{[^}]*\}\s*(?:/\*.*?\*/\s*)?main:has\(#pview-jukebox\.active\) \{ max-width: (\d+)px; \}", admin, re.S)
    assert cap and int(cap.group(1)) >= 1600, (
        "a wide screen must widen the browse panel enough for the ten tabs on one row")
    grid = re.search(r"@media \(min-width: 1024px\) and \(max-width: (\d+)px\)\s*\{[^}]*\.admin-shell #tabs\s*\{[^}]*grid",
                     admin, re.S)
    assert grid, "the balanced five-column grid is bounded above, so wide screens keep one row"
    assert 1280 < int(grid.group(1)) < int(cap.group(1)), (
        "the grid stops below the page cap: between 1024px and its bound one row cannot fit, so it balances 5+5")
    # A tapped tab at the strip's right edge is revealed too, after the view
    # switch has shown the docked gear.
    assert "_strip.addEventListener('click'" in mount and "requestAnimationFrame(() => _revealTab(t))" in mount


def test_playlist_second_rig_review_unity_and_states():
    """Adversarial rig review 2026-12-24 (three reviewers, one on visual unity):
    the tab's chrome reuses the app's own pieces and its empty, matching and
    failed states say what is happening."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    rail = RAIL_CSS.read_text(encoding="utf-8")
    shared = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    # One pill recipe for Load / Add / Retry / Undo; the playlist-only recipes are gone.
    assert re.search(r"\.jp-pill\s*\{", rail) and ".jp-pill-accent" in rail and ".jp-pill:disabled" in rail
    for dead in (".pl-addall {", ".pl-retry { margin-left: .4rem; padding"):
        assert dead not in rail, dead
    for rule in re.findall(r"\.pl-picker \.jp-sortctl-trigger\s*\{([^}]*)\}", rail):
        assert "height" not in rule and "padding" not in rule, (
            "the trigger's height belongs to createSortControl for every instance")
    assert "add.className = 'pl-add jp-pill';" in sec and "retry.className = 'pl-retry jp-pill';" in sec
    # The shared picker keeps its own trigger height; the popover gets room and a two-line clamp.
    assert ".pl-picker .jp-sortctl-trigger { max-width: min(12rem, 100%); }" in rail
    assert ".pl-picker .jp-sortctl-pop { min-width:" in rail
    assert "-webkit-line-clamp:2" in shared[shared.index(".jp-sortctl-item.jp-sortctl-wrap-labels"):][:200]
    assert "aria-keyshortcuts', 'Delete'" in shared, "the ✕ names its shortcut"
    # Nothing loaded: no empty header band; while matching the summary says so.
    m = re.search(r"async function renderPlaylistTab\(\)\s*\{(.*?)\n  \}\n", sec, re.S)
    body = m.group(1)
    assert "head.hidden = !(lists.length || _plLoading.size);" in body and "summary.hidden = !shown;" in body
    assert "'Retry picks up where it stopped'" in body
    assert ".pl-sticky[hidden] { display: none; }" in rail
    refresh = re.search(r"function _plRefreshPicker\(\)\s*\{(.*?)\n  \}\n", sec, re.S).group(1)
    assert "if (head) head.hidden = true; return;" in refresh
    # Header edge and progress strip match the app's existing treatments.
    sticky = re.search(r"\.pl-sticky, #search-bar\s*\{([^}]*)\}", rail).group(1)
    assert "border-bottom: 1px solid var(--divider)" in sticky and "box-shadow" not in sticky
    assert re.search(r"\.pl-progress\s*\{ margin: [^;]+; \}", rail), "the progress strip is a line, not a bordered card"
    pill = re.search(r"\.trk-tag, \.pl-pill\s*\{([^}]*)\}", rail).group(1)
    assert "font-size: .72rem" in pill and "padding: .1rem .5rem" in pill, "the probable pill shares .trk-tag geometry"
    # Artist spelling differences are not a different artist.
    assert "function _plSameArtist(a, b)" in sec and "_plSameArtist(r.entry_artist, r.artist)" in sec
    # The upload message sits above the how-to; the how-to closes with the link guidance.
    card = sec[sec.index("function _plIntakeCard("):]
    card = card[:card.index("\n  }\n")]
    assert card.index('class="pl-msg"') < card.index('<details class="pl-how settings-disclosure">')
    clear = sec[sec.index("function _plRestoreLead("):]
    clear = clear[:clear.index("\n  }\n")]
    assert "how.open = false" in clear
    assert "'That looks like a Spotify link." in sec, "a short link may not be a playlist at all"
    # Counts are formatted alike on the strip.
    assert "available.toLocaleString()" in body and "(1000).toLocaleString()" in body


def test_playlist_tab_chrome_draws_from_shared_recipes_at_40px():
    """Visual-unity rig review 2026-12-26: the tab's remaining copied styles
    collapse into the shared definitions they copied, and its small targets
    reach 40px in those shared definitions, so both pages measure the same."""
    rail = RAIL_CSS.read_text(encoding="utf-8")
    shared = (ROOT / "static/shared.js").read_text(encoding="utf-8")
    sheet = shared[shared.index("function _ensureSortControlStyles("):shared.index("function createSortControl(")]
    sheet = sheet.replace(" ", "").replace("\n", "")
    # The shared pill and the shared sort trigger are 40px, each in its one definition.
    pill = re.search(r"\.jp-pill\s*\{([^}]*)\}", rail).group(1)
    assert "min-height: 40px" in pill
    trig = re.search(r"\.jp-sortctl-trigger\{([^}]*)\}", sheet).group(1)
    assert "min-height:40px" in trig and "box-sizing:border-box" in trig
    act = re.search(r"\.jp-sortctl-act\{([^}]*)\}", sheet).group(1)
    assert "width:40px" in act and "height:40px" in act, "the picker's remove ✕ is a 40px target"
    assert ".jp-sortctl-act::before" not in sheet, "the old invisible hit area is gone with the real size"
    # One field recipe: the paste field and both search boxes.
    field = re.search(r"\.jp-field\s*\{([^}]*)\}", rail).group(1)
    assert "min-height: 40px" in field and "font-size: 1rem" in field and "background: var(--surface2)" in field
    assert re.search(r"\.jp-field:focus\s*\{[^}]*border-color: var\(--accent-ui", rail)
    link = re.search(r"\.pl-link-input\s*\{([^}]*)\}", rail).group(1)
    for copied in ("padding", "border", "background", "font-size"):
        assert copied not in link, f".pl-link-input re-declares the field's {copied}"
    assert "the search box's field look" not in rail and "The search boxes' geometry" not in rail
    for tpl, sel in ((GUEST_TEMPLATE, "#search-bar input {"), (ADMIN_TEMPLATE, ".admin-shell #search-input {")):
        src = tpl.read_text(encoding="utf-8")
        assert re.search(r'<input type="search" id="search-input" class="jp-field"', src), tpl.name
        rule = src[src.index(sel):]
        rule = rule[:rule.index("}")]
        for copied in ("padding:", "background", "border-radius", "font-size"):
            assert copied not in rule, f"{tpl.name}: the search box re-declares the field's {copied}"
    # The file button takes the full-width action shape and keeps its solid fill.
    wide = re.search(r"\.jp-action-wide\s*\{([^}]*)\}", rail).group(1)
    assert "border-radius: 10px" in wide and "border: 1px solid var(--border)" in wide and "font-weight: 700" in wide
    assert "min-height: 40px" in wide
    fbtn = re.search(r"\.pl-file-btn\s*\{([^}]*)\}", rail).group(1)
    assert "var(--accent-grad" in fbtn and "var(--on-accent)" in fbtn
    for copied in ("padding", "border-radius", "font-size", "font-weight"):
        assert copied not in fbtn, f".pl-file-btn re-declares the wide action's {copied}"
    # The Settings disclosure is shared, unchanged, and the export help uses it.
    admin = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert ".settings-disclosure" not in admin[:admin.index("</style>")], "the disclosure style moved to rail.css"
    assert ".settings-disclosure { margin-top: .4rem; }" in rail
    assert ".settings-disclosure > summary { cursor: pointer; font-size: .8rem; color: var(--muted); }" in rail
    assert not re.search(r"\.pl-how summary\s*\{[^}]*color", rail), "no second disclosure colour"
    how = re.search(r"\.pl-how > summary\s*\{([^}]*)\}", rail).group(1)
    assert "min-height: 40px" in how, "the export help link is a 40px target"
    # The idle nudge is the shared pill; its own rule keeps only placement.
    pb = PLAYBACK_JS.read_text(encoding="utf-8")
    assert 'class="np-nudge jp-pill"' in pb
    queue = QUEUE_CSS.read_text(encoding="utf-8")
    nudge = re.search(r"\.np-nudge\s*\{([^}]*)\}", queue).group(1)
    for copied in ("padding", "background", "border", "font-size"):
        assert copied not in nudge, f".np-nudge re-declares the pill's {copied}"
    assert ".np-nudge:hover" not in queue, "the pill's hover (pointer devices only) applies"
    # A landscape phone: the header compacts onto one line and stays docked.
    land = re.search(r"@media \(orientation: landscape\) and \(max-height: 500px\)\s*\{(.*?)\n\}", rail, re.S)
    assert land and ".pl-sticky" in land.group(1) and ".pl-summary" in land.group(1)
    assert "position" not in land.group(1), "the compact header stays sticky"


def test_playlist_library_filter_starts_from_the_hit_rate_and_remembers():
    """An "Only in library" / "Show all" pill in the summary strip. Hidden
    while matching; when matching finishes it starts from the device's
    remembered choice, else on when fewer than half the rows can play (rows
    held by the Plex lock cannot). A list matched while the person scrolled
    past the first screen keeps every row until the next visit. The summary
    says how many rows are hidden."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    body = _pl_fn_body(sec, "async function renderPlaylistTab()")
    assert "<span class=\"pl-filter-slot\"></span><span class=\"pl-bulk-slot\"></span>" in body
    start = body.index("_plStartFilter(host, matched);")
    assert body.index("progress.remove();") < start and body.index("if (failed) {") < start, (
        "the toggle is hidden while matching and on a failed match; it appears once matching finishes")
    assert "_plOnly = false;" in body[:body.index("await _api('GET', '/api/scan-status')")], (
        "every render starts with all rows shown")
    assert "const _PL_ONLY_KEY = 'jukeplox.playlists.onlyInLibrary';" in sec
    assert sec.count("_PL_ONLY_KEY") == 3, "one key: declared, read once, written once"
    pref = _pl_fn_body(sec, "function _plOnlyPref()")
    assert "localStorage.getItem(_PL_ONLY_KEY)" in pref and "typeof v === 'boolean'" in pref
    playable = _pl_fn_body(sec, "function _plPlayableCount()")
    assert "r.track_id && !_plexLocked(r)" in playable, "Plex-held rows count as not playable, as for Add all"
    begin = _pl_fn_body(sec, "function _plStartFilter(host, matched)")
    assert "pref !== null ? pref : playable * 2 < _plRows.length" in begin
    assert "playable > 0 && playable < _plRows.length" in begin, (
        "no toggle at 100% playable, and none at 0 (every row shows with the none-in-library line)")
    assert "if (!matched || _plWithinFirstScreen())" in begin and "_plOnlyDeferred = true" in begin
    flip = _pl_fn_body(sec, "function _plApplyOnly(on, remember)")
    assert "if (remember) _lsWrite(_PL_ONLY_KEY, on);" in flip and "_plOnlyDeferred = null;" in flip
    assert "classList.toggle('pl-only-lib', on)" in flip
    paint = _pl_fn_body(sec, "function _plPaintFilter()")
    assert "pill.className = 'pl-only jp-pill';" in paint, "the toggle is the shared pill"
    assert "_plOnly ? 'Show all' : 'Only in library'" in paint
    assert "hidden`" in paint and "(total - playable).toLocaleString()" in paint
    assert "e.stopPropagation()" in paint and "const keep = _plAnchorNow();" in paint and "_plPlace(keep)" in paint, (
        "flipping the filter keeps the person on the row they were looking at")
    first = _pl_fn_body(sec, "function _plWithinFirstScreen()")
    assert "owner.clientHeight" in first and "owner === el ? el.scrollTop" in first
    rail = RAIL_CSS.read_text(encoding="utf-8")
    assert ".pl-rows.pl-only-lib .pl-unavailable { display: none; }" in rail
    assert 'body[data-source-lock="plex"] .pl-rows.pl-only-lib .no-plex-hold { display: none; }' in rail
    assert ".pl-filter-slot:empty { display: none; }" in rail
    assert ".pl-summary[hidden] { display: none; }" in rail, (
        "the strip's display:flex would otherwise keep a hidden summary 2.6rem tall")


def test_playlist_summary_names_a_possible_next_step():
    """A cut Spotify playlist says how to load the rest, a playlist of podcast
    episodes says why nothing matched, one with nothing in the library says
    so, and a failed match never leaves the strip empty."""
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    body = _pl_fn_body(sec, "async function renderPlaylistTab()")
    assert "upload a shorter export" not in body, "Exportify cannot export part of a playlist"
    assert "split the playlist in Spotify and export the rest.</span>" in body
    assert "shown.entries.every(e => e.unavailable)" in body and "shown.source !== 'youtube'" in body
    assert "'This playlist holds only podcast episodes, which can\\u2019t be matched.'" in body
    assert "`None of these ${rows.length.toLocaleString()} ${unit} are in the library.`" in body
    failed = body[body.index("if (failed) {"):]
    failed = failed[:failed.index("return;")]
    assert "summary.querySelector('.pl-count').textContent = '';" not in failed
    assert "of the first ${rows.length.toLocaleString()}</b> in the library" in failed
    assert "summary.hidden = !rows.length;" in failed, "with nothing matched the strip hides rather than sits empty"


def test_playlist_keeps_its_place_across_tabs_load_and_repick():
    """The place in the list is the playlist key, its loaded_at, a row index
    and an offset. A passive, frame-throttled scroll listener records it only
    while the view is active (re-checked inside the frame, so a tab switch
    cannot record zeros); the tab's later activations put it back with an
    instant scrollTop. ＋ Load and Escape open and close the card without
    losing the place, and re-picking the shown playlist does not re-render."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    paint = _pl_fn_body(sec, "function _plPaintRows(target, list, from)")
    assert "row.dataset.plIdx = String((from || 0) + i);" in paint, (
        "rows carry their index: a playlist can repeat a track and unavailable rows have no id")
    body = _pl_fn_body(sec, "async function renderPlaylistTab()")
    assert "_plPaintRows(rowsHost, rows.slice(from), from);" in body
    rec = _pl_fn_body(sec, "function _plOnScroll()")
    assert "requestAnimationFrame(" in rec
    frame = rec[rec.index("requestAnimationFrame("):]
    assert "classList.contains('active')" in frame and "_plPlacing" in frame
    assert "{ capture: true, passive: true }" in sec and "addEventListener('scroll', _plOnScroll" in sec
    now = _pl_fn_body(sec, "function _plAnchorNow()")
    assert "_scrollOwner(el)" in now and "loaded_at: _plShownRef.loaded_at" in now and "+row.dataset.plIdx" in now
    place = _pl_fn_body(sec, "function _plPlace(a)")
    assert "a.loaded_at !== _plShownRef.loaded_at" in place and "owner.scrollTop +=" in place
    assert "getClientRects().length" in place, "a row the filter hides gives way to the nearest shown row"
    assert "_plPlacing = _plAnchor && shown" in body and "if (_plPlacing && _plPlace(_plPlacing)) _plPlacing = null;" in body, (
        "a re-render of the same playlist waits for the row, then puts the list back")
    act = browse[browse.index("function activateView(viewId)"):]
    act = act[:act.index("\n  }\n")]
    branch = act[act.index("viewId === 'playlist-view'"):]
    assert "_plReturnToPlace();" in branch
    back = _pl_fn_body(sec, "function _plReturnToPlace()")
    assert "if (_plOnlyDeferred) _plApplyOnly(true, false);" in back and "_plPlace(_plAnchor);" in back
    picker = _pl_fn_body(sec, "function _plPickerRow(lists, shownKey)")
    assert "_plSetCardOpen(card.hidden)" in picker
    assert "if (!_plShownRef || _plShownRef.key !== k) renderPlaylistTab();" in picker, (
        "re-picking the playlist already shown leaves the list where it is")
    card = _pl_fn_body(sec, "function _plSetCardOpen(open)")
    assert "_plCardReturn = _plAnchorNow();" in card and "f.focus({ preventScroll: true })" in card
    assert "add.focus({ preventScroll: true })" in card
    assert "aria-expanded" in card
    assert "e.key === 'Escape' && el.querySelector('.pl-add')" in body and "_plSetCardOpen(false)" in body


# ── YouTube playlist links (Playlist tab second intake) ───────────────────────

def _yt_pattern(sec):
    m = re.search(r"const _PL_YT_IN_TEXT = /(.*)/i;", sec)
    assert m, "the YouTube link pattern must be a single regex literal beside _PL_URL_IN_TEXT"
    return re.compile(m.group(1), re.I)


def test_youtube_link_pattern_finds_playlist_links_in_text_without_lookbehind():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    pat = _yt_pattern(sec)
    pl = "PLx7Fq2_Ab-c9Zt4"
    accepted = {
        f"check this out https://music.youtube.com/playlist?list={pl}&si=abc": f"https://music.youtube.com/playlist?list={pl}&si=abc",
        f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={pl}&index=2": f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={pl}&index=2",
        f"https://youtu.be/dQw4w9WgXcQ?list={pl}": f"https://youtu.be/dQw4w9WgXcQ?list={pl}",
        f"youtube.com/playlist?list={pl}": f"youtube.com/playlist?list={pl}",
        f"(https://m.youtube.com/playlist?list={pl})": f"https://m.youtube.com/playlist?list={pl})",
    }
    for text, link in accepted.items():
        m = pat.search(text)
        assert m, f"should route to the Playlist tab: {text}"
        assert m.group(1) == link, f"the first group is the link as pasted: {text}"
    # Any other YouTube link also goes to the tab, where the server explains
    # it is not a playlist (rig review: a video link gave "No results").
    for text in ["https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/@SomeChannel"]:
        assert pat.search(text), f"a YouTube link that is not a playlist still routes: {text}"
    for text in [
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "list=PLx7Fq2_Ab-c9Zt4",
        "youtube playlist",
    ]:
        assert not pat.search(text), f"should run an ordinary search: {text}"


def test_search_box_routes_a_youtube_link_with_the_link_before_the_debounce():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    wire = browse[browse.index("function _wireSearch()"):browse.index("async function doSearch(")]
    yt = wire.index("const ytLink = q ? _plYouTubeLinkIn(q) : null;")
    route = wire.index("if (ytRoutes && _plTabReachable()) { _playlistRouteLink(input, ytLink); return; }")
    assert "_plYouTubeId(ytLink) || e.inputType === 'insertFromPaste'" in wire, (
        "a non-playlist YouTube link routes only when pasted, so typing a URL does not jump mid-word")
    assert yt < route < wire.index("searchTimer = setTimeout(() => doSearch(q), 400)"), (
        "the YouTube check runs before the debounce, and only while the tab is reachable, "
        "so a guest whose host hid the tab gets an ordinary search")
    sec = _playlist_section(browse)
    assert "_PL_YT_IN_TEXT.exec(text" in sec


def test_pending_youtube_link_is_consumed_by_render_and_activate():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    render = sec[sec.index("async function renderPlaylistTab()"):]
    render = render[:render.index("\n  }\n")]
    assert "if (_plPendingLink) _plConsumeLink(card);" in render
    act = browse[browse.index("function activateView(viewId)"):]
    act = act[:act.index("\n  }\n")]
    branch = act[act.index("viewId === 'playlist-view'"):]
    assert "_plPendingLink" in branch and "_plConsumeLink(card)" in branch, (
        "a link pasted after the first visit must still start the read")
    consume = sec[sec.index("function _plConsumeLink(card)"):]
    consume = consume[:consume.index("\n  }\n")]
    assert "_config.youtubeLinks === false" in consume and "_plNoKeyText()" in consume, (
        "with no key stored the lead says so instead of reading")
    no_key = sec[sec.index("function _plNoKeyText()"):]
    no_key = no_key[:no_key.index("\n  }\n")]
    assert "_config.authMode === 'admin' ? _PL_YT_NO_KEY_ADMIN : _PL_YT_NO_KEY" in no_key
    assert "Add a YouTube API key in Setup \\u2192 Settings" in sec, "the host is told where the key goes"
    consume_id = consume.index("const id = _plYouTubeId(link);")
    assert consume_id < consume.index("_config.youtubeLinks === false"), (
        "only a playlist link gets the no-key note; any other link asks the server, which explains")


def test_youtube_read_shows_a_loading_row_under_its_own_key():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    body = sec[sec.index("async function _plLoadLink(link, card, fromField)"):]
    body = body[:body.index("\n  }\n")]
    key = body.index("const loadKey = 'loading:yt:' + id;")
    ignore = body.index("if (id && _plLoading.has(loadKey)) return;")
    placeholder = body.index("_plLoading.set(loadKey, stored ? stored.name : 'YouTube playlist')")
    call = body.index("await _api('POST', '/api/playlist/youtube', { url: link })")
    cleared = body.index("_plLoading.delete(loadKey)")
    assert key < ignore < placeholder < call < cleared, (
        "a re-paste of a loading playlist does nothing; the loading row (stored name when a "
        "stored copy exists) goes in before the read and comes out after it, success or not")
    fail = body[body.index("if (status !== 200"):]
    assert "_plLoadParsed" not in fail[:fail.index("return;\n    }")], (
        "a failed read leaves the stored copy untouched")
    assert "d.category === 'no_key'" in body, "a stale page learns about a cleared key from the server"


def test_youtube_entries_keep_the_unavailable_mark_and_their_identity():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    body = sec[sec.index("function _plLoadParsed(p)"):]
    body = body[:body.index("\n  }\n")]
    assert "e.unavailable ? { unavailable: true } : {}" in body, (
        "the stored entries are rebuilt from a fixed field list; dropping the server's mark "
        "would let a full-album upload match as a track")
    assert "p.source === 'youtube' ? p.source_id : null" in body
    assert "_playlistStore.save(p.name, entries, p.truncated, youtubeId)" in body
    render = sec[sec.index("async function renderPlaylistTab()"):]
    render = render[:render.index("\n  }\n")]
    assert "shown.source === 'youtube'" in render and "split the playlist on YouTube to load the rest.</span>" in render, (
        "a truncated YouTube playlist does not ask for a shorter export")


def test_playlist_section_contacts_only_this_server():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    assert sec.count("fetch(") == 1, "the only fetch the section makes itself is the multipart upload"
    targets = re.findall(r"_api\('[A-Z]+',\s*'([^']+)'", sec)
    # /api/queue/undo is the Add toast's Undo: the same server's entry-removal route.
    assert set(targets) <= {"/api/scan-status", "/api/playlist/match", "/api/playlist/youtube",
                            "/api/queue/undo"}, targets
    assert "googleapis" not in sec, (
        "the browser never reads YouTube itself; the server does, with the host's key")


# ── Intake and read robustness (2026-12-26 party-scale review) ────────────────
# Loading files and links behaves predictably under overlap, failure, a full
# device store and several open tabs, and the chooser loads several playlists
# from one file. The repo has no JS runner: the link patterns run in Python and
# the rest is held by source pins.

def _pl_fn_body(sec: str, signature: str) -> str:
    body = sec[sec.index(signature):]
    return body[:body.index("\n  }\n")]


def test_link_patterns_take_quote_and_colon_prefixes_and_the_playlist_link_wins():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    yt = _yt_pattern(sec)
    pl = "PLq3Zr8_Mn-v2Xw7"
    link = f"https://www.youtube.com/playlist?list={pl}"
    for text in (f'"{link}"', f"Link:{link}", f"\u201c{link}\u201d", f"'{link}'"):
        m = yt.search(text)
        assert m and m.group(1) == link, f"the link is found without its quotes: {text}"
    music = f"https://music.youtube.com/browse/VL{pl}"
    assert yt.search(f"Party list: {music}").group(1) == music
    # The identifier pattern reads list= and a YouTube Music browse/VL link,
    # and finds nothing in a lone video link.
    m = re.search(r"const _PL_YT_LIST_ID = /(.*)/;", sec)
    assert m, "the playlist identifier pattern must be a single regex literal"
    ident = re.compile(m.group(1))
    assert ident.search(link).group(1) == pl and ident.search(music).group(1) == pl
    assert not ident.search("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "a lone video link is not a playlist"
    assert "const m = _PL_YT_LIST_ID.exec(link || '');" in _pl_fn_body(sec, "function _plYouTubeId(link)")
    # A paste holding a watch link before a playlist link resolves to the
    # playlist: every match is scanned and the first with an identifier wins.
    paste = "watch this https://youtu.be/dQw4w9WgXcQ then queue " + link
    found = [g for g in (mm.group(1) for mm in yt.finditer(paste))]
    assert [g for g in found if ident.search(g)][0] == link
    fn = _pl_fn_body(sec, "function _plYouTubeLinkIn(text)")
    assert "new RegExp(_PL_YT_IN_TEXT.source, 'gi')" in fn and "if (_plYouTubeId(m[1])) return m[1];" in fn, (
        "the literal keeps its flagless /…/i form for the pins; the scan uses a global copy")
    assert "_PL_YT_IN_TEXT.exec(text" in fn and "return first[1];" in fn, "with no playlist link the first link still routes"


def test_spotify_album_and_track_links_get_the_export_guidance():
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    item = _spotify_item_pattern(sec)
    for text in ("https://open.spotify.com/album/4aZq9Lm2Np7Rt5Vx8Ky3Wb",
                 "listen: https://open.spotify.com/intl-fr/track/4aZq9Lm2Np7Rt5Vx8Ky3Wb?si=x1",
                 "spotify:album:4aZq9Lm2Np7Rt5Vx8Ky3Wb"):
        assert item.search(text), f"should get the export guidance: {text}"
    for text in ("https://open.spotify.com/artist/4aZq9Lm2Np7Rt5Vx8Ky3Wb", "album track"):
        assert not item.search(text), f"should run an ordinary search: {text}"
    wire = browse[browse.index("function _wireSearch()"):browse.index("async function doSearch(")]
    route = wire.index("if (q && _PL_SPOTIFY_ITEM_IN_TEXT.test(q) && _plTabReachable()) { _playlistRouteLink(input); return; }")
    assert route < wire.index("searchTimer = setTimeout(() => doSearch(q), 400)"), (
        "the search box hands an album or track link to the tab's guidance before the debounce")
    form = sec[sec.index("form.addEventListener('submit'"):]
    form = form[:form.index("\n    });")]
    assert "if (!_plYouTubeLinkIn(text) && _PL_SPOTIFY_ITEM_IN_TEXT.test(text)) { _plApplyLinkGuide(card); return; }" in form, (
        "the Load field gives the same guidance")


def test_a_superseded_multi_playlist_upload_does_not_open_its_chooser():
    """An upload holding several playlists that lands after the person moved
    on (a newer upload or read, a picker change, the tab hidden) is announced
    with a toast, as late single-playlist results are; it never reopens the
    card with its chooser over what the person is doing now."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    fn = browse[browse.index("async function _plImportFile("):]
    fn = fn[:fn.index("\n  }\n")]
    chooser = fn.index("_plShowChooser(live, body.playlists)")
    guard = fn.rfind("if (!current || !_plTabReachable())", 0, chooser)
    assert guard != -1, "the chooser opens only for the current, reachable upload"
    assert "_plLateToast(" in fn[guard:chooser], "a late multi-playlist upload is announced, not opened"


def test_load_actions_are_ordered_by_one_intent_counter():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    assert "let _plIntent = 0;" in sec and "const _plReading = new Set();" in sec
    link = _pl_fn_body(sec, "async function _plLoadLink(link, card, fromField)")
    assert link.index("if (id && _plLoading.has(loadKey)) return;") < link.index("const intent = ++_plIntent;"), (
        "the bump comes after the same-link dedupe, so pasting one link twice does not make the first read stale")
    assert "const current = intent === _plIntent;" in link
    assert "_plLoadParsed(Object.assign(body.playlists[0], { intent }));" in link
    assert "_plReading.add(token)" in link and "_plReading.delete(token)" in link
    assert "b.disabled = _plReading.size > 0;" in link, "the Load field stays serial until no read is running"
    assert "if (field && field.value.trim() === link.trim()) field.value = '';" in link, (
        "a second link typed while the read ran stays in the field for one tap")
    upload = _pl_fn_body(sec, "async function _plImportFile(file, card)")
    assert upload.index("const intent = ++_plIntent;") < upload.index("fetch('/api/playlist/import'")
    assert "_plLoadParsed(Object.assign(body.playlists[0], { intent }));" in upload
    store = sec[sec.index("const _playlistStore = {"):]
    store = store[:store.index("\n  };\n")]
    set_shown = store[store.index("setShown(key) {"):]
    assert set_shown.index("_plIntent++;") < set_shown.index("this._pin(key);"), "a picker change overtakes running loads"
    assert "_plIntent++;" in _pl_fn_body(sec, "function _plRemove(key, via)")
    assert "_plIntent++;" in _pl_fn_body(sec, "function _plPickChoice(i)")
    parsed = _pl_fn_body(sec, "function _plLoadParsed(p)")
    late = parsed.index("const late = p.intent != null && p.intent !== _plIntent;")
    assert late < parsed.index("_playlistStore.setShown(key);")
    assert "_plLateToast(`Loaded “${p.name}”`, { action: { label: 'Show', onAction:" in parsed, (
        "a stale result is stored and offered with Show instead of taking over")
    assert "if (_plTabReachable()) _plToast(text, opts);" in _pl_fn_body(sec, "function _plLateToast(text, opts)"), (
        "no late toast while the host has the tab hidden")
    card = _pl_fn_body(sec, "function _plIntakeCard(open)")
    assert "if (_plReading.size) {" in card and "_PL_YT_READING" in card, (
        "Reading… is painted from the reads still running, so a rebuilt card keeps it")
    assert "msg.textContent === _PL_YT_READING" in _pl_fn_body(sec, "function _plIdleMsg(msg)") and "!_plReading.size" in _pl_fn_body(sec, "function _plIdleMsg(msg)")


def test_storage_writes_report_success_and_damaged_records_are_skipped():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    lsw = _pl_fn_body(sec, "function _lsWrite(key, list)")
    assert "return true;" in lsw and "return false;" in lsw, "_lsWrite says whether it wrote"
    store = sec[sec.index("const _playlistStore = {"):]
    store = store[:store.index("\n  };\n")]
    save = store[store.index("save(name, entries, truncated, youtubeId) {"):]
    save = save[:save.index("\n    },")]
    assert "localStorage.removeItem(_PL_MATCH_KEY)" in save and save.count("this._write(list.slice(0, _PL_CAP))") == 2, (
        "a full store drops the match cache and retries the write once")
    assert "evicted: ok ? list.slice(_PL_CAP) : []" in save, "eviction is reported only for a write that happened"
    assert "load() { return _lsList(_PL_KEY).filter(p => this._ok(p)); }" in store
    ok = store[store.index("_ok(p) {"):]
    ok = ok[:ok.index("\n    },")]
    assert "Array.isArray(p.entries)" in ok and "typeof p.key === 'string'" in ok and "typeof p.name === 'string'" in ok
    parsed = _pl_fn_body(sec, "function _plLoadParsed(p)")
    assert "if (!saved.ok) { _plNotKept(p.name, late); return null; }" in parsed
    kept = _pl_fn_body(sec, "function _plNotKept(name, late)")
    assert "Couldn’t keep" in kept and "card.hidden = false;" in kept, (
        "the person is told the playlist could not be kept and the card stays open")


def test_the_shown_playlist_is_per_tab_and_other_tabs_refresh_the_picker():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    store = sec[sec.index("const _playlistStore = {"):]
    store = store[:store.index("\n  };\n")]
    shown = store[store.index("shown() {"):]
    shown = shown[:shown.index("\n    },")]
    assert "sessionStorage.getItem(_PL_SHOWN_KEY)" in shown and "localStorage.getItem(_PL_SHOWN_KEY)" in shown, (
        "the shown key is per browser tab, seeded from the device's last shown playlist")
    assert "sessionStorage.setItem(_PL_SHOWN_KEY, key)" in store
    resolve = store[store.index("resolve() {"):]
    assert "if (shownKey) this._pin(shownKey);" in resolve, (
        "a fallback choice is pinned, so another tab's load does not move this tab's picker")
    listener = _pl_fn_body(sec, "function _plOnStorage(e)")
    assert "e.key !== _PL_KEY" in listener and "_plRefreshPicker();" in listener and "renderPlaylistTab();" in listener
    mount = BROWSE_JS.read_text(encoding="utf-8")
    mount = mount[mount.index("function mountBrowser("):]
    assert "window.addEventListener('storage', _plOnStorage);" in mount, (
        "wired at mount, not at module load, so the node harness can load the module")


def test_failures_blame_the_jukebox_unless_the_server_names_the_cause():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    detail = _pl_fn_body(sec, "function _plDetail(body)")
    assert "typeof d.category === 'string'" in detail, "only a body with our own category names the cause"
    assert "const _PL_JUKEBOX_LINK = 'The jukebox had a problem reading that link. Try again in a minute.';" in sec
    assert "const _PL_JUKEBOX_FILE = 'The jukebox had a problem reading that file. Try again in a minute.';" in sec
    link = _pl_fn_body(sec, "async function _plLoadLink(link, card, fromField)")
    assert "(status === 0 ? _PL_NO_REACH : _PL_JUKEBOX_LINK)" in link, (
        "a proxy 502 or a server error is the jukebox's problem, never YouTube's")
    assert "could not be reached" not in link
    upload = _pl_fn_body(sec, "async function _plImportFile(file, card)")
    assert "(status === 0 ? _PL_NO_REACH : _PL_JUKEBOX_FILE)" in upload
    assert "if (how && status === 400 && d) how.open = true;" in upload, (
        "only the parser's own refusal blames the file and opens the export steps")
    for body in (link, upload):
        assert "d.category === 'playlist_hidden') { _plAnnounceTabOff(d.message); _plHiddenByServer(); return; }" in body


def test_chooser_stays_open_marks_loaded_entries_and_uses_the_option_row_look():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    card = _pl_fn_body(sec, "function _plIntakeCard(open)")
    assert 'accept=".csv,.json,.zip,text/csv,application/json,application/zip"' in card, "zip exports can be picked"
    assert "card.hidden = !(open || _plChooser);" in card and "if (_plChooser) _plPaintChooser(card);" in card, (
        "a render rebuilds the card; an open chooser comes back and holds the card open")
    assert 'class="pl-link-input jp-field"' in card and 'class="pl-file-btn jp-action-wide"' in card
    paint = _pl_fn_body(sec, "function _plPaintChooser(card, focusIndex)")
    assert "p.key === s.key && p.loaded_at === s.loaded_at" in paint, (
        "marks are recomputed from the store, so a pick that evicted an earlier pick clears its mark")
    assert "cancel.className = 'pl-cancel jp-pill';" in paint and "'<div class=\"pl-choices\"></div>'" in paint
    assert "e.key === 'Escape'" in paint and "_plClearChooser()" in paint
    pick = _pl_fn_body(sec, "function _plPickChoice(i)")
    assert "if (stillThere) { _playlistStore.setShown(s.key); renderPlaylistTab(); }" in pick, (
        "picking an entry already loaded only shows it")
    assert "if (saved) ch.picked.set(i, { key: saved.key, loaded_at: saved.loaded_at });" in pick, (
        "a pick that fails to store marks nothing and changes no view")
    clear = _pl_fn_body(sec, "function _plClearChooser()")
    assert "_plChooser = null;" in clear
    upload = _pl_fn_body(sec, "async function _plImportFile(file, card)")
    assert upload.index("_plClearChooser();") < upload.index("fetch('/api/playlist/import'"), "a new upload clears the chooser"
    rail = RAIL_CSS.read_text(encoding="utf-8")
    choice = re.search(r"\.pl-choice\s*\{([^}]*)\}", rail).group(1)
    assert "min-height: 44px" in choice and "font: inherit" in choice, "rows take the option row's height and the page font"
    choices = re.search(r"\.pl-choices\s*\{([^}]*)\}", rail).group(1)
    assert "max-height" in choices and "overflow-y: auto" in choices, "the list scrolls inside a bounded height"
    assert not re.search(r"\.pl-cancel\s*\{[^}]*background: none", rail), "Cancel is the standard pill"


def test_playlist_toasts_share_one_slot_and_an_undo_fires_once():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    toast = _pl_fn_body(sec, "function _plToast(text, opts)")
    assert "o.undo ? { label: 'Undo', onAction: o.undo } : o.action" in toast
    once = _pl_fn_body(sec, "function _plOnce(action)")
    assert "if (fired) return;" in once and "fired = true;" in once, "Undo fires once, even on a double tap"
    assert "queueMicrotask(_plFlushToasts)" in toast, "messages that arrive together are combined into one toast"
    flush = _pl_fn_body(sec, "function _plFlushToasts()")
    assert "if (_plSlotBusy()) { _plWatchSlot(); return; }" in flush and ".join(' \\u00b7 ')" in flush
    watch = _pl_fn_body(sec, "function _plWatchSlot()")
    assert "new MutationObserver(" in watch and "attributeFilter: ['class']" in watch, (
        "a waiting message shows when the live Undo (or a page toast that replaced it) goes")
    assert "One action toast for the module (neither page has one)" not in sec, "the old module-toast comment is gone"


def test_spotify_guidance_names_spotify_and_only_spotify_opens_the_export_steps():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    assert ("const _PL_GUIDE = 'That looks like a Spotify link. Jukeplox can\\u2019t read Spotify links \\u2014 '\n"
            "    + 'upload an export of the playlist instead.';") in sec, (
        "Jukeplox now reads YouTube links, so the Spotify sentence must say which links it can't read")
    form = sec[sec.index("form.addEventListener('submit'"):]
    form = form[:form.index("\n    });")]
    assert "!_plYouTubeLinkIn(text) && _PL_URL_IN_TEXT.test(text)" in form and "_plApplyLinkGuide(card)" in form, (
        "a Spotify link pasted into the YouTube field gets the export guidance, not a not-a-playlist error")
    guide = sec[sec.index("function _plApplyLinkGuide(card, message)"):]
    guide = guide[:guide.index("\n  }\n")]
    assert "message || _PL_GUIDE" in guide and "if (how && !message) how.open = true;" in guide


def test_paste_field_is_shown_only_with_a_key_and_uses_the_page_controls():
    sec = _playlist_section(BROWSE_JS.read_text(encoding="utf-8"))
    card = sec[sec.index("function _plIntakeCard(open)"):]
    card = card[:card.index("\n  }\n")]
    assert "'<div class=\"pl-intake-title\">Load a playlist</div>'" in card
    assert "'<form class=\"pl-link\"' + (_config.youtubeLinks ? '' : ' hidden') + '>'" in card
    assert 'for="pl-link-input"' in card, "the paste field has a visible label"
    assert 'class="pl-link-load jp-pill"' in card, "Load is the page's pill, not a new button recipe"
    flag = sec[sec.index("function _plApplyLinkFlag()"):]
    flag = flag[:flag.index("\n  }\n")]
    assert "form.hidden = !_config.youtubeLinks" in flag


def test_shared_js_passes_the_youtube_flag_and_the_module_guards_it():
    shared = (ROOT / "static" / "shared.js").read_text(encoding="utf-8")
    assert "defaults.guest_radio_control, defaults.guest_bulk_add, defaults.youtube_links);" in shared
    assert "if (typeof data.youtube_links === 'boolean')" in shared
    browse = BROWSE_JS.read_text(encoding="utf-8")
    assert ("setGuestVisibility: (ratingsVisible, tagsVisible, facets, guestRadioControl, "
            "guestBulkAdd, youtubeLinks) =>") in browse
    assert "if (typeof youtubeLinks === 'boolean') {" in browse, (
        "an older caller that omits the flag must not clobber it")


def test_admin_youtube_key_row_saves_with_save_settings_and_is_never_hydrated_with_the_key():
    """The key row is a normal deferred Settings row: typing a key marks it
    NEEDS SAVE and UNSAVED, Save Settings or the unsaved-changes bar saves it,
    there is no separate Save key button, and Clear stays. The key still goes
    to its own route, checked with Google, and never enters the batched body."""
    tpl = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'data-save-mode="own"' not in tpl, "the key row has no own-save mode"
    assert "btn-save-youtube-key" not in tpl, "the separate Save key button is gone"
    row = tpl[tpl.index('<div class="panel-row" id="youtube-key-row">'):]
    row = row[:row.index("\n      </div>\n")]
    assert 'class="reject-detail"' in row and "#f87171" not in row, "errors use the page's reject-detail recipe"
    assert "youtube-key-saved" not in row, "a stored key shows as the placeholder plus Clear, not a bespoke span"
    assert 'class="btn btn-sm btn-secondary" id="btn-clear-youtube-key" hidden' in row, "Clear stays"
    assert "How do I get a key?" in row
    assert '<input id="youtube-key" type="password"' in row, "the key field is a password field"
    assert "YouTube Data API v3 enabled and no application restriction" in row
    assert 'class="field-note"' in row, "the help line is the page's .field-note"
    settings = tpl[tpl.index('id="guest-bulk-add-note"'):tpl.index('id="btn-save-settings"')]
    assert 'id="youtube-key-row"' in settings and settings.index('id="youtube-key-row"') < settings.index('id="facet-playlist"'), (
        "the key control sits with the Playlist rows, inside Settings, above Save Settings")
    app = ADMIN_APP.read_text(encoding="utf-8")
    assert "btn-save-youtube-key" not in app
    block = app[app.index("// YouTube key (Setup → Settings)"):]
    block = block[:block.index("\n})();\n")]
    assert "document.addEventListener('jp:settings-save', async () => {" in block, (
        "the key saves when Save Settings fires, not from a button of its own")
    assert "fetch('/admin/youtube-key', {\n        method: 'POST'" in block
    assert "fetch('/admin/youtube-key', { method: 'DELETE' })" in block
    for cat in ("key_restricted", "key_refused", "quota"):
        assert f"cat === '{cat}'" in block, f"the save branches on {cat}"
    assert "if (!key || busy) return;" in block, "an empty field or a running check sends nothing"
    assert "confirm('Clear the YouTube key?" in block, "Clear asks once with the page's confirm"
    save = app[app.index("document.getElementById('btn-save-settings').addEventListener('click'"):]
    save = save[:save.index("\n});\n")]
    assert "document.dispatchEvent(new CustomEvent('jp:settings-save'));" in save
    assert save.index("new CustomEvent('jp:settings-save')") < save.index("await api('POST', '/admin/settings', body)"), (
        "the key is sent whether or not the batched body is accepted")
    assert "youtube" not in save.replace("jp:settings-save", ""), "the key never enters the batched body"
    bar = app[app.index("if (e.target.closest('#pending-save')) {"):]
    bar = bar[:bar.index("} else if")]
    assert "document.getElementById('btn-save-settings')" in bar and "btn.click()" in bar, (
        "the unsaved-changes bar drives Save Settings, so it fires the same event")
    tag = app[app.index("function tagRows() {"):]
    tag = tag[:tag.index("\n  }\n")]
    assert "const deferred = row.id === 'youtube-key-row' || FIELDS.some(f => rowFor(f) === row);" in tag, (
        "the key row is tagged as a deferred row without joining the batched field registry")
    assert "tag.textContent = instant ? 'instant' : 'needs save';" in tag
    assert "own save" not in app and "saveMode === 'own'" not in app
    assert "if (ykInput.value.trim()) dirty.push(YOUTUBE_KEY);" in app, (
        "a typed but unsaved key counts in the unsaved-changes bar and the leave-Setup guard")
    assert "youtube_key" not in app[app.index("const FIELDS"):app.index("const GROUPS")], (
        "the key is not a batched settings field, so it never joins the batched body")
    hydrate = app[app.index("// YouTube key: only whether one is stored ever reaches the page."):]
    hydrate = hydrate[:hydrate.index("});") + 3]
    assert "s.youtube_key_set !== true" in hydrate and ".value" not in hydrate


def test_settings_controls_sit_beside_their_labels_and_the_toast_clears_the_gear():
    """2026-12-26 rig review at 1024 px: rows whose controls were wider than the
    space beside the label dropped the whole group under it, and the admin
    toast covered the appearance gear."""
    tpl = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert ("#settings .panel-row > label:first-child + .radio-group,\n"
            "    #settings .panel-row > label:first-child + .field-prose { flex: 1 1 18rem; min-width: 0; }") in tpl, (
        "every Settings control group after a leading label wraps inside the control column")
    assert "#youtube-key-row > .radio-group" not in tpl, "the key row's one-off rule is folded into the general one"
    phone = tpl[tpl.index("@media (max-width: 620px) {"):]
    phone = phone[:phone.index("\n    }\n")]
    assert ("#settings .panel-row > label:first-child,\n"
            "      #output .panel-row > label:first-child { flex: 1 1 auto; }") in phone, (
        "on a phone the label still takes its own line, so the controls stack under it")
    assert ("@media (min-width: 960px) { body:has(#pview-jukebox.active) .toast "
            "{ bottom: calc(60px + env(safe-area-inset-bottom, 0px)); } }") in tpl, (
        "where the gear shows on wide screens, the toast sits above it")
    assert ("@media (max-width: 959px) { body:has(#pview-jukebox.active #search-view.active) .toast "
            "{ bottom: calc(60px + env(safe-area-inset-bottom, 0px)); } }") in tpl, (
        "and where it shows on narrow screens")


def test_rig_review_youtube_states_reuse_the_card_controls():
    """2026-12-25 rig review: a read says it is reading in the card's status
    line (as an upload does), a removed video says so instead of "Not in
    library", a field paste keeps focus in the field after an error, the host
    gets host wording, a re-read says Updated, and the picker never opens off
    the left edge."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    body = sec[sec.index("async function _plLoadLink(link, card, fromField)"):]
    body = body[:body.index("\n  }\n")]
    assert body.index("msg0.textContent = _PL_YT_READING;") < body.index("await _api('POST', '/api/playlist/youtube'")
    assert "const _PL_YT_READING = 'Reading the YouTube playlist\\u2026';" in sec
    assert "_PL_YT_ADMIN_MESSAGES[d.category]" in body and "_config.authMode === 'admin'" in body
    assert "retry.focus(); retry.select();" in body and "msg.focus();" in body
    row = sec[sec.index("function _playlistUnavailableRow(r)"):]
    row = row[:row.index("\n  }\n")]
    assert "Removed from YouTube" in row and "Made private on YouTube" in row and "Not in library" in row
    parsed = sec[sec.index("function _plLoadParsed(p)"):]
    parsed = parsed[:parsed.index("\n  }\n")]
    assert "if (replacing && youtubeId) _plToast(`Updated “${p.name}”`);" in parsed
    shared = (ROOT / "static" / "shared.js").read_text(encoding="utf-8")
    assert "if (pop.getBoundingClientRect().left < 8) {" in shared, (
        "a picker panel wider than the space beside its trigger is pinned 8px from the left edge")


def test_playlist_third_rig_review_held_link_focus_and_states():
    """Rig review 2026-12-27 (guest, host and visual-unity reviewers): a link
    typed while a read runs survives that read's re-render, a chooser pick does
    not scroll the list, the filter pill reports its state, nothing reads as a
    refusal after a finished Add all, the summary's programmatic focus shows no
    ring to a touch user, and hiding the tab says why."""
    browse = BROWSE_JS.read_text(encoding="utf-8")
    sec = _playlist_section(browse)
    # The held link lives in module state, because the success path re-renders
    # the card; the rebuilt card opens with it in the field.
    assert "let _plHeldLink = '';" in sec
    link = _pl_fn_body(sec, "async function _plLoadLink(link, card, fromField)")
    held = link.index("_plHeldLink = current && typed !== link.trim() ? typed : '';")
    assert held < link.index("_plLoadParsed(Object.assign(body.playlists[0], { intent }));"), (
        "the field is read before the render throws the card away")
    card = _pl_fn_body(sec, "function _plIntakeCard(open)")
    held = card[card.index("if (_plHeldLink) {"):]
    assert "field.value = _plHeldLink;" in held and "card.hidden = false;" in held and "_plHeldLink = '';" in held, (
        "the rebuilt field takes the held link, and the field owns it from then on")
    # A chooser pick refocuses its row without scrolling the list.
    chooser = _pl_fn_body(sec, "function _plPaintChooser(card, focusIndex)")
    pick = chooser[chooser.index("if (focusIndex != null) {"):]
    assert "f.focus({ preventScroll: true })" in pick
    # The filter pill is a toggle: pressed while rows are hidden.
    paint = _pl_fn_body(sec, "function _plPaintFilter()")
    assert "pill.setAttribute('aria-pressed', _plOnly ? 'true' : 'false');" in paint
    # The skip note shows only while something is left to add.
    bulk = _pl_fn_body(sec, "function _playlistRedecorateBulk()")
    assert "if (!_plAddAllBusy && pending.length > 0 && pending.length < listed.length) {" in bulk
    # Landscape phone: one compact header line; the cut line moves to the tooltip.
    body = _pl_fn_body(sec, "async function renderPlaylistTab()")
    assert "summary.title = cutEl ? cutEl.textContent : '';" in body
    assert "btn.title = note.textContent;" in bulk, "the skip note, hidden on a landscape phone, stays on the button"
    rail = RAIL_CSS.read_text(encoding="utf-8")
    land = re.search(r"@media \(orientation: landscape\) and \(max-height: 500px\)\s*\{(.*?)\n\}", rail, re.S).group(1)
    assert ".pl-sticky:not([hidden]) { display: flex; flex-wrap: nowrap; align-items: center; }" in land
    assert ".pl-sticky .pl-summary .pl-cut { display: none; }" in land
    assert "text-overflow: ellipsis" in land and "min-height" in land
    assert not re.search(r"\.jp-pill[^{]*\{[^}]*height", land), "the shared 40px targets are left as they are"
    # Programmatic focus on the summary shows no ring; a keyboard user keeps one.
    assert ".pl-summary:focus:not(:focus-visible) { outline: none; }" in rail
    # The host turning the tab off is explained once, in the server's words.
    server = (ROOT / "app/api/playlist.py").read_text(encoding="utf-8")
    words = re.search(r'HIDDEN_MESSAGE = "([^"]+)"', server).group(1)
    assert f"const _PL_TAB_OFF = '{words}';" in sec
    hidden = _pl_fn_body(browse, "function _plOnTabHidden()")
    assert "_plHeldLink = '';" in hidden
    assert "_plRendered && tab && tab.classList.contains('active')" in hidden and "_plAnnounceTabOff()" in hidden, (
        "only a guest on the Playlist tab is told, never on the first page load")
    announce = _pl_fn_body(browse, "function _plAnnounceTabOff(text)")
    assert "_plToast(text || _PL_TAB_OFF, { urgent: true });" in announce and "_plOffAnnounced = true;" in announce
    refusal = "if (status === 403 && d && d.category === 'playlist_hidden') { _plAnnounceTabOff(d.message); _plHiddenByServer(); return; }"
    assert sec.count(refusal) == 2, "a stale page's refused read and upload both say why"
    vis = _pl_fn_body(browse, "function _applyTabVisibility()")
    assert "if (facet === 'playlist') _plOffAnnounced = false;" in vis, "the tab coming back re-arms the message"


# ── album release-type sections (release-types plan U4) ──────────────────────

def test_release_type_sections_order_labels_and_fallback_node_vm():
    """Artist pages and search's Albums section group releases in one order with
    one set of labels; a missing type is an Album and empty sections are absent."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH; release-type sections covered only structurally")
    src_path = ROOT / "static/browse/index.js"
    kinds = ["remix", "live", None, "single", "ep", "album", "spoken_word", "dj_mix",
             "appears_on", "soundtrack", "mixtape", "demo", "compilation"]
    harness = (
        "const fs=require('fs'),vm=require('vm');"
        f"const src=fs.readFileSync({json.dumps(str(src_path))},'utf8');"
        "const ctx={window:{}};vm.createContext(ctx);vm.runInContext(src,ctx);"
        "const f=ctx.window.__jpReleaseSections;"
        "if(typeof f!=='function'){console.error('no __jpReleaseSections hook');process.exit(2);}"
        "const kinds=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(f(kinds.map(k=>({subtype:k})))));"
    )
    result = subprocess.run([node, "-e", harness, json.dumps(kinds)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    got = json.loads(result.stdout)
    assert [label for _, label, _ in got] == [
        "Albums", "EPs", "Singles", "Live", "Remix", "Compilations", "Soundtracks",
        "DJ Mixes", "Mixtapes", "Demos", "Spoken Word", "Appears On"]
    assert dict((k, n) for k, _, n in got)["album"] == 2   # None reads as an album


# ── Optional admin password: Setup row and login page copy ────────────────────

LOGIN_TEMPLATE = ROOT / "app/templates/admin/login.html"


def test_login_setup_form_has_no_minimum_length_or_no_reset_copy():
    html = LOGIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'minlength="12"' not in html
    assert "12 characters" not in html and "12+" not in html
    assert "no reset" not in html


def test_setup_has_the_admin_password_toggle_and_reset_row():
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert 'id="admin-password-enabled"' in html
    toggle_row = html[html.index('id="admin-password-enabled"'):]
    toggle_row = toggle_row[:toggle_row.index("</div>")]
    assert 'class="field-note"' in toggle_row, "the turn-off risk note sits beside the toggle"
    settings = html[html.index('<section id="settings">'):]
    settings = settings[:settings.index("</section>")]
    assert settings.count('autocomplete="new-password"') == 2
    # Hidden, never removed: app.js binds the Sign out link unconditionally.
    assert 'id="logout-link"' in html
