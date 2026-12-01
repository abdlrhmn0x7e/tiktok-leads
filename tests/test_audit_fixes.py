import asyncio

from tiktok_leads.bio_links import _is_noise
from tiktok_leads.db import LeadRepository
from tiktok_leads.factory import build_source
from tiktok_leads.filters import evaluate_candidate
from tiktok_leads.models import CandidateProfile
from tiktok_leads.niches import (
    is_harvestable_hashtag,
    rejected_group,
    seed_bio_on_niche,
)
from tiktok_leads.runner import scrape_following, scrape_hashtag
from tiktok_leads.settings import Settings
from tiktok_leads.sources import tiktokapi_source
from tiktok_leads.sources.embed import EmbedProfile


def _eval(bio: str, captions: list[str], *, email: str = "coach@gmail.com", followers: int = 50_000, max_followers: int | None = None):
    return evaluate_candidate(
        CandidateProfile(
            handle="creator",
            profile_url="https://www.tiktok.com/@creator",
            niche="fitness",
            followers_count=followers,
            recent_video_views=[30_000] * max(1, len(captions)),
            recent_video_captions=captions,
            bio=f"{bio} {email}",
        ),
        min_followers=10_000,
        min_average_views=10_000,
        max_followers=max_followers,
    )


def test_tightened_fitness_gate_blocks_false_positives_and_keeps_gym_creators():
    # False positives observed in labeled.jsonl and Nov 21 live leads
    assert _eval("Korean Lash Lift & Extensions Specialist", ["The lash lift effect", "lashes to lift"]).skip_code == "off_niche"
    assert _eval("get my gymnastics routine below", ["Gymnasts should be in horror movies"]).skip_code == "off_niche"
    assert _eval("millennial dad of 3 • garage gym", ["garage gym session"]).skip_code == "off_niche"
    assert _eval("Horse trainer & stable life", ["training horses", "horse trainer tips", "barn day"]).skip_code == "off_niche"
    assert _eval("Certified dog trainer | K9", ["dog training tips", "canine work", "puppy work"]).skip_code == "off_niche"
    assert _eval("Relationship & dating coach | Avoidant attachment", ["coaching clients", "dating tips"]).skip_code == "off_niche"
    assert _eval("DM for songs promo | Spotify", ["gym edit", "song promo"]).skip_code == "off_niche"
    assert _eval("Softball athlete", ["softball workout", "batting cage"]).skip_code == "off_niche"
    assert _eval("Calorie tracker", ["8 examples of 150 calories", "8 examples of 800 calories", "200 calories"]).skip_code == "off_niche"
    assert _eval("Fatherhood | Fitness | Fashion", ["gym workout"]).skip_code == "off_niche"
    assert _eval("Promotions Telegram/Kik: Unionmedia", ["gym shred", "workout"]).skip_code == "off_niche"
    assert _eval("Longevity | Nutrition | Biohacking", ["strength training"]).skip_code == "off_niche"
    assert _eval("Pop culture. Weight loss. Everyday life.", ["weight loss journey"]).skip_code == "off_niche"
    assert _eval("Natural Hair | Beauty | Fitness", ["gym session"]).skip_code == "off_niche"
    assert _eval("Skits | Fitness | Lifestyle", ["gym skit"]).skip_code == "off_niche"

    # Real gym creators (including gymwear brand athletes and CPTs) pass
    assert _eval("@DFYNE athlete | code DEJFIT", ["heavy leg day squats"]).lead is not None
    assert _eval("CPT | Online fitness coach", ["back day barbell rows"]).lead is not None
    assert _eval("Body Building | 1:1 prep coach", ["chest day bench press"]).lead is not None


def test_rejected_group_and_harvest_rules_cover_new_exclusions():
    # English-speaking country domains (.co.uk/.com.au/.co.nz/.ie) are allowed; non-English blocked.
    assert rejected_group("fitness", "Online fitness coach", [], "coach@fitness.co.nz") is None
    assert rejected_group("fitness", "Online fitness coach", [], "coach@agency.co.uk") is None
    assert rejected_group("fitness", "Online fitness coach", [], "coach@agency.com.au") is None
    assert rejected_group("fitness", "Online fitness coach", [], "coach@fitness.de") == "email on a country domain"
    assert rejected_group("fitness", "Online fitness coach", [], "maja.ech@gmx.net") == "email on a country domain"
    # Gym creators with secondary vlogs/outfits/running/hyrox/meal-prep pass; pure crossfit/running without gym fails.
    assert rejected_group("fitness", "Online fitness coach | gym vlogs & outfits", [], "a@gmail.com") is None
    assert rejected_group("fitness", "Gym & Hyrox | Online Fitness Coach | Meal prep", [], "a@gmail.com") is None
    assert rejected_group("fitness", "Daily runner & hyrox", [], "a@gmail.com") == "sport"
    assert rejected_group("fitness", "Online fitness coach", [], "coach@laposte.net") == "email on a country domain"
    assert rejected_group("fitness", "Online fitness coach", [], "coach@naver.com") == "email on a country domain"
    assert rejected_group("fitness", "Online fitness coach", [], "julia@grail-talent.com") == "blocked email domain"
    assert rejected_group("mom", "Mom of 2", [], "someone@grail-talent.com") == "blocked email domain"
    assert rejected_group("fitness", "Entrena con nosotros aquí", [], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "Personal trainer al femminile | Scopri i miei", [], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "Krafttraining und Ernährung", [], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "Онлайн тренер по фитнесу", [], "a@gmail.com") == "non-english creator"
    # English creator with US city ("Los Angeles") or a heritage flag must still pass
    assert rejected_group("fitness", "Strength • Los Angeles 🇩🇴", ["My go to moves for abs"], "a@gmail.com") is None
    assert rejected_group("fitness", "Crossfit athlete", [], "a@gmail.com") == "sport"
    assert not is_harvestable_hashtag("horsetrainersoftiktok", "fitness")
    assert not is_harvestable_hashtag("dogtrainer", "fitness")
    assert not is_harvestable_hashtag("gymnastics", "fitness")
    assert not is_harvestable_hashtag("proteinmaxxing", "fitness")
    assert not is_harvestable_hashtag("pesasfitness", "fitness")
    assert not is_harvestable_hashtag("kuwaitfitness", "fitness")
    assert not is_harvestable_hashtag("фитнесgym", "fitness")
    assert is_harvestable_hashtag("personaltrainer", "fitness")
    assert is_harvestable_hashtag("chestday", "fitness")
    assert seed_bio_on_niche("fitness", "Online fitness coach | hypertrophy")
    assert not seed_bio_on_niche("fitness", "Relationship coaching | mindset")
    assert not seed_bio_on_niche("fitness", "Nutrition & healthy habits")


def test_max_followers_cap_and_bio_only_veto_before_views():
    assert _eval("Powerlifter", ["squat PR"], followers=300_000, max_followers=250_000).skip_code == "high_followers"
    # Even with no videos yet (prefiltered), a rejected-group bio returns off_niche rather than low_views.
    ev = evaluate_candidate(
        CandidateProfile(
            handle="runner",
            profile_url="https://www.tiktok.com/@runner",
            niche="fitness",
            followers_count=50_000,
            bio="Marathon runner | gym runner@gmail.com",
        ),
        min_followers=10_000,
        min_average_views=10_000,
    )
    assert ev.skip_code == "off_niche"


def test_bio_link_noise_filter_blocks_platform_and_generic_addresses():
    assert _is_noise("errors@sentry.io")
    assert _is_noise("noreply@coachsite.com")
    assert _is_noise("privacy@customgym.com")
    assert _is_noise("support@linktr.ee")
    assert not _is_noise("coach@customgym.com")


def test_db_wal_index_and_niche_scoped_hashtag_harvesting(tmp_path):
    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    mode = repo.connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    indexes = {
        row["name"]
        for row in repo.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'scraped_profiles'"
        )
    }
    assert "idx_scraped_profiles_last_seen" in indexes

    # Off-niche hashtags must not be persisted into discovered_hashtags for fitness.
    repo.record_discovered_hashtags(["gymtok", "makeup", "horsetrainersoftiktok", "chestday"], niche="fitness")
    saved = {
        row["hashtag"]
        for row in repo.connection.execute("SELECT hashtag FROM discovered_hashtags WHERE niche = 'fitness'")
    }
    assert saved == {"gymtok", "chestday"}


def test_level2_following_seed_does_not_promote_more_seeds_and_early_stops(monkeypatch, tmp_path):
    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    repo.add_found_seed("level2.seed", "fitness", "MS4w-lvl2")

    class FakeApi:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = 0

        async def make_request(self, *, url, params):
            self.calls += 1
            return self.responses.pop(0)

    class NoopNotifier:
        def send(self, lead):
            pass

        def send_found_via(self, lead):
            pass

    # 3 pages available, but pages 1-2 have 0 on-niche accounts -> early-stops after page 2.
    def noise_page(cursor):
        return {
            "statusCode": 0,
            "userList": [
                {
                    "user": {"uniqueId": f"dog{cursor}", "signature": "Dog lover", "secUid": f"s-{cursor}", "privateAccount": False},
                    "stats": {"followerCount": 50_000},
                }
            ],
            "hasMore": True,
            "minCursor": cursor,
        }

    api = FakeApi([noise_page(101), noise_page(102), noise_page(103)])
    source = build_source(
        Settings(
            _env_file=None,
            scrape_profile_delay_seconds=0,
            scrape_profile_jitter_seconds=0,
            resolve_bio_link_emails=False,
            discovery_following_early_stop_pages=2,
            discovery_following_min_on_niche_per_stop=2,
        )
    )
    source.api = api
    asyncio.run(
        scrape_following(
            source,
            repo,
            NoopNotifier(),
            seed="level2.seed",
            max_pages=6,
            min_followers=10_000,
            min_average_views=10_000,
        )
    )
    assert api.calls == 2
    assert repo.following_seed("level2.seed").state == "done"

    # Level-2 seed promotes on-niche <=max_followers gym creators to level 3,
    # skips >max_followers mega accounts, and level-3 seeds do NOT promote level 4.
    repo.add_found_seed("level2.gym", "fitness", "MS4w-lvl2gym")
    source_capped = build_source(
        Settings(
            _env_file=None,
            max_followers=500_000,
            scrape_profile_delay_seconds=0,
            scrape_profile_jitter_seconds=0,
            resolve_bio_link_emails=False,
        )
    )
    source_capped.api = FakeApi(
        [
            {
                "statusCode": 0,
                "userList": [
                    {
                        "user": {"uniqueId": "nested.lifter", "signature": "Powerlifter", "secUid": "s-nested", "privateAccount": False},
                        "stats": {"followerCount": 50_000},
                    },
                    {
                        "user": {"uniqueId": "mega.lifter", "signature": "Powerlifter", "secUid": "s-mega", "privateAccount": False},
                        "stats": {"followerCount": 900_000},
                    },
                ],
                "hasMore": False,
                "minCursor": 0,
            }
        ]
    )
    asyncio.run(
        scrape_following(
            source_capped,
            repo,
            NoopNotifier(),
            seed="level2.gym",
            max_pages=6,
            min_followers=10_000,
            min_average_views=10_000,
            max_followers=500_000,
        )
    )
    nested = repo.following_seed("nested.lifter")
    assert nested is not None and nested.level == 3
    assert repo.following_seed("mega.lifter") is None

    # Now crawl that level-3 seed: it promotes level-4, while level-5 must NOT promote level-6.
    source_capped.api = FakeApi(
        [
            {
                "statusCode": 0,
                "userList": [
                    {
                        "user": {"uniqueId": "level4.lifter", "signature": "Bodybuilder", "secUid": "s-l4", "privateAccount": False},
                        "stats": {"followerCount": 50_000},
                    }
                ],
                "hasMore": False,
                "minCursor": 0,
            }
        ]
    )
    asyncio.run(
        scrape_following(
            source_capped,
            repo,
            NoopNotifier(),
            seed="nested.lifter",
            max_pages=6,
            min_followers=10_000,
            min_average_views=10_000,
            max_followers=500_000,
        )
    )
    l4 = repo.following_seed("level4.lifter")
    assert l4 is not None and l4.level == 4

    repo.add_found_seed("level5.lifter", "fitness", "s-l5", level=5)
    source_capped.api = FakeApi(
        [
            {
                "statusCode": 0,
                "userList": [
                    {
                        "user": {"uniqueId": "level6.lifter", "signature": "Bodybuilder", "secUid": "s-l6", "privateAccount": False},
                        "stats": {"followerCount": 50_000},
                    }
                ],
                "hasMore": False,
                "minCursor": 0,
            }
        ]
    )
    asyncio.run(
        scrape_following(
            source_capped,
            repo,
            NoopNotifier(),
            seed="level5.lifter",
            max_pages=6,
            min_followers=10_000,
            min_average_views=10_000,
            max_followers=500_000,
        )
    )
    assert repo.following_seed("level6.lifter") is None


def test_strict_niche_and_language_gates_block_edits_cosplay_and_foreign():
    from tiktok_leads.niches import is_on_niche, rejected_group

    # Hashtag-only edit pages MUST fail is_on_niche (hashtags do not count).
    assert not is_on_niche(
        "fitness",
        "GYM MOTIVATION",
        ["david laid edit #davidlaid #aesthetics #gym", "2016 aesthetics #gymshark #davidlaid"],
    )
    # Cosplay & sensory gym businesses fail rejected_group.
    assert rejected_group("fitness", "Gym & Cosplay", [], "a@gmail.com") == "non-gym business or promo"
    assert rejected_group("fitness", "Autism Sensory Gyms", [], "a@gmail.com") == "non-gym business or promo"
    # Vietnamese, Finnish, Portuguese, Romanian fail non-english gate.
    assert rejected_group("fitness", "@Lệ Đặng Fitness lifestyle", ["#lêgym"], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "DFYNE Athlete", ["Mainos @DFYNE alekoodi LUMIKKI", "Reissu photodump"], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "Educação física | Atleta de bodybuilding | Meus cupons", [], "a@gmail.com") == "non-english creator"
    assert rejected_group("fitness", "BLAKZ1 Transformare 105kg-75kg", ["250g pui 400g cartofi 500g pepene", "Hai sa facem viral acest video"], "a@gmail.com") == "non-english creator"
    # Genuine English fitness creator passes both gates.
    assert is_on_niche("fitness", "Online fitness coach", ["First workout back home", "Hit a new squat PR"])
    assert rejected_group("fitness", "Online fitness coach", ["First workout back home"], "coach@gmail.com") is None


def test_bio_links_contact_page_fallback(monkeypatch):
    from tiktok_leads import bio_links

    pages = {
        "https://www.coachjane.com": '<html><body>Welcome! <a href="/contact-me">Contact</a></body></html>',
        "https://www.coachjane.com/contact-me": "<html><body>Email jane@coachjane.com for coaching</body></html>",
    }
    monkeypatch.setattr(bio_links, "_fetch_html", lambda url, *, timeout_seconds: pages.get(url, ""))
    assert bio_links.emails_from_bio_links("www.coachjane.com", []) == ["jane@coachjane.com"]


def test_no_email_qualified_creator_promoted_to_l1_following_seed(tmp_path):
    from tiktok_leads.models import CandidateProfile
    from tiktok_leads.runner import _process_candidates

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()

    class NoopNotifier:
        def send(self, lead): pass
        def send_found_via(self, lead): pass

    candidates = [
        # Passes followers + P25 >= 10K + strict fitness + English, only missing email -> L1 seed!
        CandidateProfile(
            handle="qualified_no_email",
            profile_url="https://www.tiktok.com/@qualified_no_email",
            niche="fitness",
            followers_count=85_000,
            recent_video_views=[20_000, 25_000, 30_000, 40_000],
            recent_video_captions=["Leg day squat PR today", "Upper body workout session"],
            bio="Online fitness coach | DM for coaching",
            source="tiktokapi",
        ),
        # Fails P25 (<10K) -> must NOT be promoted.
        CandidateProfile(
            handle="low_views_no_email",
            profile_url="https://www.tiktok.com/@low_views_no_email",
            niche="fitness",
            followers_count=85_000,
            recent_video_views=[2_000, 3_000, 4_000, 5_000],
            recent_video_captions=["Leg day squat PR today"],
            bio="Online fitness coach",
            source="tiktokapi",
        ),
        # Off-niche with high views -> must NOT be promoted.
        CandidateProfile(
            handle="off_niche_no_email",
            profile_url="https://www.tiktok.com/@off_niche_no_email",
            niche="fitness",
            followers_count=85_000,
            recent_video_views=[50_000, 60_000, 70_000, 80_000],
            recent_video_captions=["My dog is so cute", "Walking my puppy"],
            bio="Dog lover",
            source="tiktokapi",
        ),
    ]

    async def gen():
        for c in candidates:
            yield c

    asyncio.run(
        _process_candidates(
            gen(),
            repo,
            NoopNotifier(),
            min_followers=10_000,
            min_average_views=10_000,
            max_followers=500_000,
            found_via="#gymtok",
        )
    )
    seed = repo.following_seed("qualified_no_email")
    assert seed is not None and seed.level == 1 and seed.state == "due"
    assert repo.following_seed("low_views_no_email") is None
    assert repo.following_seed("off_niche_no_email") is None


def test_hashtag_prefilter_skips_embed_for_rejected_group_and_updates_exclude_handles(monkeypatch, tmp_path):
    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    embed_calls = []

    def fake_embed(handle):
        embed_calls.append(handle)
        return EmbedProfile(
            handle=handle,
            followers=50_000,
            bio="Online fitness coach",
            views=[30_000, 30_000, 30_000],
            captions=["leg day squat", "back day", "bench press"],
            video_ids=["1"],
        )

    monkeypatch.setattr(tiktokapi_source, "fetch_embed", fake_embed)

    class FakeHashtag:
        id = "123"

    class FakeApi:
        def hashtag(self, name):
            return FakeHashtag()

        async def make_request(self, *, url, params):
            return {
                "itemList": [
                    {
                        "author": {
                            "uniqueId": "marathon.dan",
                            "signature": "Marathon runner dan@gmail.com",
                        },
                        "authorStats": {"followerCount": 50_000},
                        "textExtra": [{"hashtagName": "chestday"}, {"hashtagName": "marathon"}],
                    },
                    {
                        "author": {
                            "uniqueId": "gym.sarah",
                            "signature": "Online fitness coach sarah@gmail.com",
                            "bioLink": {"link": "https://linktr.ee/gymsarah"},
                        },
                        "authorStats": {"followerCount": 50_000},
                        "textExtra": [{"hashtagName": "deadlift"}],
                    },
                ],
                "hasMore": False,
                "cursor": 0,
            }

    class Notifier:
        def __init__(self):
            self.sent = []

        def send(self, lead):
            self.sent.append(lead.handle)

        def send_found_via(self, lead):
            pass

    source = build_source(
        Settings(_env_file=None, scrape_profile_delay_seconds=0, scrape_profile_jitter_seconds=0, resolve_bio_link_emails=False)
    )
    source.api = FakeApi()
    exclude = set()
    notifier = Notifier()
    inserted = asyncio.run(
        scrape_hashtag(
            source,
            repo,
            notifier,
            hashtag="gymtok",
            niche="fitness",
            limit=10,
            min_followers=10_000,
            min_average_views=10_000,
            exclude_handles=exclude,
        )
    )
    assert inserted == 1
    # marathon.dan was prefiltered by rejected_group without spending an embed request
    assert embed_calls == ["gym.sarah"]
    assert notifier.sent == ["gym.sarah"]
    assert {"marathon.dan", "gym.sarah"}.issubset(exclude)
    # Off-niche marathon.dan's hashtag was NOT harvested; gym.sarah's #deadlift WAS harvested
    tags = {row["hashtag"] for row in repo.connection.execute("SELECT hashtag FROM discovered_hashtags")}
    assert tags == {"deadlift"}


def test_pinned_viral_outliers_do_not_inflate_average_views_and_troll_pages_rejected():
    from tiktok_leads.niches import is_on_niche
    from tiktok_leads.numbers import floor_view_count, robust_average_view_count
    from tiktok_leads.sources.embed import _unpinned_videos

    # 3 pinned viral videos + 10 low-view videos (exact @skulltok1 distribution)
    views = [4_400_000, 7_200_000, 8_000_000, 19_100, 4_231, 3_224, 4_072, 435, 1_482, 1_052, 879, 10_300, 1_447]
    avg = robust_average_view_count(views)
    assert avg == 1_447  # P25 (idx=3.0 on 13 sorted items)
    assert floor_view_count(avg) == 1_000

    # Exact MVC P25 interpolation on 15 videos (idx=3.5 -> midpoint of sorted[3] and sorted[4])
    fifteen = [3_000, 4_000, 5_000, 6_000, 8_000, 12_000, 15_000, 18_000, 20_000, 25_000, 30_000, 40_000, 50_000, 80_000, 200_000]
    assert robust_average_view_count(fifteen) == 7_000
    assert floor_view_count(9_500) == 10_000
    assert floor_view_count(9_499) == 9_000

    # Consistent creator with P25 >= 10K passes cleanly
    consistent = [25_000, 22_000, 18_000, 15_000, 14_000, 12_000, 11_000, 10_500, 9_500, 8_000]
    assert floor_view_count(robust_average_view_count(consistent)) == 11_000

    # Embed videoList strips leading pinned older snowflake IDs
    embed_vids = [
        {"id": "7657947056052391199", "playCount": 392_200},
        {"id": "7562967558198971678", "playCount": 1_200_000},
        {"id": "7683222379052420383", "playCount": 234_200},
        *[{"id": str(7712000000000000000 - i * 1000), "playCount": 10_000 + i * 1000} for i in range(10)],
    ]
    unpinned = _unpinned_videos(embed_vids)
    assert len(unpinned) == 10
    assert unpinned[0]["id"] == "7712000000000000000"

    # Troll / clip-repost signals rejected even if captions spam #calisthenics / #gymer
    assert rejected_group(
        "fitness",
        "only Coldest Moments 🔥\ncontact For . skulltok1@gmail.com",
        ["#MoneySavingTips #gymer #unfreez", "Hulk version #trollface #gymer #unfreez"],
        "skulltok1@gmail.com",
    ) is not None

    # Holistic / juicing / detox bios rejected even if they mention "meal plans/workouts"
    assert rejected_group(
        "fitness",
        "Holistic nutritionist 🧃\nCertified juice specialist 🫐\nMeal plans/workouts ⬇️",
        ["LOW IRON? Muscle weakness and reduced workout endurance. LET'S MAKE A WELLNESS JUICE!"],
        "info@elitejuicez.com",
    ) is not None

    # Dietitians, supplement brands, affiliate/fashion pages, mental-health/Ramadan lifestyle, Nordic creators
    assert rejected_group("fitness", "Weight loss dietitian\nLose fat & boost metabolism", [], "a@b.com") is not None
    assert rejected_group("fitness", "High-Quality Bodybuilding Supplements\nShop at the link below", [], "info@hugesupplements.com") is not None
    assert rejected_group("fitness", "Affiliate Marketer | Nurse Life | Fitness | Fashion", [], "a@b.com") is not None
    assert rejected_group("fitness", "fitness tips\nislam + mental health tips", [], "a@b.com") is not None
    assert rejected_group("fitness", "Jeg hjelper deg å bli sterkere\nTrening • kosthold • coaching", [], "a@b.com") == "non-english creator"
    assert not is_on_niche("fitness", "lil bit western, weightloss, & chaos", ["Weightloss transformation", "Weightloss motivation", "Weightloss journey"])


def test_enrich_preserves_original_found_via_and_tracks_enrichment(tmp_path):
    from tiktok_leads.models import CandidateProfile
    from tiktok_leads.runner import scrape_handles

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    repo.add_found_seed("gymcoach.alex", "fitness", "sec_1")
    repo.record_scraped_profile(
        handle="gymcoach.alex",
        niche="fitness",
        source="tiktokapi",
        skip_reason="no_email",
        found_via="following:@level1seed",
    )
    repo.add_found_seed("gymcoach.sam", "fitness", "sec_2")
    repo.record_scraped_profile(
        handle="gymcoach.sam",
        niche="fitness",
        source="tiktokapi",
        skip_reason="no_email",
        found_via="#bodyrecomposition",
    )

    pairs = repo.no_email_seed_handles("fitness", limit=10)
    assert pairs == [("gymcoach.alex", "following:@level1seed"), ("gymcoach.sam", "#bodyrecomposition")]

    class FakeSource:
        async def profiles_from_handles(self, handles, *, niche):
            yield CandidateProfile(
                handle="gymcoach.alex",
                profile_url="https://www.tiktok.com/@gymcoach.alex",
                niche=niche,
                followers_count=50_000,
                bio="Online gym coach alex@gymcoach.com",
                recent_video_views=[20_000, 22_000, 25_000],
                recent_video_captions=["push day bench press", "leg day squat", "hypertrophy training"],
                source="tiktokapi",
            )
            yield CandidateProfile(
                handle="gymcoach.sam",
                profile_url="https://www.tiktok.com/@gymcoach.sam",
                niche=niche,
                followers_count=40_000,
                bio="Online gym coach no email yet",
                recent_video_views=[20_000, 22_000, 25_000],
                recent_video_captions=["push day bench press", "leg day squat", "hypertrophy training"],
                source="tiktokapi",
            )

    class CaptureNotifier:
        def __init__(self):
            self.leads = []

        def send(self, lead):
            self.leads.append(lead)

        def send_found_via(self, lead):
            pass

    notifier = CaptureNotifier()
    inserted = asyncio.run(
        scrape_handles(
            FakeSource(),
            repo,
            notifier,
            handles=[h for h, _ in pairs],
            niche="fitness",
            min_followers=10_000,
            min_average_views=10_000,
            found_via=None,
            found_via_by_handle=dict(pairs),
            mark_bio_link_enriched=True,
        )
    )
    assert inserted == 1
    assert len(notifier.leads) == 1
    assert notifier.leads[0].found_via == "following:@level1seed"

    # Both handles are now marked enriched and keep their original found_via tags
    rows = {
        r["handle"]: (r["found_via"], r["bio_link_enriched_at"])
        for r in repo.connection.execute("SELECT handle, found_via, bio_link_enriched_at FROM scraped_profiles")
    }
    assert rows["gymcoach.alex"][0] == "following:@level1seed"
    assert rows["gymcoach.alex"][1] is not None
    assert rows["gymcoach.sam"][0] == "#bodyrecomposition"
    assert rows["gymcoach.sam"][1] is not None
    # Neither is returned again by no_email_seed_handles
    assert repo.no_email_seed_handles("fitness", limit=10) == []


def test_build_queue_filters_exhausted_harvested_hashtags_before_cap(tmp_path):
    from tiktok_leads.daemon import _build_queue

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    # Two high-mention tags that are currently exhausted, plus one fresh tag behind them
    for _ in range(10):
        repo.record_discovered_hashtags(["upperbodygym", "lowerbodygym"], niche="fitness")
    for _ in range(3):
        repo.record_discovered_hashtags(["tonedglutes"], niche="fitness")
    repo.set_feed_cursor("hashtag-exhausted:upperbodygym", 1)
    repo.set_feed_cursor("hashtag-exhausted:lowerbodygym", 1)

    settings = Settings(
        _env_file=None,
        discovery_use_harvested_hashtags=True,
        discovery_harvested_min_mentions=2,
        discovery_harvested_hashtags_per_niche=2,
        discovery_following_enabled=False,
        discovery_search=False,
        recheck_enabled=False,
    )
    queue = _build_queue(settings, repo, ["fitness"])
    harvested = [item.value for item in queue if item.harvested]
    assert "tonedglutes" in harvested
    assert "upperbodygym" not in harvested
    assert "lowerbodygym" not in harvested


def test_finnish_french_and_noisy_tags_blocked():
    from tiktok_leads.niches import is_harvestable_hashtag

    assert rejected_group(
        "fitness",
        '@DFYNE Athlete | Koodi "VEETI" -10%\nHAE VALMENNUKSEEN👇🏻',
        ["Sä voisit olla ens vuonna TÄYSIN eri versio itestäs #kuntosali", "Tää vois olla sä, jos LOCK INNAISIT"],
        "veetimanagement@gmail.com",
    ) == "non-english creator"
    assert rejected_group(
        "fitness",
        "Street workout & muscu basic fit 💪🏽 Discipline au quotidien, suis l'évolution",
        ["Que penses-tu de mon évolution physique ? #pourtoi", "C’est dur à le trouver ce jeton #muscu"],
        "ettadlaouielies@gmail.com",
    ) == "non-english creator"
    for bad in (
        "fitnessgrampacertest",
        "musclecarsonly",
        "gymleader",
        "motivacaofitness",
        "muaythaigym",
        "noweaponformedagainstme",
        "cardsagainsthumanity",
        "womenupliftingwomen",
        "braingym",
        "browfitness",
        "strengthinchrist",
    ):
        assert not is_harvestable_hashtag(bad, "fitness"), bad


def test_expanded_no_email_enrichment_tiers_and_bio_probe_without_cta(tmp_path):
    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    repo.add_following_seeds([("l1lead", "fitness")])
    repo.add_found_seed("tier1seed", "fitness", "s1")

    for handle, fv in [
        ("noisy_tag", "#tinnedfish"),
        ("noisy_l2_follow", "following:@random_l2"),
        ("tier4_l1_follow", "following:@l1lead"),
        ("tier3_gym_tag", "#hypertrophy"),
        ("tier2_search", "search:bodybuilding coach"),
        ("tier1seed", "following:@l1lead"),
    ]:
        repo.record_scraped_profile(
            handle=handle,
            niche="fitness",
            source="tiktokapi",
            skip_reason="no_email",
            found_via=fv,
        )

    pairs = repo.no_email_seed_handles("fitness", limit=10)
    assert [h for h, _ in pairs] == ["tier1seed", "tier4_l1_follow", "tier2_search", "tier3_gym_tag"]

    # Gym bio without any arrow/link-in-bio CTA still qualifies for embed + bioLink check
    source = build_source(Settings(_env_file=None))
    assert source._worth_no_email_bio_link_probe("fitness", "@DFYNE athlete | code ALEX10")
    assert not source._worth_no_email_bio_link_probe("fitness", "Travel & foodie vlogs")
    assert not source._worth_no_email_bio_link_probe("fitness", "Weight loss dietitian")


def test_related_video_discovery_expands_hidden_l1_seeds_and_promotes_l2(monkeypatch, tmp_path):
    from tiktok_leads.daemon import _build_queue
    from tiktok_leads.runner import scrape_related

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    repo.add_following_seeds([("hidden.lead", "fitness")])
    repo.save_following_progress("hidden.lead", sec_uid="sec-hidden", cursor=0, state="hidden")
    assert repo.due_related_seeds("fitness", limit=10) == ["hidden.lead"]

    # Queue should include related:@hidden.lead ahead of hashtags
    settings = Settings(
        _env_file=None,
        discovery_following_enabled=False,
        discovery_related_enabled=True,
        discovery_search=False,
        discovery_use_harvested_hashtags=False,
        recheck_enabled=False,
    )
    q = _build_queue(settings, repo, ["fitness"])
    assert q[-1].kind == "related" and q[-1].value == "hidden.lead"

    def fake_embed(handle):
        if handle == "hidden.lead":
            return EmbedProfile(handle=handle, followers=50_000, bio="Gym coach", views=[20_000], captions=["squat"], video_ids=["vid_1"])
        return EmbedProfile(
            handle=handle,
            followers=45_000,
            bio="Online fitness coach coach@newgym.com",
            views=[25_000, 30_000, 22_000],
            captions=["leg day squat", "bench press", "hypertrophy training"],
            video_ids=["v1"],
        )

    monkeypatch.setattr(tiktokapi_source, "fetch_embed", fake_embed)

    class FakeApi:
        async def make_request(self, *, url, params):
            assert "related/item_list" in url and params["itemID"] == "vid_1"
            return {
                "statusCode": 0,
                "itemList": [
                    {
                        "author": {
                            "uniqueId": "fresh.lifter",
                            "signature": "Online fitness coach coach@newgym.com",
                            "secUid": "sec-fresh",
                            "privateAccount": False,
                        },
                        "authorStats": {"followerCount": 45_000},
                    }
                ],
            }

    class CaptureNotifier:
        def __init__(self):
            self.leads = []

        def send(self, lead):
            self.leads.append(lead)

        def send_found_via(self, lead):
            pass

    source = build_source(
        Settings(_env_file=None, max_followers=500_000, scrape_profile_delay_seconds=0, scrape_profile_jitter_seconds=0, resolve_bio_link_emails=False)
    )
    source.api = FakeApi()
    notifier = CaptureNotifier()
    inserted = asyncio.run(
        scrape_related(
            source,
            repo,
            notifier,
            seed="hidden.lead",
            niche="fitness",
            max_videos=2,
            min_followers=10_000,
            min_average_views=10_000,
            max_followers=500_000,
            exclude_handles=set(),
        )
    )
    assert inserted == 1
    assert notifier.leads[0].handle == "fresh.lifter"
    assert notifier.leads[0].found_via == "related:@hidden.lead"
    # Fresh gym creator also promoted as level-2 following seed, and hidden.lead won't re-run
    promoted = repo.following_seed("fresh.lifter")
    assert promoted is not None and promoted.level == 2
    assert repo.due_related_seeds("fitness", limit=10) == []


def test_daemon_only_and_shard_partitioning_and_search_gate(tmp_path, monkeypatch):
    from tiktok_leads.daemon import _build_queue
    from tiktok_leads.settings import Settings

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    repo.add_following_seeds([("seed_a", "fitness"), ("seed_b", "fitness")])
    for tag in ("hypertrophy", "pushday", "legday", "glutes", "deadlift", "benchpress"):
        for _ in range(5):
            repo.record_discovered_hashtags([tag], niche="fitness")

    monkeypatch.setattr(
        "tiktok_leads.daemon.fetch_search_terms",
        lambda _s: [("gut tok", "fitness"), ("calorie deficit hack", "fitness")],
    )
    monkeypatch.setattr("tiktok_leads.daemon.fetch_following_seeds", lambda *_a, **_k: None)

    s = Settings(
        _env_file=None,
        discovery_use_search=False,
        discovery_search=False,
        discovery_related_enabled=False,
        discovery_harvested_min_mentions=3,
        recheck_enabled=False,
    )

    q_fol = _build_queue(s, repo, ["fitness"], only="following")
    assert q_fol and all(i.kind == "following" for i in q_fol)

    q0 = _build_queue(s, repo, ["fitness"], only="hashtags", shard=(0, 3))
    q1 = _build_queue(s, repo, ["fitness"], only="hashtags", shard=(1, 3))
    q2 = _build_queue(s, repo, ["fitness"], only="hashtags", shard=(2, 3))
    assert all(i.kind == "hashtag" for i in (*q0, *q1, *q2))
    v0, v1, v2 = {i.value for i in q0}, {i.value for i in q1}, {i.value for i in q2}
    assert v0.isdisjoint(v1) and v0.isdisjoint(v2) and v1.isdisjoint(v2)
    assert len(v0 | v1 | v2) > 0


def test_hashtag_empty_bio_allows_bio_link_probe_but_following_requires_gym_bio():
    from tiktok_leads.sources.tiktokapi_source import TikTokApiSource

    src = TikTokApiSource(
        ms_tokens=None,
        num_sessions=1,
        recent_video_count=15,
        min_followers=10_000,
        max_followers=500_000,
        min_average_views=10_000,
        skip_videos_without_email=True,
        skip_videos_below_min_followers=True,
        headless=True,
        browser="chromium",
        starting_url="https://www.tiktok.com",
        session_timeout_ms=30_000,
        session_retries=0,
        suppress_resource_load_types=None,
        request_delay_seconds=0,
        request_jitter_seconds=0,
        max_consecutive_blocked_profiles=3,
        block_cooldown_seconds=0,
        restart_session_on_block=False,
        restart_session_between_hashtags=False,
        proxy_provider=None,
    )
    assert (
        src._prefiltered_candidate(
            niche="fitness",
            handle="shortbio",
            followers=50_000,
            bio="23 | LA | DM for collabs",
            allow_empty_bio_probe=True,
        )
        is None
    )
    assert (
        src._prefiltered_candidate(
            niche="fitness",
            handle="shortbio",
            followers=50_000,
            bio="23 | LA | DM for collabs",
            allow_empty_bio_probe=False,
        )
        is not None
    )
    assert (
        src._prefiltered_candidate(
            niche="fitness",
            handle="nordicfit",
            followers=50_000,
            bio="Trening og kosthold",
            allow_empty_bio_probe=True,
        )
        is not None
    )


def test_discovered_hashtags_disable_column_persists_and_blocks_asmr_and_junk(tmp_path):
    from tiktok_leads.niches import is_harvestable_hashtag

    for bad in (
        "gymasmr",
        "asmrgym",
        "gymchalkasmr",
        "gymsounds",
        "macro",
        "macrolens",
        "macrophotography",
        "gympemula",
        "dotapgym",
        "gluteos",
        "menopausefitness",
        "gymcomedy",
        "gymmakeup",
    ):
        assert not is_harvestable_hashtag(bad, "fitness"), f"expected {bad} rejected"

    for good in ("hypertrophy", "pushday", "gluteworkout", "macrotracking", "legday"):
        assert is_harvestable_hashtag(good, "fitness"), f"expected {good} allowed"

    repo = LeadRepository(tmp_path / "leads.sqlite")
    repo.initialize()
    for _ in range(5):
        repo.record_discovered_hashtags(["hypertrophy", "pushday"], niche="fitness")
    assert set(repo.due_hashtags(niche="fitness", min_times_seen=3)) == {"hypertrophy", "pushday"}

    # Disabling a tag keeps it out of due_hashtags even if future videos mention it again
    repo.disable_hashtags(["pushday"], niche="fitness", reason="manual")
    repo.record_discovered_hashtags(["pushday"], niche="fitness")
    assert repo.due_hashtags(niche="fitness", min_times_seen=3) == ["hypertrophy"]
