"""The Bandcamp discovery provider (KAMP-647).

Owns exactly three things: the fetch loop, the one place that talks to the
network, and capability reporting. Parsing lives in
:mod:`kamp_daemon.discovery_bandcamp_parsers`, seed selection in
:mod:`kamp_daemon.discovery_criteria`, and neither of those knows the network
exists.

That split is the point. Rate limiting, budget accounting, dead-seed handling and
the custom-domain skip all live in :meth:`BandcampDiscoverySource._fetch`, so a
criterion cannot forget one of them — a criterion asks for a document and gets a
document or nothing.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from kamp_core.proxy_hosts import FETCHABLE_HOSTS, host_allowed

from .bandcamp_ratelimit import BandcampGovernor, get_governor
from .discovery import (
    ALBUM_PAGE,
    PREVIEW,
    SAVE_REMOTE,
    Candidate,
    DiscoverySource,
    PreviewStream,
    RequestBudget,
    SeedProfile,
)
from .discovery_bandcamp_parsers import (
    ParseResult,
    parse_also_like,
    parse_band_id,
    parse_collect_ok,
    parse_crumbs,
    parse_discography,
    parse_discover_results,
    parse_fresh_crumb,
    parse_is_wishlisted,
    release_year,
    tag_slug,
)
from .discovery_criteria import (
    OLD_ALBUM_YEARS,
    REGISTRY,
    SURFACE_ALBUM_RECS,
    SURFACE_DISCOGRAPHY,
    SURFACE_DISCOVER,
    Criterion,
    Seed,
    criteria_for,
    seed_dimension,
)

if TYPE_CHECKING:  # pragma: no cover - types only
    from collections.abc import Callable, MutableMapping

    from .bandcamp import AlbumTrack, _AnySession

logger = logging.getLogger(__name__)

DISCOVER_API_URL = "https://bandcamp.com/api/discover/1/discover_web"

# The wishlist write pair. Both live on bandcamp.com itself rather than on the
# album's own host, so a Bandcamp Pro custom domain is no obstacle to the POST --
# only to the album-page GET that supplies the crumb and band_id.
COLLECT_URL = "https://bandcamp.com/collect_item_cb"
UNCOLLECT_URL = "https://bandcamp.com/uncollect_item_cb"

#: How many seeds a criterion may read from in a single crate, by default
#: (KAMP-665). `_SEEDS_FOR` below overrides it per criterion.
#:
#: Two, not "until the budget is spent". The allowance is per endpoint class and
#: three criteria share DISCOVER_API's six, so an uncapped criterion would take
#: the lot and starve the others — narrow in a different way. Two also keeps a
#: build near the 3-6 requests crate_budget() was calibrated against, which
#: matters because these endpoints are the thing that rate-limits hardest and a
#: 429 here cascades account-wide (KAMP-639).
_SEEDS_PER_CRITERION = 2

#: Criteria allowed more than the default, and why (KAMP-689).
#:
#: `also_like` reads four album pages rather than two. SEED_CAP is now 1, so a
#: criterion's card count IS its seed count — and KAMP-683's agreed target of four
#: also-like records a crate therefore needs four seeds. The cards come from four
#: different albums instead of two, which is what the weight was meant to buy.
#:
#: It costs two more ALBUM_PAGE requests, and the class is funded at 8: four here
#: plus two for purchase_anniversary plus about two for KAMP-670's playability
#: checks is exactly eight. No headroom, deliberately spent — the check degrades
#: to unverified when the budget runs out rather than overrunning it.
_SEEDS_FOR: dict[str, int] = {"also_like": 4}

#: Gather workers, which is one per endpoint class and deliberately not more
#: (KAMP-698). There are three classes; a fourth worker would have nothing to do
#: but queue on a class's own spacing, and workers *within* a class would break
#: the partition that keeps `used`, the rotation offsets and the budget correct
#: without a lock between them.
_GATHER_WORKERS = 3


#: How many cards one criterion may contribute to a crate (KAMP-683).
#:
#: Module-level rather than inline in the property so a test can assert the crate
#: SHAPE against what the source really declares. Every builder test uses a fake
#: whose caps are the ABC's empty default, so without this the suite cannot see
#: this policy at all. See `criterion_caps` for what the numbers mean.
CRITERION_CAPS: dict[str, int] = {
    "best_seller": 1,
    "genre_top": 1,
    "older_than_ten": 1,
}


def _seeds_allowed(criterion: Criterion) -> int:
    """How many seeds *criterion* may read in one crate.

    Never more than it can place (KAMP-698). SEED_CAP is 1, so a criterion's card
    cap IS its seed ceiling — and `genre_top` and `older_than_ten` were each
    reading two seeds against a cap of one. That second request was pure cost:
    the backfill pass drops caps and can take a second card from the first seed's
    remaining twenty-odd items, so the extra fetch bought a card the crate could
    already have had, on the class that rate-limits hardest.

    Derived from the cap rather than restated as a third list. There are already
    two of these to keep in agreement, and the symptom of a third disagreeing —
    a criterion quietly unable to fill its own cap — is invisible in any one
    crate.

    The cap is a ceiling, never a floor: an uncapped criterion keeps its full
    allowance, which is what lets `also_like` read four.
    """
    allowed = _SEEDS_FOR.get(criterion.key, _SEEDS_PER_CRITERION)
    cap = CRITERION_CAPS.get(criterion.key)
    return allowed if cap is None else min(allowed, cap)


#: Turns per round of the deal, for criteria worth more of a crate (KAMP-683).
#: Module-level for the same reason as the caps: the builder suite's fake source
#: inherits the ABC default, so a test has to read the real thing.
CRITERION_WEIGHTS: dict[str, int] = {"also_like": 4}

#: Which surface each criterion reads, so `confirm_playable` can tell the ones
#: whose gather already settled playability from the ones it could not (KAMP-670).
#: Derived from the registry rather than restated, so a new criterion cannot
#: quietly default to "already checked".
_CRITERION_SURFACE: dict[str, str] = {c.key: c.surface for c in REGISTRY}


def _sub(state: "MutableMapping[str, Any]", key: str) -> dict[str, Any]:
    """The ``key`` sub-dict of the rotation state, created and attached if absent.

    The blob is round-tripped through JSON in the settings row, so a value that
    arrives as the wrong type (hand-edited, or written by an older build) is
    replaced rather than raising — rotation state is a hint, and losing it costs
    one crate's variety, while a crash here costs the crate.
    """
    value = state.get(key)
    if not isinstance(value, dict):
        value = {}
        state[key] = value
    return value


def _is_fetchable(url: str) -> bool:
    """True if discovery may fetch *url*.

    A Bandcamp Pro custom domain matches nothing in FETCHABLE_HOSTS, so a
    candidate pointing at one is unfetchable in every packaged build (~1% of a
    real collection) and is skipped rather than attempted.
    """
    return host_allowed(url, FETCHABLE_HOSTS)


def _preview_unavailable(reason: str, url: str) -> None:
    """Record why a preview could not be produced, in one greppable shape.

    "No preview for this one." has five distinct causes and they used to be five
    differently-worded lines at three different levels — the one that matters
    most, an album whose page carries no stream at all, was the quietest of them
    at INFO. So when a user reported the failure there was no way to tell which
    had happened, and there still would not be next time (KAMP-670).

    One prefix to grep for, one reason word to tell them apart, and all of them
    at WARNING, because every one of them is a card the user cannot play. The
    reasons are: ``host_blocked``, ``fetch_failed``, ``http_<status>``,
    ``no_tralbum``, ``no_streams``.
    """
    logger.warning("discovery: preview unavailable (%s) for %s", reason, url)


class RateLimitedError(RuntimeError):
    """Raised internally when the origin rate-limits us mid-gather.

    ``retry_after`` is the seconds left on the governor's cooldown for the
    class that refused us, or 0 when unknown. The wishlist album page shows it
    as a countdown rather than letting the user hammer the endpoint.
    """

    def __init__(self, message: str = "", *, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TracklistUnavailable(RuntimeError):
    """An album page could not give a track list, for a machine ``reason``.

    Reasons: ``host_blocked``, ``fetch_failed``, ``http_<status>``,
    ``no_tralbum`` -- the same words ``_preview_unavailable`` logs.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BandcampDiscoverySource(DiscoverySource):
    """Turns a taste profile into Bandcamp candidates."""

    provider_id = "bandcamp"

    def __init__(
        self,
        session: "_AnySession",
        *,
        governor: BandcampGovernor | None = None,
        now: Any = None,
    ) -> None:
        # Session arrives by constructor injection: gather(profile, budget) offers
        # no route to one, and capabilities depend on being logged in.
        self._session = session
        self._governor = governor or get_governor()
        self._now = now

    @property
    def capabilities(self) -> frozenset[str]:
        """Preview and the wishlist write, both of which need a session.

        ``SAVE_REMOTE`` covers add *and* remove: Bandcamp serves both from one
        crumb mechanism, so a source that can do one can do the other.

        It was withheld until KAMP-653 on the belief that the write needed a
        form-encoded POST the Electron relay could not express. The relay carries
        one fine — the earlier verdict was measured against a spike helper with no
        form path at all — so it is now available on every platform.
        """
        return frozenset({PREVIEW, SAVE_REMOTE})

    @property
    def criterion_caps(self) -> dict[str, int]:
        """One apiece from the criteria that know only a tag about you (KAMP-683).

        ``best_seller`` carries no personal claim at all, and the brand guardrails
        forbid letting un-personalised content dominate a crate that presents
        itself as dug for you. ``genre_top`` and ``older_than_ten`` make a weaker
        version of the same claim: their seed is a genre, so the clerk line can
        say what is on your shelves but never which record sent us here.

        Measured, that half was winning. Over ten crates on a real library the
        three of them averaged 4.4 cards of ten, and the ticket's own complaint --
        too many "random" records -- is exactly that ratio. They are also the
        criteria a reader cannot tell apart: "Pulled at random from the
        Alternative racks" and "A hidden Alternative gem?" are the same card.

        A cap, deliberately, not a ban. The backfill overruns these rather than
        shipping a short crate (KAMP-661), so a thin gather still fills -- and
        ``older_than_ten`` keeps its place as the occasional oddity, which is the
        job it is actually good at.
        """
        # Copied, because the builder hands this to _deal and a shared mutable
        # default is the kind of thing that only bites once, in production.
        return dict(CRITERION_CAPS)

    @property
    def criterion_weights(self) -> dict[str, int]:
        """A double turn for the criterion that can actually name your record.

        ``also_like`` reads the recommendation block of an album the user played
        or favourited, so its clerk line is the most specific one the shop can
        write: "Filed next to DOGGOD, which you played recently." It was also the
        thinnest, at 1.3 cards a crate — round-robin over seven groups gives
        everyone the same one or two regardless of what they can claim.

        Four is measured, not picked. Averaged over sixty crates, the caps alone
        take it to 1.7 and the weights land it at 2.4, 3.2 and 4.0 — so four turns
        is what reaches four cards, which is the agreed target.

        Four is also its ceiling, and deliberately so rather than by luck:
        _SEEDS_PER_CRITERION x SEED_CAP = 2 x 2 = 4. A bigger weight buys nothing,
        because the KAMP-665 seed cap refuses the fifth card — which is the guard
        that matters, since the bug that ticket was filed about is three records
        off ONE album page, and no weight here can produce that.

        KAMP-689 lowered that ceiling to min(4, distinct artists across the two
        pages): one record per artist per crate, so a page whose recommendations
        cluster on one band gives fewer than two. A seven-rec block essentially
        always carries two or more, so four still lands in practice — but a
        label-curated or back-catalogue block genuinely can come up short, and
        that is the honest reason a crate sometimes shows three.
        """
        return dict(CRITERION_WEIGHTS)

    # ------------------------------------------------------------------
    # The only place that touches the network
    # ------------------------------------------------------------------

    def _fetch(
        self,
        endpoint_class: str,
        url: str,
        budget: RequestBudget,
        *,
        payload: Any = None,
    ) -> str | None:
        """Spend one request, or return None having spent nothing.

        Owns every policy a criterion would otherwise have to remember:
        the budget, the governor's spacing and cooldown, the custom-domain skip,
        and dead seeds. Returns the response body, or None when the request was
        skipped or failed in a way the caller should treat as "no document".

        Raises :class:`RateLimitedError` on a 429 so the whole gather stops rather
        than letting each remaining criterion discover the limit separately.
        """
        if not budget.allow(endpoint_class):
            logger.debug("discovery: %s budget exhausted", endpoint_class)
            return None

        if not _is_fetchable(url):
            # A Bandcamp Pro custom domain. The relay would 422 it, so skip
            # rather than burn a request proving that.
            logger.debug("discovery: skipping unfetchable host %s", url)
            return None

        if not self._governor.wait_turn(endpoint_class):
            # Shutting down. Do not issue the request.
            raise RateLimitedError("shutting down")

        budget.consume(endpoint_class)
        try:
            if payload is None:
                resp = self._session.get(url, timeout=30)
            else:
                resp = self._session.post(url, json=payload, timeout=30)
        except Exception as exc:  # noqa: BLE001 - one bad fetch is not a crate failure
            logger.warning("discovery: fetch failed for %s: %s", url, exc)
            return None

        # Status is read explicitly rather than via raise_for_status(): a relayed
        # response is a _ProxyResponse, and a 429 has to be distinguishable from a
        # 404 to avoid feeding a dead seed into the rate-limit ladder.
        status = resp.status_code
        if status == 429:
            self._governor.report_429(endpoint_class)
            raise RateLimitedError(f"429 from {url}")
        if status == 404:
            # A stored album_url can go dead; that is a skip, not an error.
            logger.debug("discovery: seed gone (404) %s", url)
            return None
        if status >= 400:
            logger.warning("discovery: HTTP %d from %s", status, url)
            return None

        self._governor.report_ok(endpoint_class)
        return resp.text

    # ------------------------------------------------------------------
    # Gather
    # ------------------------------------------------------------------

    def gather(
        self,
        profile: SeedProfile,
        budget: RequestBudget,
        state: "MutableMapping[str, Any] | None" = None,
        on_seed: "Callable[[str, dict[str, Any]], None] | None" = None,
        max_workers: int = _GATHER_WORKERS,
    ) -> list[Candidate]:
        """Collect candidates across the criteria that suit *profile*.

        Mirrors ``genre_sources.fetch_all_genres``: each criterion is best-effort
        and a broken one costs a card rather than the crate. Unlike that helper,
        this stops early on a 429 — letting the remaining criteria each rediscover
        the limit would turn one rate limit into several and log it repeatedly.

        *state* carries what this source learned last time: which seed each
        criterion stopped on, and how far into each discover query it has read
        (KAMP-661). It is mutated in place and the caller persists it. Passed in
        rather than read from a database because this class is provider code
        behind a provider-neutral ABC and has no business holding a LibraryIndex;
        a plain dict also makes rotation and pagination assertable in a test with
        no network and no storage.

        *on_seed* is called with ``(criterion_key, seed_data)`` immediately before
        each seed is fetched, and is how the 15-30 seconds of a dig get narrated
        (KAMP-693). This loop is the only thing that knows what a dig is actually
        DOING, and it knew it all along — the seeds have carried their own
        provenance since the first crate, because every pick has to explain
        itself. Reporting it costs nothing extra.

        One call per seed fetched, not per criterion: a criterion spans two seeds
        and each is its own request, so per-criterion would leave the line still
        for whole fetches. Skipped seeds are silent — announcing work that never
        happens would name a genre the crate is not digging through.

        With the classes overlapped it also interleaves between them, which is
        honest: three things really are being looked at. Throttle the line before
        re-serialising the gather if that ever reads as frantic.

        *max_workers* exists for tests, which need a serial baseline to compare
        against. 1 runs the classes in order, exactly as this did before KAMP-698.
        """
        out: list[Candidate] = []
        seen: set[str] = set()
        if state is None:
            # A caller that does not care about rotation gets one throwaway round,
            # which is exactly the old behaviour.
            state = {}

        # Albums the user already owns. The discover surface reports is_owned
        # itself, but album-page recommendations and the discography grid do not,
        # and the discography of a favourite artist is precisely where owned
        # records cluster — recommending someone their own collection is the
        # clerk who does not know his own shop. The profile already carries these
        # ids, so no database access is needed here.
        owned = set(profile.purchase_dates)

        # Seed dimensions already spoken for in THIS crate (KAMP-665): genre_top
        # and older_than_ten both read top_genres and both start at its head, so
        # without this one genre covers two criteria in the same crate. Per
        # gather, never persisted — it is about the shape of one crate, not about
        # what previous crates did (that is rotation's job, KAMP-661).
        #
        # Unsynchronised, and safe, because dimension kinds do not cross endpoint
        # classes: album dimensions arise only in ALBUM_PAGE criteria, genre only
        # in DISCOVER_API, artist only in ARTIST_PAGE. So the two criteria that
        # genuinely collide are both DISCOVER_API and still run in one worker, in
        # order, exactly as they did serially.
        # `test_no_seed_dimension_is_shared_across_endpoint_classes` fails loudly
        # if a future criterion breaks that, rather than leaving a crate to
        # quietly repeat a genre now and then.
        used: set[str] = set()

        # Created before any worker can race to build one. `_sub` is a
        # check-then-create on this shared dict, so two workers arriving together
        # would each make a fresh {} and one would clobber the other — losing a
        # whole class's rotation, which reads as a criterion that never varies
        # rather than as a bug.
        _sub(state, "seeds")
        _sub(state, "cursors")

        # A 429 is account-wide, not that class's problem (KAMP-639). Serially
        # this fell out of a bare `break`; concurrently it has to be said out
        # loud, or the other workers keep hammering an account that has already
        # been told to stop — turning one rate limit into three.
        stop = threading.Event()

        # Grouped by endpoint class, REGISTRY order preserved within each group.
        #
        # This is the whole change: _MIN_SPACING is keyed per class and wait_turn
        # reserves its slot under a lock, explicitly so two threads in one class
        # cannot both go — so the classes never needed to wait on each other. They
        # did it anyway, purely because this loop was one thread. Serially that is
        # 6x1.5 + 5x1.0 + 4x1.5 = 20s of enforced spacing; by class it is
        # max(9, 5, 6) = 9s, with per-request latency parallelising alongside.
        #
        # One worker PER CLASS, never per criterion: two workers inside one class
        # would just queue on that class's spacing, and every ordering property
        # that matters — `used`, the rotation offsets, the budget — holds because
        # a class is worked by exactly one thread.
        groups: dict[str, list[Criterion]] = {}
        for criterion in criteria_for(profile):
            groups.setdefault(criterion.endpoint_class, []).append(criterion)

        def _run_class(criteria: list[Criterion]) -> list[Candidate]:
            found: list[Candidate] = []
            for criterion in criteria:
                if stop.is_set():
                    break
                try:
                    found.extend(
                        self._run_criterion(
                            criterion,
                            profile,
                            budget,
                            owned,
                            state,
                            used=used,
                            on_seed=on_seed,
                            stop=stop,
                        )
                    )
                except RateLimitedError as exc:
                    logger.warning("discovery: stopping gather early — %s", exc)
                    stop.set()
                    break
                except Exception:  # noqa: BLE001 - one criterion cannot break the crate
                    logger.warning(
                        "discovery: criterion %s failed (best-effort)",
                        criterion.key,
                        exc_info=True,
                    )
                    continue
            return found

        if max_workers <= 1 or len(groups) <= 1:
            results = [_run_class(criteria) for criteria in groups.values()]
        else:
            with ThreadPoolExecutor(
                max_workers=min(max_workers, len(groups)),
                thread_name_prefix="crate-gather",
            ) as pool:
                futures = [
                    pool.submit(_run_class, criteria) for criteria in groups.values()
                ]
                # Collected in submission order, not completion order, so the
                # dedupe below keeps the same winner every time. A crate assembled
                # from whichever worker happened to finish first would differ run
                # to run for no reason the user could see.
                results = [future.result() for future in futures]

        for found in results:
            for candidate in found:
                # Dedupe within the gather: ~15% of recommendations recur across
                # seeds (KAMP-644). Crate-level variety and caps are KAMP-648's.
                if candidate.provider_item_id in seen:
                    continue
                seen.add(candidate.provider_item_id)
                out.append(candidate)
        return out

    def _run_criterion(
        self,
        criterion: Criterion,
        profile: SeedProfile,
        budget: RequestBudget,
        owned: set[str] | None = None,
        state: "MutableMapping[str, Any] | None" = None,
        used: set[str] | None = None,
        on_seed: "Callable[[str, dict[str, Any]], None] | None" = None,
        stop: "threading.Event | None" = None,
    ) -> list[Candidate]:
        """One criterion's worth of candidates, spread over a few seeds.

        Two things are being balanced, and they pull opposite ways.

        It used to stop at the FIRST productive seed, so a criterion never spread
        across its own seed list — which is how three of one crate's records came
        off a single album page (KAMP-665). Now it keeps going up to
        ``_SEEDS_PER_CRITERION``.

        But it must not simply run until the budget is gone. The allowance is
        per ENDPOINT CLASS and three criteria share DISCOVER_API's six requests,
        so an uncapped first criterion would spend the lot on its own seed list
        and starve the other two — trading one kind of narrowness for another.
        Two seeds is deliberately modest: these endpoints are the scarce resource
        (KAMP-637/639), and crate_budget()'s caps carry only about 2x margin over
        a measured build.

        *used* is the dimensions other criteria have already taken in this crate.
        A seed naming one of them is skipped without spending a request — that is
        what stops genre_top and older_than_ten both landing on Rock.

        The rotation offset DOES advance past a skipped seed, which looks wrong
        and is not. A dimension only enters *used* when the seed that claimed it
        actually produced records (see the `if got` below), so a skip always means
        "the crate already has records for this genre, from the other criterion".
        The genre was covered; this criterion simply was not the one to cover it.
        Parking the offset behind it instead would leave this criterion
        permanently a step behind whichever one happens to run first.
        """
        state = {} if state is None else state
        offsets = _sub(state, "seeds")
        used = set() if used is None else used

        seeds = list(criterion.seeds(profile))
        if not seeds:
            return []
        start = int(offsets.get(criterion.key, 0)) % len(seeds)

        found: list[Candidate] = []
        productive = 0
        # Where to resume next crate: advanced only over seeds actually TRIED, and
        # tracked as an absolute step so a run of skips does not shift it.
        consumed = 0
        for step in range(len(seeds)):
            if productive >= _seeds_allowed(criterion):
                break
            # Another class was rate-limited (KAMP-698). Checked per SEED rather
            # than only between criteria, so a 429 stops the other workers within
            # one request instead of letting each finish its criterion first —
            # which for also_like is four more album pages against an account
            # that has already been told to slow down.
            if stop is not None and stop.is_set():
                break
            seed = seeds[(start + step) % len(seeds)]
            if not budget.allow(criterion.endpoint_class):
                break

            dimension = seed_dimension(seed.seed_data)
            if dimension is not None and dimension in used:
                # Someone else is on this genre. Leave the offset behind it.
                continue

            consumed = step + 1
            # Announced here and nowhere else: past every skip, so the line only
            # ever names work that is actually about to happen, and BEFORE the
            # fetch, so it describes what is being done rather than what has just
            # finished — the last seed's line would otherwise never be seen.
            if on_seed is not None:
                try:
                    on_seed(criterion.key, seed.seed_data)
                except Exception:  # noqa: BLE001 - a status line cannot cost a crate
                    logger.warning(
                        "discovery: progress callback failed for %s",
                        criterion.key,
                        exc_info=True,
                    )
            got, dropped = self._run_seed(
                criterion, seed, budget, owned or set(), state
            )
            if got:
                found.extend(got)
                if dimension is not None:
                    used.add(dimension)
            # A seed filtered down to nothing is NOT an unproductive seed
            # (KAMP-670). `productive` decides whether to walk on and spend
            # another request, so without the `or dropped` the playability filter
            # would buy extra fetches on the class that rate-limits hardest, and
            # starve purchase_anniversary, which shares ALBUM_PAGE and runs last.
            # That would break this ticket's own "no increase in requests" rule.
            #
            # Deliberately narrow: the owned and unfetchable drops still make a
            # seed look unproductive, exactly as before. Walking on when
            # everything was owned is a real chance of finding something and is
            # not this change's business.
            if got or dropped:
                productive += 1

        # Advance past every seed TRIED, not just a productive one. Advancing only
        # on success looks right and is the trap: a seed at the head of the list
        # that yields nothing (a deleted album, an artist page with one release)
        # would be re-fetched at the head of every crate for the life of the
        # install, and the rotation would never begin.
        if consumed:
            offsets[criterion.key] = (start + consumed) % len(seeds)
        return found

    def _run_seed(
        self,
        criterion: Criterion,
        seed: Seed,
        budget: RequestBudget,
        owned: set[str],
        state: "MutableMapping[str, Any] | None" = None,
    ) -> tuple[list[Candidate], int]:
        """One seed's candidates, and how many it dropped for having no audio.

        The second half rides all the way up to ``_run_criterion`` so a seed whose
        yield was filtered is not mistaken for a seed that found nothing.
        """
        if criterion.surface == SURFACE_DISCOVER:
            return self._discover(criterion, seed, budget, owned, state)
        if criterion.surface == SURFACE_ALBUM_RECS:
            body = self._fetch(criterion.endpoint_class, str(seed.target), budget)
            if body is None:
                return [], 0
            result = parse_also_like(body)
            result.warn_if_drifted(criterion.surface, str(seed.target))
            return self._to_candidates(criterion, seed, result, owned)
        if criterion.surface == SURFACE_DISCOGRAPHY:
            body = self._fetch(criterion.endpoint_class, str(seed.target), budget)
            if body is None:
                return [], 0
            result = parse_discography(body, base_url=str(seed.target))
            result.warn_if_drifted(criterion.surface, str(seed.target))
            # The grid carries no artist name — every entry is the page's artist,
            # which the seed already knows.
            artist = str(seed.seed_data.get("artist", ""))
            for item in result.items:
                item.setdefault("artist", artist)
            return self._to_candidates(criterion, seed, result, owned)
        logger.warning("discovery: unknown surface %r", criterion.surface)
        return [], 0

    def _discover(
        self,
        criterion: Criterion,
        seed: Seed,
        budget: RequestBudget,
        owned: set[str],
        state: "MutableMapping[str, Any] | None" = None,
    ) -> tuple[list[Candidate], int]:
        params: dict[str, Any] = dict(seed.target)
        # Normalise here rather than in the criterion: the seed carries the display
        # genre so the clerk card can say "you've been deep in Indie Rock lately",
        # while the API needs "indie-rock".
        tag = tag_slug(params.get("tag") or "")
        slice_ = params.get("slice", "top")

        # Where this query got to last time (KAMP-661). Keyed on the query rather
        # than on the criterion, because two criteria can ask about the same tag
        # with different slices and each has its own place in the results.
        cursors = _sub({} if state is None else state, "cursors")
        cursor_key = f"{criterion.key}:{tag}:{slice_}"

        payload = {
            "category_id": 0,
            "tag_norm_names": [tag] if tag else [],
            "geoname_id": 0,
            "slice": slice_,
            "time_facet_id": None,
            "cursor": cursors.get(cursor_key),
            "size": params.get("size", 20),
            "include_result_types": ["a"],
            "followed_bands": False,
        }
        body = self._fetch(
            criterion.endpoint_class, DISCOVER_API_URL, budget, payload=payload
        )
        if body is None:
            return [], 0
        result = parse_discover_results(body)
        result.warn_if_drifted(criterion.surface, DISCOVER_API_URL)

        # Advance, or start the query over.
        #
        # The reset on an empty page is the important half. A cursor that has
        # walked off the end — or gone stale, since it is opaque and Bandcamp owes
        # us nothing about its lifetime — would otherwise pin this query on an
        # empty page for the rest of the install, silently. That is a worse
        # version of the bug this story exists to fix, so an empty page always
        # returns the query to the beginning rather than storing whatever came
        # back with it.
        cursors[cursor_key] = result.cursor if result.items else None

        # Bandcamp reports ownership on this surface, so let it do the exclusion.
        result.items = [
            item
            for item in result.items
            if not item.get("is_owned") and not item.get("is_wishlisted")
        ]
        if criterion.key == "older_than_ten":
            result.items = [item for item in result.items if self._is_old_enough(item)]
        return self._to_candidates(criterion, seed, result, owned)

    def _is_old_enough(self, item: dict[str, Any]) -> bool:
        year = release_year(item.get("release_date", ""))
        if year is None:
            return False
        now_year = _time.gmtime(self._now() if self._now else _time.time()).tm_year
        return now_year - year >= OLD_ALBUM_YEARS

    def _to_candidates(
        self,
        criterion: Criterion,
        seed: Seed,
        result: ParseResult,
        owned: set[str],
    ) -> tuple[list[Candidate], int]:
        """Usable candidates, and how many were dropped for having no audio.

        The count is returned rather than logged and forgotten because
        ``_run_criterion`` has to know: a seed judged unproductive walks to the
        next one and spends another request, so without this the new filter would
        quietly buy extra fetches on the endpoint class that rate-limits hardest
        (KAMP-670). It is also the number that answers "does this filter ever
        actually fire", which no sample so far has been able to.
        """
        out: list[Candidate] = []
        # A page where EVERY record reads as unplayable is drift, not twenty dead
        # records (KAMP-670). Measured, a definite negative is vanishingly rare --
        # 7/7, 20/20 and 48/48 across every sample ever taken -- so all of them at
        # once means we stopped understanding the format, and the honest response
        # is the one this module already uses for that: say so and keep the
        # records. Dropping them instead would empty the x4-weighted flagship
        # criterion silently, which is the exact failure ParseResult.drifted was
        # invented to prevent.
        verdicts = [item.get("has_preview") for item in result.items]
        blanket = bool(verdicts) and all(v is False for v in verdicts)
        if blanket:
            logger.warning(
                "discovery: every record on %s reads as unplayable — treating as"
                " parser drift and keeping them (%d records)",
                seed.target,
                len(verdicts),
            )
        dropped = 0
        for item in result.items:
            if item["provider_item_id"] in owned:
                # Recommending someone a record they already own is the clerk who
                # does not know his own shop. Only the discover surface reports
                # ownership itself; this covers the other two.
                continue
            url = item.get("item_url") or ""
            if not _is_fetchable(url):
                # Same reasoning as the fetch-side skip: a candidate we could
                # never fetch art or a preview for is not a usable card.
                continue
            if not blanket and item.get("has_preview") is False:
                # The surface said there is nothing to hear. `is False` and not a
                # falsy check: None means the surface said nothing, which is every
                # discography record and anything we failed to parse, and those
                # keep their place — the preview-time message stays the honest
                # answer for a record we genuinely do not know about.
                dropped += 1
                continue
            out.append(
                Candidate(
                    provider=self.provider_id,
                    provider_item_id=item["provider_item_id"],
                    item_url=url,
                    artist=item.get("artist", ""),
                    title=item.get("title", ""),
                    art_url=item.get("art_url"),
                    release_date=item.get("release_date", ""),
                    # Two spellings, one key: the album page calls it artist_id
                    # and the other two call it band_id, and all three were being
                    # dropped on the floor here (KAMP-689).
                    band_id=str(item.get("band_id") or item.get("artist_id") or ""),
                    criterion=criterion.key,
                    why=seed.why,
                    seed=dict(seed.seed_data),
                )
            )
        if dropped:
            logger.info(
                "discovery: dropped %d unplayable of %d from %s (%s)",
                dropped,
                len(result.items),
                seed.target,
                criterion.key,
            )
        return out, dropped

    def confirm_playable(
        self, candidate: Candidate, budget: RequestBudget
    ) -> bool | None:
        """Check a discography pick's album page, because nothing else can.

        Two of the seven criteria come off an artist's ``/music`` grid, and that
        grid says nothing about audio — not in ``data-audiourl``, which it does
        not carry, nor in ``data-client-items``, which holds only art_id, band_id,
        id, page_url, title and type. So the gather-time filter is blind to about
        2.8 records of every ten, and the first no_streams failure seen in the
        wild was one of them.

        Every other criterion returns None immediately and costs nothing: they
        were settled from the surface's own signal during the gather, and asking
        again would be paying twice for the same answer.

        **Only picks reach here.** The ticket forbids "an album-page fetch per
        candidate" and it is right — a gather holds tens of discography
        candidates. It holds about three that get placed, which is a different
        number, and the one this spends.

        Budget-bounded rather than best-effort-unbounded: `allow` says no and this
        returns None, so a crate degrades to today's behaviour instead of
        overrunning the class that rate-limits hardest. ALBUM_PAGE is funded at 8
        and a gather spends about 4.
        """
        if _CRITERION_SURFACE.get(candidate.criterion) != SURFACE_DISCOGRAPHY:
            return None
        if not budget.allow(ALBUM_PAGE):
            logger.info(
                "discovery: no budget left to confirm %s, placing it unchecked",
                candidate.item_url,
            )
            return None
        budget.consume(ALBUM_PAGE)
        try:
            # preview_tracks is the same question asked at play time, so there is
            # one definition of "playable" rather than two that can disagree. It
            # is unbudgeted by design; the allowance is spent above, by the caller
            # that can afford to be refused.
            return bool(self.preview_tracks(candidate))
        except RateLimitedError:
            # Never fail a pick on a rate limit. It says nothing about the record,
            # and dropping one here would quietly shrink the crate for a reason
            # the user would see as a short crate with no explanation.
            raise
        except Exception:  # noqa: BLE001 - a check that breaks must not lose a card
            logger.warning(
                "discovery: could not confirm %s, placing it unchecked",
                candidate.item_url,
                exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    def preview_tracks(self, candidate: Candidate) -> list[PreviewStream]:
        """Every playable track on the candidate's own album page.

        One request for the whole album, so stepping through tracks costs
        nothing further while the URLs are alive.

        **Does not wait on the governor**, unlike every other request this class
        makes. ``bandcamp_ratelimit`` documents itself as a non-playback tool for
        exactly this reason: ``wait_turn`` blocks until a 60/120/300s cooldown
        expires, and a listener who clicked play would get a hang with nothing on
        screen to explain it. The outcome is still reported, so a 429 earned here
        makes the *crate builder* back off -- the cost lands on the background
        work rather than on the click.
        """
        from .bandcamp import parse_tracklist, stream_url_expiry

        # item_url is remote data read back out of discovery_items, so it gets
        # the same host check the art proxy applies (KAMP-649). A Bandcamp Pro
        # custom domain also lands here, and is unfetchable in packaged builds.
        try:
            tralbum = self._fetch_tralbum(candidate.item_url, _is_fetchable)
        except TracklistUnavailable as exc:
            _preview_unavailable(exc.reason, candidate.item_url)
            return []

        # parse_tracklist is the one definition of a playable track (KAMP-808),
        # shared with the wishlist album page. A preview only wants the ones
        # with a stream; unreleased and not-streamable tracks are skipped.
        out = [
            PreviewStream(
                url=track.stream_url,
                track_num=track.track_num,
                title=track.title,
                duration=track.duration,
                expires_at=stream_url_expiry(track.stream_url),
            )
            for track in parse_tracklist(tralbum)
            if track.stream_url
        ]
        if not out:
            # The cause KAMP-670's gather-time filter is meant to pre-empt. If
            # this still appears after that shipped, the surface did not tell us
            # -- a discography pick, or a page whose recommendation block we could
            # not read -- and THAT is the interesting case.
            _preview_unavailable("no_streams", candidate.item_url)
        return out

    def _fetch_tralbum(
        self, url: str, url_allowed: Callable[[str], bool]
    ) -> dict[str, Any]:
        """Fetch *url* and return its ``data-tralbum`` blob.

        Shared by the Crate preview and the wishlist album page, so both read a
        page the same way. The host policy is the caller's: the preview admits
        only Bandcamp's hosts, the wishlist also admits the custom domains of
        walked wishlist rows (KAMP-813).

        Never waits on the governor (see :meth:`preview_tracks`); outcomes are
        reported so background work backs off. Raises ``RateLimitedError`` on a
        429, and ``TracklistUnavailable`` with a reason for anything else.
        """
        from .bandcamp import parse_tralbum

        if not url_allowed(url):
            raise TracklistUnavailable("host_blocked")
        try:
            resp = self._session.get(url, timeout=30)
        except Exception as exc:  # noqa: BLE001 - one page, not an error state
            raise TracklistUnavailable("fetch_failed") from exc

        status = resp.status_code
        if status == 429:
            retry_after = self._governor.report_429(ALBUM_PAGE)
            raise RateLimitedError(f"429 from {url}", retry_after=retry_after)
        if status != 200:
            raise TracklistUnavailable(f"http_{status}")
        self._governor.report_ok(ALBUM_PAGE)

        tralbum = parse_tralbum(resp.text)
        if not tralbum:
            raise TracklistUnavailable("no_tralbum")
        return tralbum

    def album_tracklist(
        self, url: str, *, url_allowed: Callable[[str], bool]
    ) -> "list[AlbumTrack]":
        """Every track on the album page at *url*, playable or not (KAMP-808).

        Unlike the preview, this **refuses during a cooldown** instead of
        fetching through it, the way the wishlist write does. A wishlist page
        open is a browse, not a play: nobody is waiting on audio, and fetching
        through a cooldown would either escalate the shared album_page ladder
        (another 429) or clear it under the background work that earned it (a
        200 resets the strikes). The caller shows ``retry_after`` instead.
        """
        from .bandcamp import parse_tracklist

        blocked = self._governor.blocked_for(ALBUM_PAGE)
        if blocked > 0:
            raise RateLimitedError("album_page is cooling down", retry_after=blocked)
        return parse_tracklist(self._fetch_tralbum(url, url_allowed))

    # ------------------------------------------------------------------
    # Wishlist write (KAMP-653)
    # ------------------------------------------------------------------

    def save_remote(self, candidate: Candidate) -> bool:
        """Put *candidate* in the fan's Bandcamp wishlist."""
        return self._collect(candidate, COLLECT_URL, "collect_item_cb", want=True)

    def unsave_remote(
        self,
        candidate: Candidate,
        *,
        item_type: str = "album",
        url_allowed: Callable[[str], bool] | None = None,
    ) -> bool:
        """Take *candidate* back out of the fan's Bandcamp wishlist.

        The keywords serve a removal from the Wishlist view (KAMP-811), whose
        rows include single tracks (``item_type='track'``) and walked custom
        domains. A crate item is always an album on a Bandcamp host, so the
        Crate keeps the defaults. *url_allowed* replaces the Bandcamp-only host
        rule, the way ``album_tracklist`` takes it: the host policy is the
        caller's (KAMP-808).
        """
        return self._collect(
            candidate,
            UNCOLLECT_URL,
            "uncollect_item_cb",
            want=False,
            item_type=item_type,
            url_allowed=url_allowed,
        )

    def _collect(
        self,
        candidate: Candidate,
        url: str,
        crumb_key: str,
        *,
        want: bool,
        item_type: str = "album",
        url_allowed: Callable[[str], bool] | None = None,
    ) -> bool:
        """One crumb-authenticated wishlist mutation. Add and remove differ only
        in the endpoint, the crumb key, and which end state counts as done.

        Two requests: a GET of the album's own page, then the POST. The GET is not
        overhead — it is the only source of all three things the POST needs. The
        crumb lives in a meta tag on it, ``band_id`` lives in its ``data-tralbum``
        blob, and ``fan_tralbum_data.is_wishlisted`` says whether the work is
        already done. There is no cheaper way to learn any of them.

        Raises :class:`RateLimitedError` if the album-page class is cooling down —
        a refusal the caller can explain, rather than a request that will 429.

        Deliberately does *not* re-check :attr:`capabilities`: this class only
        exists when a session does, so the check would be unreachable. The gate
        belongs at the route, which is handed whichever source is available and is
        the only place a provider without the capability can turn up.
        """
        from .bandcamp import _get_fan_info

        if not (url_allowed or _is_fetchable)(candidate.item_url):
            # Unreachable for anything the builder produced -- _to_candidates
            # drops custom-domain albums before they can enter a crate -- but
            # item_url is remote data read back out of the database, so it gets
            # the same check the art proxy and preview apply.
            logger.warning(
                "discovery: wishlist host not fetchable %s", candidate.item_url
            )
            return False

        # Checked, never waited on. Same rule as preview_tracks: this is a click,
        # and wait_turn would hang it for up to five minutes. Unlike preview it can
        # refuse outright, because there is no partial answer worth giving.
        if self._governor.blocked_for(ALBUM_PAGE) > 0:
            raise RateLimitedError("album pages are cooling down")

        page = self._album_page(candidate)
        if page is None:
            return False

        already = parse_is_wishlisted(page)
        if already is want:
            # Idempotent by contract, and free: the page we had to fetch anyway
            # already answered. Bandcamp agrees -- a repeat collect_item_cb returns
            # ok:true -- so this saves a request rather than changing the outcome.
            logger.info("discovery: %s already wishlisted=%s", candidate.title, want)
            return True

        crumbs = parse_crumbs(page)
        crumb = crumbs.get(crumb_key)
        if not crumb:
            # A logged-out page ships data-crumbs="{}". Since capabilities said we
            # had a session, this means the session is no longer good.
            logger.warning(
                "discovery: no %s crumb on %s (session expired?)",
                crumb_key,
                candidate.item_url,
            )
            return False

        band_id = parse_band_id(page)
        if not band_id:
            # Refuse rather than guess. selling_band_id is right there and wrong:
            # it returns ok:true and silently does nothing, so a fallback would
            # show a done-state for a record that never moved.
            logger.warning(
                "discovery: no band_id on %s — refusing to guess", candidate.item_url
            )
            return False

        try:
            fan_id, _ = _get_fan_info(self._session)
        except Exception:
            logger.warning("discovery: could not resolve fan_id for the wishlist write")
            raise

        form = {
            "fan_id": fan_id,
            "item_id": candidate.provider_item_id,
            # "album"/"track", not the discover API's "a"/"t" -- the same concept
            # is spelled differently on the two surfaces and the short form
            # earns a bare 400.
            "item_type": item_type,
            "band_id": band_id,
            "crumb": crumb,
        }
        ok, fresh = self._post_collect(url, form)
        if not ok and fresh:
            # Documented refresh path: a stale crumb comes back as HTTP 403 with a
            # replacement in the body, and Bandcamp's own Crumb.ajax retries on
            # exactly this. Once only -- a second failure is not a crumb problem.
            logger.info("discovery: crumb was stale, retrying with the fresh one")
            form["crumb"] = fresh
            ok, _ = self._post_collect(url, form)
        return ok

    def _album_page(self, candidate: Candidate) -> str | None:
        """GET the candidate's page, reporting the outcome to the governor."""
        try:
            resp = self._session.get(candidate.item_url, timeout=30)
        except Exception:  # noqa: BLE001
            logger.warning(
                "discovery: wishlist page fetch failed for %s", candidate.item_url
            )
            return None
        if resp.status_code == 429:
            self._governor.report_429(ALBUM_PAGE)
            raise RateLimitedError(f"429 from {candidate.item_url}")
        if resp.status_code != 200:
            logger.warning(
                "discovery: wishlist page HTTP %d from %s",
                resp.status_code,
                candidate.item_url,
            )
            return None
        self._governor.report_ok(ALBUM_PAGE)
        return str(resp.text)

    def _post_collect(self, url: str, form: dict[str, Any]) -> tuple[bool, str | None]:
        """POST one form-encoded mutation. Returns (succeeded, fresh crumb if any).

        Form-encoded, not JSON: the identical call with a JSON body answers HTTP
        200 carrying an InsistError about a missing crumb.

        Success comes from the parsed body and never from the status, because
        these endpoints answer 200 on failure. Note this is only trustworthy
        because band_id came off the album's own page -- with a wrong band_id the
        body says ok:true and nothing happens (see parse_band_id).
        """
        try:
            resp = self._session.post(
                url,
                data=form,
                # Origin, not Referer. Bandcamp insists on one of the two, and
                # Chromium blocks a manually-set Referer on net.request outright
                # (net::ERR_BLOCKED_BY_CLIENT), so a Referer here would work in dev
                # and fail in every packaged build.
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": "https://bandcamp.com",
                },
                timeout=30,
            )
        except Exception:  # noqa: BLE001
            logger.warning("discovery: wishlist POST to %s failed", url, exc_info=True)
            return False, None

        if resp.status_code == 429:
            self._governor.report_429(ALBUM_PAGE)
            raise RateLimitedError(f"429 from {url}")

        body = str(resp.text)
        if parse_collect_ok(body):
            self._governor.report_ok(ALBUM_PAGE)
            return True, None
        logger.warning(
            "discovery: wishlist POST rejected by %s — HTTP %d %.200r",
            url,
            resp.status_code,
            body,
        )
        return False, parse_fresh_crumb(body)
