from __future__ import annotations

import argparse
import asyncio
import logging
import random
from pathlib import Path

import requests

from tiktok_leads.apify_instagram import read_handles
from tiktok_leads.daemon import run_daemon
from tiktok_leads.db import LeadRepository
from tiktok_leads.factory import build_proxy_provider, build_source
from tiktok_leads.models import Lead
from tiktok_leads.niches import hashtags_for_niche, trending_hashtags_for_niche
from tiktok_leads.notifiers import build_notifier
from tiktok_leads.runner import scrape_handles, scrape_hashtag
from tiktok_leads.settings import Settings
from tiktok_leads.sources.tiktokapi_source import TikTokBlockedError


def main() -> None:
    asyncio.run(async_main())


async def async_main() -> None:
    parser = argparse.ArgumentParser(description="Find TikTok leads and store them in SQLite.")
    parser.add_argument("--niche", help="Niche label, e.g. mom, fitness, lifestyle, grwm")
    parser.add_argument("--handle", action="append", default=[], help="TikTok handle to inspect")
    parser.add_argument(
        "--handles-file",
        type=Path,
        help="TikTok handles to inspect, one per line; already-checked ones are skipped, so re-run to continue",
    )
    parser.add_argument(
        "--enrich-no-email",
        action="store_true",
        help="Resumable pass over pre-vetted on-niche >=10k no_email creators using bio-link probing + /api/user/detail/ bioLink",
    )
    parser.add_argument("--hashtag", action="append", default=[], help="TikTok hashtag to crawl")
    parser.add_argument(
        "--disable-hashtag",
        action="append",
        default=[],
        help="Permanently disable a harvested hashtag in SQLite so it is never crawled again (repeatable)",
    )
    parser.add_argument("--limit", type=int, default=30, help="New (not yet evaluated) creators to inspect per hashtag")
    parser.add_argument("--init-db", action="store_true", help="Only initialize the SQLite schema")
    parser.add_argument("--stats", action="store_true", help="Print pipeline stats and exit")
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run forever: scrape a slice of hashtags each cycle and survive blocks. "
        "Accepts comma-separated niches, e.g. --niche fitness,mom",
    )
    parser.add_argument(
        "--search-terms-only",
        action="store_true",
        help="Daemon mode that runs only the search terms (and their niches) from leads-hub; "
        "no hashtags, built-in searches, or re-checks. --niche is ignored",
    )
    parser.add_argument(
        "--only",
        choices=["all", "following", "hashtags", "search", "discovery"],
        default="all",
        help="Daemon mode: restrict work kinds so following, search, and hashtag crawlers can run as separate processes",
    )
    parser.add_argument(
        "--shard",
        help="Daemon mode: deterministic shard K/N (e.g. 0/3) so parallel workers never overlap",
    )
    parser.add_argument("--test-notification", action="store_true", help="Send a fake lead notification and exit")
    parser.add_argument("--test-proxy", action="store_true", help="Test configured proxy connectivity and exit")
    parser.add_argument("--log-level", default="INFO", help="Logging level: DEBUG, INFO, WARNING, ERROR")
    video_hashtags = parser.add_mutually_exclusive_group()
    video_hashtags.add_argument(
        "--crawl-video-hashtags",
        dest="crawl_video_hashtags",
        action="store_true",
        default=None,
        help="Crawl hashtags discovered from scraped videos in daemon mode",
    )
    video_hashtags.add_argument(
        "--no-crawl-video-hashtags",
        dest="crawl_video_hashtags",
        action="store_false",
        help="Do not crawl hashtags discovered from scraped videos in daemon mode",
    )
    args = parser.parse_args()
    configure_logging(args.log_level)
    if not args.niche and not (
        args.stats or args.init_db or args.test_proxy or args.test_notification or args.search_terms_only
    ):
        parser.error("--niche is required unless using --stats, --init-db, --test-proxy, or --test-notification")

    settings = Settings()
    if args.crawl_video_hashtags is not None:
        settings.discovery_use_harvested_hashtags = args.crawl_video_hashtags
    if settings.tiktok_suppress_library_errors:
        logging.getLogger("TikTokApi.tiktok").setLevel(logging.CRITICAL)

    if args.test_proxy:
        test_proxy(settings)
        return

    if args.test_notification:
        notifier = build_notifier(settings)
        notifier.send(
            Lead(
                handle="test_creator_name",
                profile_url="https://www.tiktok.com/@test_creator_name",
                niche=args.niche or "test",
                email="test@example.com",
                followers_count=125_000,
                average_views=35_000,
                source="test",
            )
        )
        print("Sent test notification.")
        return

    repository = LeadRepository(settings.database_path)
    repository.initialize()

    if args.init_db:
        print(f"Initialized database at {settings.database_path}")
        repository.close()
        return

    if args.stats:
        print_stats(repository)
        repository.close()
        return

    if args.disable_hashtag:
        niche = args.niche.split(",")[0].strip()
        n = repository.disable_hashtags(args.disable_hashtag, niche=niche, reason="manual")
        print(f"Disabled {n} hashtag(s) for niche={niche}.")
        repository.close()
        return

    if args.daemon or args.search_terms_only:
        shard: tuple[int, int] | None = None
        if args.shard:
            try:
                raw_idx, raw_total = args.shard.split("/", 1)
                idx, total = int(raw_idx), int(raw_total)
                if not (0 <= idx < total):
                    raise ValueError
                shard = (idx, total)
            except ValueError:
                parser.error("--shard must be K/N with 0 <= K < N (e.g. 0/3)")
        if args.search_terms_only:
            # No niches and no re-checks leaves _build_queue with only the leads-hub terms.
            niches = []
            settings.recheck_enabled = False
        else:
            niches = [n.strip() for n in args.niche.split(",") if n.strip()]
        notifier = build_notifier(settings)
        try:
            await run_daemon(
                settings,
                repository,
                notifier,
                niches=niches,
                limit=args.limit,
                only=args.only,
                shard=shard,
                force_convex_search_terms=args.search_terms_only,
            )
        finally:
            repository.close()
        return

    if args.enrich_no_email:
        seed_pairs = repository.no_email_seed_handles(args.niche, limit=args.limit)
        handles = [handle for handle, _ in seed_pairs]
        found_via_by_handle = {handle: fv for handle, fv in seed_pairs}
        logging.info(
            "enriching %s pre-vetted no_email handle(s) for niche=%s",
            len(handles),
            args.niche,
        )
        if not handles:
            print("No remaining pre-vetted no_email handles to enrich.")
            repository.close()
            return
        notifier = build_notifier(settings)
        inserted = 0
        try:
            async with build_source(settings) as source:
                inserted = await scrape_handles(
                    source,
                    repository,
                    notifier,
                    handles=handles,
                    niche=args.niche,
                    min_followers=settings.min_followers,
                    min_average_views=settings.min_average_views,
                    max_followers=settings.max_followers,
                    found_via=None,
                    found_via_by_handle=found_via_by_handle,
                    mark_bio_link_enriched=True,
                )
        except TikTokBlockedError as error:
            logging.warning("stopped early because TikTok is blocking requests: %s", error)
            print(f"Stopped early due to block. Inserted {inserted} new lead(s).")
            raise SystemExit(2) from None
        finally:
            repository.close()
        print(f"Enriched {len(handles)} handle(s); inserted {inserted} new lead(s).")
        return

    if args.handles_file:
        seen = repository.seen_handles()
        listed = read_handles(args.handles_file)
        args.handle += [handle for handle in listed if handle not in seen]
        logging.info("%s of %s listed handle(s) not checked yet", len(args.handle), len(listed))
    # Handles alone mean "check these"; the niche's preset hashtags only run without them.
    presets = (
        []
        if args.handle or args.handles_file
        else [*hashtags_for_niche(args.niche), *trending_hashtags_for_niche(args.niche)]
    )
    hashtags = args.hashtag or presets
    if settings.shuffle_hashtags and not args.hashtag:
        random.shuffle(hashtags)
    if not args.handle and not hashtags and not args.handles_file:
        parser.error("provide at least one --handle or --hashtag, or use a configured niche")
    if args.hashtag:
        logging.info("using explicit hashtag(s): %s", ", ".join(f"#{tag.removeprefix('#')}" for tag in hashtags))
    elif hashtags:
        logging.info("using preset hashtag(s) for niche=%s: %s", args.niche, ", ".join(f"#{tag}" for tag in hashtags))

    notifier = build_notifier(settings)
    inserted = 0
    try:
        async with build_source(settings) as source:
            if args.handle:
                inserted += await scrape_handles(
                    source,
                    repository,
                    notifier,
                    handles=args.handle,
                    niche=args.niche,
                    min_followers=settings.min_followers,
                    min_average_views=settings.min_average_views,
                    max_followers=settings.max_followers,
                )
            exclude_handles = repository.seen_handles() if hashtags else set()
            for hashtag in hashtags:
                logging.info(
                    "excluding %s previously evaluated handle(s)",
                    len(exclude_handles),
                )
                inserted += await scrape_hashtag(
                    source,
                    repository,
                    notifier,
                    hashtag=hashtag,
                    niche=args.niche,
                    limit=args.limit,
                    min_followers=settings.min_followers,
                    min_average_views=settings.min_average_views,
                    max_followers=settings.max_followers,
                    exclude_handles=exclude_handles,
                    feed_cursor_max_age_days=settings.feed_cursor_max_age_days,
                )
    except TikTokBlockedError as error:
        logging.warning("stopped early because TikTok is blocking requests: %s", error)
        print(
            "Stopped early because TikTok is blocking requests. "
            f"Inserted {inserted} new lead(s) before the block. "
            "Use --daemon to back off and resume automatically, or slow the scrape/change proxy."
        )
        raise SystemExit(2) from None
    finally:
        repository.close()

    print(f"Inserted {inserted} new lead(s).")


def print_stats(repository: LeadRepository) -> None:
    stats = repository.stats()
    print(f"Total leads: {stats['total_leads']}  (last 24h: {stats['leads_last_24h']})")
    print(f"Profiles evaluated: {stats['evaluated_total']}  (last 24h: {stats['evaluated_last_24h']})")
    print(f"Harvested hashtags: {stats['harvested_hashtags']}")
    print(f"Profiles awaiting email re-check: {stats['pending_recheck']}")

    if stats["leads_by_niche"]:
        print("\nLeads by niche:")
        for niche, count in stats["leads_by_niche"]:
            print(f"  {niche:<20} {count}")

    if stats["leads_last_7_days"]:
        print("\nLeads per day (last 7 days):")
        for day, count in stats["leads_last_7_days"]:
            print(f"  {day}  {count}")
        week_total = sum(count for _, count in stats["leads_last_7_days"])
        trending = stats["trending_leads_last_7_days"]
        print(f"  trending topics: {trending} of {week_total} ({trending / week_total:.0%}, target 25-50%)")

    if stats["skip_reasons"]:
        print("\nEvaluation outcomes:")
        for reason, count in stats["skip_reasons"]:
            print(f"  {reason:<20} {count}")

    if stats["lead_sources"]:
        print("\nSources that produced leads:")
        for via, count in stats["lead_sources"]:
            print(f"  {via:<30} {count}")


def configure_logging(log_level: str) -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def test_proxy(settings: Settings) -> None:
    provider = build_proxy_provider(settings)
    if provider is None:
        raise SystemExit("No proxy configured (set PROXY_SERVERS, PROXY_SERVER, or WEBSHARE_API_KEY).")

    try:
        proxies = provider.list_proxies()
    except Exception as error:
        raise SystemExit(f"Could not load proxy list: {error}") from error
    if not proxies:
        raise SystemExit("Proxy provider returned an empty proxy list.")

    failures = 0
    for proxy in proxies:
        endpoint = f"{proxy.proxy_address}:{proxy.port}"
        auth = f"{proxy.username}:{proxy.password}@" if proxy.username and proxy.password else ""
        proxy_protocol = proxy.protocols[0] if proxy.protocols else "http"
        if proxy_protocol not in {"http", "socks5"}:
            raise ValueError(f"Unsupported proxy protocol for {endpoint}: {proxy_protocol}")
        request_protocol = "socks5h" if proxy_protocol == "socks5" else proxy_protocol
        proxy_url = f"{request_protocol}://{auth}{endpoint}"
        try:
            response = requests.get(
                "https://ipv4.webshare.io/",
                proxies={"http": proxy_url, "https": proxy_url},
                timeout=30,
            )
            response.raise_for_status()
        except requests.exceptions.ProxyError as error:
            failures += 1
            print(
                f"FAIL {endpoint}: the proxy rejected the connection. "
                "Check plan/payment/quota, credentials, and whether HTTPS traffic is allowed. "
                f"Details: {error}"
            )
        except requests.exceptions.RequestException as error:
            failures += 1
            print(f"FAIL {endpoint}: {error}")
        else:
            print(f"OK   {endpoint} -> {response.text}")
    print(f"{len(proxies) - failures}/{len(proxies)} proxies OK; the scraper opens one session per proxy.")
    if failures:
        raise SystemExit(1)
