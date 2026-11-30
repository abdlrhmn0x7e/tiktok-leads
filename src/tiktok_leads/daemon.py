from __future__ import annotations

import asyncio
import logging
import random
import time
import zlib
from dataclasses import dataclass
from datetime import date

import requests

from tiktok_leads.db import LeadRepository
from tiktok_leads.factory import build_source
from tiktok_leads.niches import (
    SEARCH_NICHE,
    hashtags_for_niche,
    is_harvestable_hashtag,
    search_terms_for_niche,
    trending_hashtags_for_niche,
    trending_found_via,
    trending_search_terms_for_niche,
)
from tiktok_leads.notifiers import Notifier
from tiktok_leads.runner import (
    EXHAUSTED_DAYS,
    is_exhausted,
    scrape_following,
    scrape_handles,
    scrape_hashtag,
    scrape_related,
    scrape_search,
)
from tiktok_leads.settings import Settings
from tiktok_leads.sources import TikTokApiSource
from tiktok_leads.sources.tiktokapi_source import TikTokBlockedError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkItem:
    kind: str  # "hashtag" | "search" | "recheck" | "following" | "related"
    niche: str
    value: str  # hashtag, search phrase, or handle (recheck / following / related seed)
    harvested: bool = False  # hashtag came from the harvesting flywheel
    trending: bool = False  # from TRENDING_HASHTAGS / TRENDING_SEARCH_TERMS

    @property
    def label(self) -> str:
        trend = "[trend]" if self.trending else ""
        if self.kind == "hashtag":
            return f"#{self.value}{'*' if self.harvested else ''}{trend}({self.niche})"
        if self.kind == "search":
            return f"search:{self.value!r}{trend}({self.niche})"
        if self.kind == "following":
            return f"following:@{self.value}({self.niche})"
        if self.kind == "related":
            return f"related:@{self.value}({self.niche})"
        return f"recheck:@{self.value}({self.niche})"


def _in_shard(kind: str, value: str, shard: tuple[int, int] | None) -> bool:
    if shard is None:
        return True
    shard_idx, shard_total = shard
    return (zlib.crc32(f"{kind}:{value.lower()}".encode()) % shard_total) == shard_idx


def _build_queue(
    settings: Settings,
    repository: LeadRepository,
    niches: list[str],
    *,
    only: str = "all",
    shard: tuple[int, int] | None = None,
    force_convex_search_terms: bool = False,
) -> list[WorkItem]:
    """Build a shuffled work queue for one sweep.

    `only` restricts the queue so dedicated processes can run in parallel:
      - "all": hashtags + searches + following + related + rechecks
      - "following": only following-list expansion
      - "hashtags": only hashtags (seed + harvested + trending) + rechecks
      - "discovery": everything except following (hashtags + searches + related + rechecks)
    `shard` (index, total) deterministically partitions work across parallel workers.
    """
    items: list[WorkItem] = []
    trending: list[WorkItem] = []
    seen: set[tuple[str, str, str]] = set()
    trending_sources = trending_found_via()
    skipped_hashtags = 0

    include_hashtags = only in ("all", "hashtags", "discovery")
    include_search = only in ("all", "discovery", "search")
    include_following = only in ("all", "following")
    include_related = only in ("all", "discovery")
    include_recheck = only in ("all", "hashtags", "discovery")
    run_niche_search = include_search and (only == "search" or settings.effective_discovery_search)

    def add(item: WorkItem) -> None:
        if not _in_shard(item.kind, item.value, shard):
            return
        key = (item.kind, item.niche, item.value.lower())
        if key not in seen:
            seen.add(key)
            items.append(item)

    for niche in niches:
        if include_hashtags:
            for tag in trending_hashtags_for_niche(niche):
                if not _in_shard("hashtag", tag, shard):
                    continue
                seen.add(("hashtag", niche, tag.lower()))
                trending.append(WorkItem("hashtag", niche, tag, trending=True))
        if run_niche_search:
            for term in trending_search_terms_for_niche(niche):
                if not _in_shard("search", term, shard):
                    continue
                seen.add(("search", niche, term.lower()))
                trending.append(WorkItem("search", niche, term, trending=True))
        if include_hashtags:
            for tag in hashtags_for_niche(niche):
                add(WorkItem("hashtag", niche, tag))
        if include_hashtags and settings.discovery_use_harvested_hashtags:
            # Prefer fresh tags outside the normal recrawl window; if all of
            # them are resting in exhausted, fall back to the shorter hashtag
            # exhaustion window so the daemon never starves with "no work".
            recrawl_windows = [settings.discovery_harvested_recrawl_after_days]
            if EXHAUSTED_DAYS["hashtag"] < settings.discovery_harvested_recrawl_after_days:
                recrawl_windows.append(EXHAUSTED_DAYS["hashtag"])
            picked: list[str] = []
            for window_days in recrawl_windows:
                due = [
                    tag
                    for tag in repository.due_hashtags(
                        niche=niche,
                        min_times_seen=settings.discovery_harvested_min_mentions,
                        not_scraped_within_days=window_days,
                    )
                    if f"#{tag.lower()}" not in trending_sources
                ]
                harvestable = [tag for tag in due if is_harvestable_hashtag(tag, niche)]
                if window_days == recrawl_windows[0]:
                    skipped_hashtags += len(due) - len(harvestable)
                # Filter out already-queued, other shards, AND exhausted tags
                # BEFORE slicing the per-sweep cap.
                candidates = [
                    tag
                    for tag in harvestable
                    if _in_shard("hashtag", tag, shard)
                    and ("hashtag", niche, tag.lower()) not in seen
                    and not is_exhausted(repository, "hashtag", tag)
                ]
                if candidates:
                    picked = candidates[: settings.discovery_harvested_hashtags_per_niche]
                    break
            for tag in picked:
                add(WorkItem("hashtag", niche, tag, harvested=True))
        if run_niche_search:
            for term in search_terms_for_niche(niche):
                add(WorkItem("search", niche, term))

    if include_hashtags:
        logger.info(
            "daemon: skipping %s harvested hashtag(s) that are off-niche or reviewer-rejected",
            skipped_hashtags,
        )

    if force_convex_search_terms or (only != "search" and include_search and settings.effective_discovery_search):
        for term, niche in fetch_search_terms(settings):
            add(WorkItem("search", niche, term))

    if include_following and settings.discovery_following_enabled:
        daemon_niches = {niche.lower(): niche for niche in niches}
        # A sweep can be one item long and repeat every few seconds, and a full seed read
        # costs Convex ~4 MB: ask at most every 10 min, and only for leads changed since.
        fetched_at = float(repository.get_meta(SEEDS_FETCHED_AT) or 0)
        now = time.time()
        if now - fetched_at >= SEEDS_FETCH_INTERVAL_SECONDS:
            seeds = fetch_following_seeds(
                settings, since_ms=int((fetched_at - SEEDS_FETCH_INTERVAL_SECONDS) * 1000)
            )
            if seeds is not None:
                repository.add_following_seeds(
                    (handle, daemon_niches[niche]) for handle, niche in seeds if niche in daemon_niches
                )
                repository.set_meta(SEEDS_FETCHED_AT, str(now))
        for niche in niches:
            for handle in repository.due_following_seeds(
                niche, limit=settings.discovery_following_seeds_per_sweep
            ):
                add(WorkItem("following", niche, handle))

    if include_related and settings.discovery_related_enabled:
        for niche in niches:
            for handle in repository.due_related_seeds(
                niche, limit=settings.discovery_related_seeds_per_sweep
            ):
                add(WorkItem("related", niche, handle))

    if include_recheck and settings.recheck_enabled:
        for handle, handle_niche in repository.handles_due_for_recheck(
            niches=niches,
            after_days=settings.recheck_after_days,
            limit=settings.recheck_handles_per_sweep,
        ):
            add(WorkItem("recheck", handle_niche, handle))

    exhausted = {
        item for item in [*items, *trending]
        if item.kind in EXHAUSTED_DAYS and is_exhausted(repository, item.kind, item.value)
    }
    logger.info(
        "daemon: skipping %s hashtag(s) and %s search(es) that found no new creators "
        "in their last crawl (rest %s and %s days)",
        sum(item.kind == "hashtag" for item in exhausted),
        sum(item.kind == "search" for item in exhausted),
        EXHAUSTED_DAYS["hashtag"],
        EXHAUSTED_DAYS["search"],
    )
    items = [item for item in items if item not in exhausted]
    trending = [item for item in trending if item not in exhausted]

    items.extend(_trending_slots(trending, general_count=len(items), share=settings.daemon_trending_share))
    random.shuffle(items)
    # Following and related-video graph expansion out-yield saturated hashtags,
    # so run them first (the queue pops from the end).
    items.sort(key=lambda item: 2 if item.kind == "following" else (1 if item.kind == "related" else 0))
    return items


def fetch_search_terms(settings: Settings) -> list[tuple[str, str]]:
    """(term, niche) pairs managed in leads-hub. A Convex outage must not
    stall the sweep, so failures log and yield none."""
    if not settings.convex_site_url or not settings.convex_ingest_api_key:
        return []
    try:
        response = requests.get(
            f"{settings.convex_site_url.rstrip('/')}/scraper/search-terms",
            headers={"Authorization": f"Bearer {settings.convex_ingest_api_key}"},
            timeout=20,
        )
        response.raise_for_status()
        return [
            (str(row["term"]), str(row.get("niche") or SEARCH_NICHE))
            for row in response.json()["terms"]
        ]
    except Exception:
        logger.exception("daemon: failed to fetch search terms from Convex; skipping them this sweep")
        return []


SEEDS_FETCHED_AT = "following_seeds_fetched_at"
SEEDS_FETCH_INTERVAL_SECONDS = 600


def fetch_following_seeds(settings: Settings, *, since_ms: int = 0) -> list[tuple[str, str]] | None:
    """(handle, niche) pairs: creators leads-hub gained or contacted since
    `since_ms` (it caps the window at 30 days). None when the fetch failed, so
    the caller asks for the same window again."""
    if not settings.convex_site_url or not settings.convex_ingest_api_key:
        return None
    try:
        response = requests.get(
            f"{settings.convex_site_url.rstrip('/')}/scraper/following-seeds",
            params={"since": max(0, since_ms)},
            headers={"Authorization": f"Bearer {settings.convex_ingest_api_key}"},
            timeout=20,
        )
        response.raise_for_status()
        seeds = [
            (str(row["handle"]).strip().removeprefix("@").lower(), str(row["niche"]).strip().lower())
            for row in response.json()["seeds"]
        ]
        return [(handle, niche) for handle, niche in seeds if handle]
    except Exception:
        logger.exception("daemon: failed to fetch following seeds from Convex; skipping them this sweep")
        return None


def _trending_slots(trending: list[WorkItem], *, general_count: int, share: float) -> list[WorkItem]:
    """Trending items sized so they are `share` of the sweep. There are fewer
    trending tags than general ones, so hashtags repeat within a sweep; each
    repeat resumes the tag's feed cursor, so it still reaches new creators.
    Searches run once: a repeat would return the same users."""
    if not trending:
        return []
    share = min(max(share, 0.0), 1.0)
    if general_count == 0 or share >= 1.0:
        return list(trending)
    count = round(general_count * share / (1.0 - share))
    once = [item for item in trending if item.kind != "hashtag"]
    repeatable = [item for item in trending if item.kind == "hashtag"]
    random.shuffle(repeatable)
    slots = once[:count]
    if repeatable:
        # A tag's second run in a sweep resumes its cursor; past that its feed is drained.
        repeats = min(count - len(slots), 2 * len(repeatable))
        slots += [repeatable[i % len(repeatable)] for i in range(repeats)]
    return slots


async def run_daemon(
    settings: Settings,
    repository: LeadRepository,
    notifier: Notifier,
    *,
    niches: list[str],
    limit: int,
    only: str = "all",
    shard: tuple[int, int] | None = None,
    force_convex_search_terms: bool = False,
) -> None:
    """Run forever: scrape a small slice of work each cycle, then rest.

    Discovery sources (hashtags, harvested hashtags, user-search, re-checks)
    keep fresh creators flowing in as the dataset grows. A sustained block
    raises TikTokBlockedError; we back off for hours and resume — never crash,
    never lose progress (dedup + harvested tags + skip reasons live in SQLite).
    """
    shard_label = f" shard={shard[0]}/{shard[1]}" if shard else ""
    logger.info(
        "daemon starting: niches=%s only=%s%s per_cycle=%s cycle_sleep=%.0fs",
        ", ".join(niches),
        only,
        shard_label,
        settings.effective_burst_size,
        settings.effective_rest_seconds,
    )
    is_primary_worker = shard is None or shard[0] == 0

    queue: list[WorkItem] = []
    exclude_handles: set[str] | None = None
    block_backoff = settings.daemon_block_backoff_initial_seconds
    # The browser session is reused across cycles: a fresh source means every
    # session cold-loads tiktok.com's multi-megabyte bundle through the proxy,
    # so we only pay that on blocks, errors, or scheduled recycling.
    source: TikTokApiSource | None = None
    source_opened_at = 0.0

    async def close_source() -> None:
        nonlocal source
        if source is not None:
            try:
                await source.__aexit__(None, None, None)
            except Exception:
                logger.exception("daemon: failed to close source cleanly")
            source = None

    try:
        while True:
            if not queue:
                queue = _build_queue(
                    settings,
                    repository,
                    niches,
                    only=only,
                    shard=shard,
                    force_convex_search_terms=force_convex_search_terms,
                )
                if not queue:
                    logger.error(
                        "no work for niches=%s only=%s; sleeping before retry",
                        ", ".join(niches),
                        only,
                    )
                    await asyncio.sleep(settings.effective_rest_seconds)
                    continue
                # Load the excluded-handle cache once per sweep and update it
                # in-place instead of scanning 1M rows on every work item.
                exclude_handles = repository.excluded_handles(settings.recheck_after_days)
                logger.info(
                    "daemon: new sweep queued with %s work item(s) (%s excluded handles cached)",
                    len(queue),
                    len(exclude_handles),
                )

            if is_primary_worker:
                _retry_unnotified(repository, notifier)
                if settings.notification_daily_digest:
                    _maybe_send_digest(repository, notifier)

            batch = [queue.pop() for _ in range(min(settings.effective_burst_size, len(queue)))]
            logger.info("daemon: starting cycle: %s", ", ".join(i.label for i in batch))

            session_age = time.monotonic() - source_opened_at
            if source is not None and session_age > settings.daemon_session_max_age_seconds:
                logger.info(
                    "daemon: recycling browser session after %.0fmin", session_age / 60
                )
                await close_source()

            try:
                if source is None:
                    source = build_source(settings)
                    await source.__aenter__()
                    source_opened_at = time.monotonic()
                requests_before = source.request_count
                inserted = await _run_batch(
                    source,
                    settings,
                    repository,
                    notifier,
                    batch,
                    limit,
                    exclude_handles=exclude_handles,
                )
                requests = source.request_count - requests_before
            except TikTokBlockedError as error:
                await close_source()
                queue.extend(batch)
                random.shuffle(queue)
                queue.sort(key=lambda item: 2 if item.kind == "following" else (1 if item.kind == "related" else 0))
                sleep_for = block_backoff + random.uniform(
                    0, settings.daemon_block_backoff_jitter_seconds
                )
                logger.warning(
                    "daemon: TikTok is blocking (%s); backing off %.0fmin then resuming",
                    error,
                    sleep_for / 60,
                )
                await asyncio.sleep(sleep_for)
                block_backoff = min(
                    block_backoff * settings.daemon_block_backoff_multiplier,
                    settings.daemon_block_backoff_max_seconds,
                )
                continue
            except Exception:
                logger.exception("daemon: unexpected error in cycle; pausing then continuing")
                await close_source()
                await asyncio.sleep(settings.daemon_error_cooldown_seconds)
                continue

            block_backoff = settings.daemon_block_backoff_initial_seconds
            cycle_sleep = _cycle_rest_seconds(settings, requests=requests, limit=limit)
            logger.info(
                "daemon: cycle done (%s new lead(s), %s TikTok request(s)); sleeping %s",
                inserted,
                requests,
                f"{cycle_sleep:.0f}s" if cycle_sleep < 60 else f"{cycle_sleep / 60:.0f}min",
            )
            await asyncio.sleep(cycle_sleep)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("daemon: shutting down")
        raise
    finally:
        await close_source()


def _cycle_rest_seconds(settings: Settings, *, requests: int, limit: int) -> float:
    """The rest paces TikTok requests, so a cycle that made few (its handles
    were already evaluated) rests in proportion; full rest from a full cycle's
    worth of requests up."""
    full = settings.effective_rest_seconds + random.uniform(0, settings.effective_rest_jitter_seconds)
    reference = max(1, settings.effective_burst_size * limit)
    return full * min(1.0, requests / reference)


def _maybe_send_digest(repository: LeadRepository, notifier: Notifier) -> None:
    """Once per calendar day, send a one-message pipeline summary."""
    today = date.today().isoformat()
    last = repository.get_meta("last_digest_date")
    if last == today:
        return
    if last is None:
        # First run ever: start the clock without sending an all-zeros digest.
        repository.set_meta("last_digest_date", today)
        return
    stats = repository.stats()
    top_sources = ", ".join(f"{via} ({n})" for via, n in stats["lead_sources"][:3]) or "none yet"
    message = "\n".join(
        [
            "Daily scraping digest",
            f"- New leads (24h): {stats['leads_last_24h']}",
            f"- Profiles evaluated (24h): {stats['evaluated_last_24h']}",
            f"- Total leads: {stats['total_leads']}",
            f"- Awaiting email re-check: {stats['pending_recheck']}",
            f"- Top lead sources: {top_sources}",
        ]
    )
    try:
        notifier.send_text(message)
    except Exception:
        logger.exception("daemon: failed to send daily digest; will retry next cycle")
        return
    repository.set_meta("last_digest_date", today)
    logger.info("daemon: sent daily digest")


def _retry_unnotified(repository: LeadRepository, notifier: Notifier) -> None:
    """Re-send notifications for leads whose webhook call failed at insert
    time — otherwise they'd sit in the database unseen forever."""
    for lead in repository.unnotified_leads():
        try:
            notifier.send(lead)
        except Exception:
            # The channel is probably down; the next cycle will retry.
            logger.exception("daemon: failed to re-send notification for @%s", lead.handle)
            return
        repository.mark_notified(lead.email, lead.platform)
        logger.info("daemon: sent pending notification for @%s", lead.handle)
    for lead in repository.unnotified_lead_sources():
        try:
            notifier.send_found_via(lead)
        except Exception:
            logger.exception("daemon: failed to re-send source %s for @%s", lead.found_via, lead.handle)
            return
        repository.mark_lead_source_notified(lead.email, str(lead.found_via))


async def _run_batch(
    source: TikTokApiSource,
    settings: Settings,
    repository: LeadRepository,
    notifier: Notifier,
    batch: list[WorkItem],
    limit: int,
    *,
    exclude_handles: set[str] | None = None,
) -> int:
    """Run each work item in this batch on the shared source session."""
    inserted = 0
    for item in batch:
        if item.kind == "recheck":
            # Re-check a stale handle directly — no exclusion, we *want* to
            # re-evaluate it in case a public email was added.
            inserted += await scrape_handles(
                source,
                repository,
                notifier,
                handles=[item.value],
                niche=item.niche,
                min_followers=settings.min_followers,
                min_average_views=settings.min_average_views,
                max_followers=settings.max_followers,
                found_via="recheck",
            )
            repository.mark_rechecked(item.value)
            if exclude_handles is not None:
                exclude_handles.add(item.value.removeprefix("@").lower())
            continue

        if exclude_handles is None:
            exclude_handles = repository.excluded_handles(settings.recheck_after_days)
        if item.kind == "following":
            inserted += await scrape_following(
                source,
                repository,
                notifier,
                seed=item.value,
                max_pages=settings.discovery_following_pages_per_visit,
                min_followers=settings.min_followers,
                min_average_views=settings.min_average_views,
                max_followers=settings.max_followers,
                exclude_handles=exclude_handles,
            )
        elif item.kind == "related":
            inserted += await scrape_related(
                source,
                repository,
                notifier,
                seed=item.value,
                niche=item.niche,
                max_videos=settings.discovery_related_videos_per_seed,
                min_followers=settings.min_followers,
                min_average_views=settings.min_average_views,
                max_followers=settings.max_followers,
                exclude_handles=exclude_handles,
            )
        elif item.kind == "search":
            inserted += await scrape_search(
                source,
                repository,
                notifier,
                query=item.value,
                niche=item.niche,
                limit=settings.discovery_search_results_per_term,
                min_followers=settings.min_followers,
                min_average_views=settings.min_average_views,
                max_followers=settings.max_followers,
                exclude_handles=exclude_handles,
            )
        else:  # hashtag (seed or harvested)
            inserted += await scrape_hashtag(
                source,
                repository,
                notifier,
                hashtag=item.value,
                niche=item.niche,
                limit=limit,
                min_followers=settings.min_followers,
                min_average_views=settings.min_average_views,
                max_followers=settings.max_followers,
                exclude_handles=exclude_handles,
                feed_cursor_max_age_days=settings.feed_cursor_max_age_days,
            )
            if item.harvested:
                repository.mark_hashtag_scraped(item.value, niche=item.niche)
    return inserted
