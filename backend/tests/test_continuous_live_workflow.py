from __future__ import annotations

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from openpyxl import load_workbook

from app.db.models import ResearchTask
from app.db.session import SessionLocal
from app.services.research_query import query_research_leads
from app.services.research_workflow import workflow_manager
from app.services.video_quality import assess_podcast_video


@pytest.mark.asyncio
async def test_video_quality_does_not_qualify_merely_for_name_or_email():
    """Requirement 6: Never mark a lead Qualified simply because a name/email was found or topic matched weakly."""
    non_podcast = await assess_podcast_video(
        caption="John Smith ceo@company.com hiring marketing manager in real estate",
        frame_paths=[],
        video_meta={"found": False},
        audio_accessible=False,
        quality_threshold=65,
        keyword="Real Estate Podcast",
    )
    assert non_podcast.qualification_status == "Rejected"

    off_topic_podcast = await assess_podcast_video(
        caption="Episode 45 of Cooking & Baking Show with Host Chef Bob (chef@bakery.com) on YouTube",
        frame_paths=[],
        video_meta={"found": True},
        audio_accessible=False,
        quality_threshold=65,
        keyword="Real Estate Podcast",
    )
    assert off_topic_podcast.qualification_status != "Qualified"


@pytest.mark.asyncio
async def test_field_mapping_no_person_as_show_no_invented_company(async_client):
    """Requirement 1 & 6: Person name is never shown as Podcast Show; missing company is None (never invented)."""
    db = SessionLocal()
    try:
        task = ResearchTask(
            user_instruction="Search real estate podcasts",
            search_keyword="Real Estate Podcast",
            task_status="running",
            progress=10,
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        candidate = {
            "post_url": "https://www.youtube.com/watch?v=maptest123",
            "post_caption": "Real Estate Investing Podcast Episode 14 hosted by Jordan Keller. Contact jordan@kellerdemo.example",
            "posting_account": "Jordan Keller",
            "posting_account_url": "https://www.youtube.com/@jordankeller",
            "video_url": "https://www.youtube.com/watch?v=maptest123",
            "has_video_element": True,
            "published_label": "YouTube",
            "keywords_matched": ["Real Estate Podcast", "podcast"],
            "external_urls": ["https://www.youtube.com/watch?v=maptest123"],
            "comments": [],
            "youtube_channel_url": "https://www.youtube.com/@jordankeller",
            "podcast_name": "Jordan Keller",  # Channel named after host person
            "episode_title": "Real Estate Investing Podcast Episode 14",
        }

        res = await workflow_manager.process_single_post(
            db=db,
            task_id=task.id,
            post_data=candidate,
            quality_threshold=65,
            allow_live_browser=False,
            agency_id="default",
            keyword="Real Estate Podcast",
        )
        assert res["host_name"] == "Jordan Keller"
        assert res["email"] == "jordan@kellerdemo.example"

        leads = query_research_leads(db, research_task_id=task.id, agency_id="default")
        assert len(leads) == 1
        row = leads[0]
        # Podcast Show must NOT be bare person name 'Jordan Keller'
        assert row["podcast_name"] != "Jordan Keller"
        assert "podcast" in row["podcast_name"].lower()
        assert row["host_full_name"] == "Jordan Keller"
        # No company was present -> MUST NOT invent 'Jordan Keller Media'
        assert row["host_company"] is None
        assert row["business_email"] == "jordan@kellerdemo.example"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_continuous_streaming_concurrent_tasks_manual_stop_and_exports(async_client):
    """Tests 1..10: Live progressive updates, continuous beyond max_posts, concurrent tasks, per-task Stop, persistence, & exports."""
    cycle_counter = {"re": 0, "ai": 0}

    async def fake_yt_search(query: str, max_results: int = 16, sort_by: str = "relevance"):
        await asyncio.sleep(0.05)
        re_hosts = ["David Sterling", "Robert Hayes", "Michael Brooks", "Daniel Reed", "Andrew Cole"]
        ai_hosts = ["Elena Rostova", "Hannah Lin", "Sophia Patel", "Rachel Kim", "Claire Bennett"]
        if "ai" in query.lower():
            cycle_counter["ai"] += 1
            idx = cycle_counter["ai"]
            h_name = ai_hosts[(idx - 1) % len(ai_hosts)].title()
            return [
                {
                    "title": f"AI Builders Podcast {idx} Episode hosted by {h_name} (elena{idx}@aidev.example)",
                    "video_url": f"https://www.youtube.com/watch?v=ai_vid_{idx}",
                    "channel_name": f"AI Builders Podcast {idx}",
                    "channel_url": f"https://www.youtube.com/@aibuilders{idx}",
                    "description": f"Hosted by {h_name} at Apex AI Labs {idx}. Podcast interview #{idx}.",
                    "is_channel": False,
                }
            ]
        cycle_counter["re"] += 1
        idx = cycle_counter["re"]
        h_name = re_hosts[(idx - 1) % len(re_hosts)]
        return [
            {
                "title": f"US Commercial Property Podcast {idx} Ep hosted by {h_name} (david{idx}@sterlingcre.example)",
                "video_url": f"https://www.youtube.com/watch?v=re_vid_{idx}",
                "channel_name": f"US Commercial Property Podcast {idx}",
                "channel_url": f"https://www.youtube.com/@uscre{idx}",
                "description": f"Hosted by {h_name}, Founder at Sterling Capital Partners {idx}. Real estate podcast #{idx}.",
                "is_channel": False,
            }
        ]

    async def fake_itunes(query: str, max_results: int = 12, country: str = "US", offset: int = 0):
        return []

    async def fake_tavily(query: str, max_results: int = 5, include_domains=None, exclude_domains=None, **kwargs):
        return []

    with (
        patch("app.services.page_extractor.search_youtube_http", side_effect=fake_yt_search),
        patch("app.services.page_extractor.search_itunes_podcasts", side_effect=fake_itunes),
        patch("app.services.tavily_search.search_tavily", side_effect=fake_tavily),
    ):
        # Listen on live SSE event bus
        q = workflow_manager.events.subscribe()
        observed_stages: list[str] = []

        # 1. Start Task 1 (Real Estate Podcast) with small max_posts=2 to verify it continues past 2
        start_re = await async_client.post(
            "/api/v1/agent/start",
            json={
                "instruction": "Find US Real Estate Podcasts",
                "search_keyword": "Real Estate Podcast",
                "max_posts": 2,
                "use_browser": False,
            },
        )
        assert start_re.status_code == 200
        re_task_id = start_re.json()["id"]

        # 9. Simultaneously start Task 2 (AI Podcast)
        start_ai = await async_client.post(
            "/api/v1/agent/start",
            json={
                "instruction": "Find AI Podcasts",
                "search_keyword": "AI Podcast",
                "max_posts": 2,
                "use_browser": False,
            },
        )
        assert start_ai.status_code == 200
        ai_task_id = start_ai.json()["id"]

        try:
            # Wait until Task 1 discovers > 2 leads (proving it runs continuously beyond max_posts=2)
            # and Task 2 discovers >= 1 lead
            re_leads = []
            ai_leads = []
            for _ in range(45):
                while not q.empty():
                    ev = q.get_nowait()
                    if ev.get("task_id") == re_task_id and ev.get("lead_stage"):
                        observed_stages.append(ev["lead_stage"])

                st_re = await async_client.get(f"/api/v1/agent/status?task_id={re_task_id}")
                st_ai = await async_client.get(f"/api/v1/agent/status?task_id={ai_task_id}")
                assert st_re.status_code == 200
                assert st_ai.status_code == 200
                re_leads = st_re.json()["recent_leads"]
                ai_leads = st_ai.json()["recent_leads"]
                if len(re_leads) >= 3 and len(ai_leads) >= 1:
                    break
                await asyncio.sleep(0.35)

            while not q.empty():
                ev = q.get_nowait()
                if ev.get("task_id") == re_task_id and ev.get("lead_stage"):
                    observed_stages.append(ev["lead_stage"])

            assert len(re_leads) >= 3, f"Expected >2 leads continuously, got {len(re_leads)}"
            assert len(ai_leads) >= 1, f"Expected concurrent Task 2 leads, got {len(ai_leads)}"
            assert "Discovered" in observed_stages
            assert any(s in observed_stages for s in ("Host Identified", "Qualified", "Researching"))

            # 6. Click Stop Research ONLY on Task 1 and verify Task 2 stays running!
            stop_re = await async_client.post(f"/api/v1/agent/stop?task_id={re_task_id}")
            assert stop_re.status_code == 200
            assert stop_re.json()["stopped"] is True

            await asyncio.sleep(0.3)
            re_after_stop = await async_client.get(f"/api/v1/agent/status?task_id={re_task_id}")
            ai_after_re_stop = await async_client.get(f"/api/v1/agent/status?task_id={ai_task_id}")
            assert re_after_stop.json()["active_task"]["task_status"] == "stopped"
            assert ai_after_re_stop.json()["active_task"]["task_status"] == "running"

            # Verify Task 1 stopped advancing cycles while leads remained in DB
            count_at_stop = len(re_after_stop.json()["recent_leads"])
            assert count_at_stop >= 3
            cycles_at_stop = cycle_counter["re"]
            await asyncio.sleep(0.6)
            assert cycle_counter["re"] == cycles_at_stop

            # Stop Task 2 cleanly
            stop_ai = await async_client.post(f"/api/v1/agent/stop?task_id={ai_task_id}")
            assert stop_ai.status_code == 200
            await asyncio.sleep(0.3)

            # 8. Simulate page refresh: invalidate cache and query status again
            from app.api.v1.agent import invalidate_agent_cache
            invalidate_agent_cache("default")
            refreshed = await async_client.get(f"/api/v1/agent/status?task_id={re_task_id}")
            assert refreshed.status_code == 200
            assert len(refreshed.json()["recent_leads"]) == count_at_stop
            assert refreshed.json()["active_task"]["task_status"] == "stopped"

            # 10. Verify Excel & CSV exports contain strictly task-specific leads
            xlsx_re = await async_client.get(f"/api/v1/export/excel?research_task_id={re_task_id}")
            assert xlsx_re.status_code == 200
            assert int(xlsx_re.headers["X-Export-Record-Count"]) == count_at_stop
            wb = load_workbook(BytesIO(xlsx_re.content))
            ws = wb["All Leads"]
            assert ws.max_row == count_at_stop + 1

            csv_ai = await async_client.get(f"/api/v1/export/csv?research_task_id={ai_task_id}")
            assert csv_ai.status_code == 200
            assert int(csv_ai.headers["X-Export-Record-Count"]) >= 1
            assert "AI Builders Podcast" in csv_ai.text
            assert "US Commercial Property Podcast" not in csv_ai.text
        finally:
            workflow_manager.events.unsubscribe(q)
            await workflow_manager.stop_task(re_task_id)
            await workflow_manager.stop_task(ai_task_id)


@pytest.mark.asyncio
async def test_active_upload_filter_and_subscriber_extraction():
    """Verify <=1 month upload date parsing, subscriber parsing, and YouTube JSON extraction."""
    from datetime import datetime, timedelta, timezone
    from app.services.page_extractor import (
        _extract_yt_results_from_data,
        is_active_within_days,
        parse_subscriber_count,
    )

    assert parse_subscriber_count("48.2K subscribers") == "48.2K"
    assert parse_subscriber_count("1.25M subscribers") == "1.25M"

    # Active within 31 days
    for label in ("4 days ago", "3 weeks ago", "1 month ago", "2w •", "1mo", "Streamed 10 days ago"):
        ok, dt, _, age = is_active_within_days(label, max_days=31)
        assert ok is True, f"Expected active for {label}"
        assert dt is not None and age is not None and age <= 31

    recent_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    ok_iso, _, _, age_iso = is_active_within_days(recent_iso, max_days=31)
    assert ok_iso is True and age_iso <= 6

    # Inactive (> 31 days)
    for stale in ("2 months ago", "6 weeks ago", "45 days ago", "1 year ago", "4mo •", "2022-01-10"):
        ok, _, _, age = is_active_within_days(stale, max_days=31)
        assert ok is False, f"Expected inactive for {stale}"
        assert age is not None and age > 31

    sample_yt_json = {
        "contents": [
            {
                "videoRenderer": {
                    "videoId": "abc123active",
                    "title": {"runs": [{"text": "Multifamily Podcast Ep 99"}]},
                    "ownerText": {
                        "runs": [
                            {
                                "text": "Capital Growth Podcast",
                                "navigationEndpoint": {
                                    "browseEndpoint": {"canonicalBaseUrl": "/@CapitalGrowthPodcast"}
                                },
                            }
                        ]
                    },
                    "publishedTimeText": {"simpleText": "5 days ago"},
                    "lengthText": {"simpleText": "42:10"},
                }
            },
            {
                "channelRenderer": {
                    "title": {"simpleText": "Asset Builders Show"},
                    "navigationEndpoint": {"browseEndpoint": {"canonicalBaseUrl": "/@AssetBuildersShow"}},
                    "subscriberCountText": {"simpleText": "115K subscribers"},
                }
            },
        ]
    }
    parsed = _extract_yt_results_from_data(sample_yt_json)
    assert len(parsed) == 2
    assert parsed[0]["published_time"] == "5 days ago"
    assert parsed[0]["age_days"] == 5
    assert parsed[0]["video_url"] == "https://www.youtube.com/watch?v=abc123active"
    assert parsed[1]["subscriber_count"] == "115K"


@pytest.mark.asyncio
async def test_active_filter_skips_old_shows_and_exports_metrics(async_client):
    """Verify inactive (>31d) shows are skipped and Last Upload / Subscribers / Video Link / LinkedIn Links export cleanly."""
    from app.services.export_service import EXCEL_COLUMNS

    async def fake_youtube_search(query: str, max_results: int = 16, sort_by: str = "relevance"):
        return [
            {
                "title": "Dormant Show Old Episode",
                "video_url": "https://www.youtube.com/watch?v=staleold999",
                "channel_name": "Dormant Podcast Network",
                "channel_url": "https://www.youtube.com/@DormantPodcastNetwork",
                "description": "Old episode uploaded long ago.",
                "published_time": "5 months ago",
                "age_days": 150,
                "subscriber_count": "12K",
                "is_channel": False,
            },
            {
                "title": "Active SaaS Founders Podcast Ep 40",
                "video_url": "https://www.youtube.com/watch?v=activeep040",
                "channel_name": "Active SaaS Founders Podcast",
                "channel_url": "https://www.youtube.com/@ActiveSaaSFounders",
                "description": "Hosted by Elena Brooks. Connect on https://www.linkedin.com/in/elena-brooks-host and email elena@saasfounders.example",
                "published_time": "4 days ago",
                "age_days": 4,
                "subscriber_count": "64.5K",
                "is_channel": False,
            },
        ]

    # Pre-seed an active podcast lead directly with subscriber + upload metrics as well as live search test
    with (
        patch("app.services.page_extractor.search_youtube_http", side_effect=fake_youtube_search),
        patch("app.services.page_extractor.search_itunes_podcasts", new=AsyncMock(return_value=[])),
    ):
        start_resp = await async_client.post(
            "/api/v1/agent/start",
            json={
                "instruction": "Find active SaaS podcasts",
                "search_keyword": "SaaS Active Podcast",
                "max_posts": 5,
                "use_browser": False,
            },
        )
        assert start_resp.status_code == 200
        t_id = start_resp.json()["id"]

        leads = []
        try:
            for _ in range(30):
                st = await async_client.get(f"/api/v1/agent/status?task_id={t_id}")
                leads = st.json()["recent_leads"]
                if len(leads) >= 1 and any(l.get("lead_stage") not in (None, "Discovered") for l in leads):
                    break
                await asyncio.sleep(0.25)

            await asyncio.sleep(0.4)
            st_final = await async_client.get(f"/api/v1/agent/status?task_id={t_id}")
            leads = st_final.json()["recent_leads"]
            names = [l["podcast_name"] for l in leads]
            assert any("Active SaaS Founders" in n for n in names)
            assert all("Dormant" not in n for n in names)

            active_lead = next(l for l in leads if "Active SaaS Founders" in l["podcast_name"])
            assert active_lead["subscribers"] == "64.5K"
            assert active_lead["last_upload"] is not None and "4 days ago" in active_lead["last_upload"]
            assert active_lead["video_link"] == "https://www.youtube.com/watch?v=activeep040"

            xlsx_resp = await async_client.get(f"/api/v1/export/excel?research_task_id={t_id}")
            assert xlsx_resp.status_code == 200
            wb = load_workbook(BytesIO(xlsx_resp.content))
            ws = wb["All Leads"]
            headers = [ws.cell(row=1, column=i + 1).value for i in range(len(EXCEL_COLUMNS))]
            for expected_col in ("Last Upload", "Subscribers", "Video Link", "LinkedIn Links"):
                assert expected_col in headers

            sub_idx = headers.index("Subscribers") + 1
            lu_idx = headers.index("Last Upload") + 1
            vid_idx = headers.index("Video Link") + 1
            assert ws.cell(row=2, column=sub_idx).value == "64.5K"
            assert "4 days ago" in str(ws.cell(row=2, column=lu_idx).value)
            assert ws.cell(row=2, column=vid_idx).value == "https://www.youtube.com/watch?v=activeep040"
            assert ws.cell(row=2, column=vid_idx).hyperlink is not None
        finally:
            await async_client.post(f"/api/v1/agent/stop?task_id={t_id}")


@pytest.mark.asyncio
async def test_prompt_analyzer_and_publishing_metrics():
    """Verify prompt filter parsing (topic, region, active window, launch stage, subscribers) & multi-episode metrics."""
    from datetime import datetime, timedelta, timezone
    from app.services.ai_planner import analyze_prompt_deterministically
    from app.services.page_extractor import compute_publishing_metrics

    plan = analyze_prompt_deterministically(
        "Find newly launched B2B SaaS podcasts in UK uploaded in the last 14 days with 5k+ subscribers weekly episodes and founder business emails"
    )
    assert "SaaS" in plan["topic"]
    assert plan["country_code"] == "GB"
    assert plan["active_within_days"] == 14
    assert plan["launch_stage"] == "newly_launched"
    assert plan["min_subscribers"] == 5000
    assert plan["publishing_frequency"] == "Weekly"
    assert plan["podcast_category"] == "Technology & SaaS"
    assert plan["require_email"] is True

    now = datetime.now(timezone.utc)
    weekly_dates = [now - timedelta(days=i * 7 + 2) for i in range(6)]
    m_new = compute_publishing_metrics(weekly_dates, reported_total=6, is_partial_window=False)
    assert m_new["total_episodes"] == 6
    assert m_new["publishing_frequency"] == "Weekly"
    assert m_new["launch_stage"] == "Newly Launched"
    assert m_new["first_episode_date"] is not None
    assert m_new["podcast_launch_date"] == m_new["first_episode_date"]

    old_dates = [now - timedelta(days=i * 7 + 2) for i in range(30)]
    m_est = compute_publishing_metrics(old_dates, reported_total=80, is_partial_window=True)
    assert m_est["total_episodes"] == 80
    assert m_est["launch_stage"] == "Established"


@pytest.mark.asyncio
async def test_lead_first_cloud_qualification_cross_source_dedup_and_full_export(async_client):
    """Verify Cloud Mode qualifies rich leads without pixel frames, separates /in/ profiles from post URLs, deduplicates cross-source, and exports all Section E columns."""
    from app.services.export_service import EXCEL_COLUMNS

    db = SessionLocal()
    try:
        task = ResearchTask(
            user_instruction="Find B2B SaaS podcasts with host emails",
            search_keyword="B2B SaaS Podcast",
            task_status="running",
            progress=10,
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        yt_candidate = {
            "post_url": "https://www.youtube.com/watch?v=cloudsaaS101",
            "post_caption": (
                "Cloud Scale B2B SaaS Podcast Episode 18 hosted by Nathan Carter, CEO at ScaleOps HQ. "
                "Website: https://scaleopshq.example LinkedIn: https://www.linkedin.com/in/nathancarter-ceo "
                "Business inquiries: nathan@scaleopshq.example"
            ),
            "posting_account": "Cloud Scale SaaS Podcast",
            "posting_account_url": "https://www.youtube.com/@CloudScaleSaaSPodcast",
            "video_url": "https://www.youtube.com/watch?v=cloudsaaS101",
            "has_video_element": True,
            "published_label": "3 days ago",
            "last_upload_label": "3 days ago",
            "age_days": 3,
            "subscriber_count": "18.5K",
            "first_episode_date": "2026-09-01",
            "podcast_launch_date": "2026-09-01",
            "latest_episode_date": "2026-12-07",
            "total_episodes": 14,
            "publishing_frequency": "Weekly",
            "launch_stage": "Newly Launched",
            "podcast_category": "Technology & SaaS",
            "contact_page": "https://scaleopshq.example/contact",
            "keywords_matched": ["B2B SaaS Podcast", "podcast"],
            "external_urls": [
                "https://www.youtube.com/@CloudScaleSaaSPodcast",
                "https://www.linkedin.com/in/nathancarter-ceo",
                "https://scaleopshq.example",
            ],
            "comments": [],
            "youtube_channel_url": "https://www.youtube.com/@CloudScaleSaaSPodcast",
            "podcast_name": "Cloud Scale SaaS Podcast",
            "episode_title": "Cloud Scale B2B SaaS Podcast Episode 18",
        }

        res1 = await workflow_manager.process_single_post(
            db=db,
            task_id=task.id,
            post_data=yt_candidate,
            quality_threshold=65,
            frame_paths=[],  # Cloud mode: zero local frames!
            video_meta={"found": True},
            allow_live_browser=False,
            agency_id="default",
            keyword="B2B SaaS Podcast",
        )
        # Lead-first qualification: must qualify rich niche podcast with host + LinkedIn + email without pixel frames!
        assert res1["status"] == "Qualified"
        assert res1["host_name"] == "Nathan Carter"
        assert res1["email"] == "nathan@scaleopshq.example"

        # Same podcast discovered via LinkedIn profile/post -> deduplicates in DB to same canonical LinkedinPost
        li_dup_candidate = {
            "post_url": "https://www.linkedin.com/in/nathancarter-ceo",
            "post_caption": "Nathan Carter hosting Cloud Scale SaaS Podcast on B2B SaaS growth.",
            "posting_account": "Nathan Carter",
            "posting_account_url": "https://www.linkedin.com/in/nathancarter-ceo",
            "host_linkedin_url": "https://www.linkedin.com/in/nathancarter-ceo",
            "video_url": None,
            "has_video_element": True,
            "published_label": "4d",
            "age_days": 4,
            "keywords_matched": ["B2B SaaS Podcast", "podcast"],
            "external_urls": ["https://www.linkedin.com/in/nathancarter-ceo"],
            "comments": [],
            "youtube_channel_url": "https://www.youtube.com/@CloudScaleSaaSPodcast",
            "podcast_name": "Cloud Scale SaaS Podcast",
        }
        res_dup = await workflow_manager.process_single_post(
            db=db,
            task_id=task.id,
            post_data=li_dup_candidate,
            quality_threshold=65,
            frame_paths=[],
            video_meta={"found": True},
            allow_live_browser=False,
            agency_id="default",
            keyword="B2B SaaS Podcast",
        )
        assert res_dup["post_id"] == res1["post_id"]

        leads = query_research_leads(db, research_task_id=task.id, agency_id="default")
        assert len(leads) == 1
        row = leads[0]
        assert row["podcast_launch_date"] == "2026-09-01"
        assert row["first_episode_date"] == "2026-09-01"
        assert row["latest_episode_date"] == "2026-12-07"
        assert row["total_episodes"] == 14
        assert row["publishing_frequency"] == "Weekly"
        assert row["podcast_category"] == "Technology & SaaS"
        assert row["contact_page"] == "https://scaleopshq.example/contact"
        assert row["production_opportunity"] in ("High", "Medium")
        assert row["lead_score"] is not None and row["lead_score"] >= 75
        assert row["linkedin_post_url"] is None  # /in/ profile URL must NOT leak into linkedin_post_url!
        assert row["host_linkedin_url"] == "https://www.linkedin.com/in/nathancarter-ceo"
        assert row["research_source_urls"] is not None and "youtube.com" in row["research_source_urls"]
    finally:
        t_id_saved = task.id
        db.close()

    xlsx_resp = await async_client.get(f"/api/v1/export/excel?research_task_id={t_id_saved}")
    assert xlsx_resp.status_code == 200
    wb = load_workbook(BytesIO(xlsx_resp.content))
    ws = wb["All Leads"]
    headers = [ws.cell(row=1, column=i + 1).value for i in range(len(EXCEL_COLUMNS))]
    for req_col in (
        "Podcast Name",
        "Podcast Launch Date",
        "First Episode Date",
        "Latest Episode Date",
        "Total Episodes",
        "Publishing Frequency",
        "Podcast Category",
        "Host Full Name",
        "Host LinkedIn URL",
        "Host Company",
        "Company Website",
        "Company LinkedIn URL",
        "LinkedIn Post URL",
        "Business Email",
        "Contact Page",
        "YouTube Channel URL",
        "Production Opportunity",
        "Lead Score",
        "Confidence Score",
        "Research Source URLs",
    ):
        assert req_col in headers, f"Missing column {req_col}"
    assert ws.cell(row=2, column=headers.index("Lead Score") + 1).value >= 75
    assert ws.cell(row=2, column=headers.index("Podcast Category") + 1).value == "Technology & SaaS"


@pytest.mark.asyncio
async def test_multi_country_and_subscriber_range_prompt_filtering(async_client):
    """Verify ChatGPT/Claude-grade parsing & enforcement for prompts like 'podcast in us and uk under 30k to 50k subscripers'."""
    from app.services.ai_planner import analyze_prompt_deterministically

    plan = analyze_prompt_deterministically("podcast in us and uk under 30k to 50k subscripers")
    assert plan["country_codes"] == ["US", "GB"]
    assert plan["explicit_regions"] is True
    assert plan["min_subscribers"] == 30000
    assert plan["max_subscribers"] == 50000
    assert plan["strict_subscriber_filter"] is True
    assert any("US" in q or "UK" in q for q in plan["search_queries"])

    plan2 = analyze_prompt_deterministically("saas poadcast 30 to 50k followers in india")
    assert plan2["country_codes"] == ["IN"]
    assert plan2["min_subscribers"] == 30000
    assert plan2["max_subscribers"] == 50000
    assert "SaaS" in plan2["topic"]

    async def fake_yt_range(query: str, max_results: int = 16, sort_by: str = "relevance"):
        return [
            {
                "title": "Tiny Micro Show Ep 1",
                "video_url": "https://www.youtube.com/watch?v=micro12k",
                "channel_name": "Tiny Micro Show",
                "channel_url": "https://www.youtube.com/@TinyMicroShow",
                "description": "Hosted by Mike Tiny. Email: mike@tinymicro.example",
                "published_time": "3 days ago",
                "age_days": 3,
                "subscriber_count": "12K",
                "is_channel": False,
            },
            {
                "title": "Mega Viral Show Ep 200",
                "video_url": "https://www.youtube.com/watch?v=mega12m",
                "channel_name": "Mega Viral Podcast",
                "channel_url": "https://www.youtube.com/@MegaViralPodcast",
                "description": "Hosted by Sarah Mega. Email: sarah@megaviral.example",
                "published_time": "2 days ago",
                "age_days": 2,
                "subscriber_count": "1.2M",
                "is_channel": False,
            },
            {
                "title": "Mumbai Local Business Podcast Ep 10",
                "video_url": "https://www.youtube.com/watch?v=ind40k",
                "channel_name": "Mumbai Business Show",
                "channel_url": "https://www.youtube.com/@MumbaiBizShow",
                "channel_country_code": "IN",
                "description": "Hosted by Rohan Mehta. Email: rohan@mumbaibiz.example",
                "published_time": "5 days ago",
                "age_days": 5,
                "subscriber_count": "40K",
                "is_channel": False,
            },
            {
                "title": "UK Founder Growth Podcast Ep 22",
                "video_url": "https://www.youtube.com/watch?v=uk38k",
                "channel_name": "UK Founder Growth Podcast",
                "channel_url": "https://www.youtube.com/@UKFounderGrowth",
                "channel_country_code": "GB",
                "description": "Hosted by Oliver Grant, Founder at Albion Ventures. Email: oliver@albion.example",
                "published_time": "4 days ago",
                "age_days": 4,
                "subscriber_count": "38.5K",
                "is_channel": False,
            },
        ]

    # Attach channel_country_code directly when present on candidate dict
    with (
        patch("app.services.page_extractor.search_youtube_http", side_effect=fake_yt_range),
        patch("app.services.page_extractor.search_itunes_podcasts", new=AsyncMock(return_value=[])),
    ):
        resp = await async_client.post(
            "/api/v1/agent/start",
            json={
                "instruction": "podcast in us and uk under 30k to 50k subscripers",
                "use_browser": False,
            },
        )
        assert resp.status_code == 200
        tid = resp.json()["id"]
        try:
            leads = []
            for _ in range(30):
                st = await async_client.get(f"/api/v1/agent/status?task_id={tid}")
                leads = st.json()["recent_leads"]
                if len(leads) >= 1 and any(l.get("lead_stage") not in (None, "Discovered") for l in leads):
                    break
                await asyncio.sleep(0.25)

            await asyncio.sleep(0.35)
            st_final = await async_client.get(f"/api/v1/agent/status?task_id={tid}")
            leads = st_final.json()["recent_leads"]
            names = [l["podcast_name"] for l in leads]
            assert any("UK Founder Growth" in n for n in names)
            assert all("Tiny Micro" not in n for n in names)
            assert all("Mega Viral" not in n for n in names)
            assert all("Mumbai" not in n for n in names)
            matched = next(l for l in leads if "UK Founder Growth" in l["podcast_name"])
            assert matched["subscribers"] == "38.5K"
            assert matched["host_full_name"] == "Oliver Grant"
        finally:
            await async_client.post(f"/api/v1/agent/stop?task_id={tid}")


@pytest.mark.asyncio
async def test_invalid_non_podcast_leads_removed_and_deterministic_host_skips_llm(async_client):
    """Non-podcast / off-topic candidates should be excluded from task leads and deterministic hosts skip extra LLM waits."""
    from datetime import datetime, timedelta, timezone

    async def fake_yt_mixed(query: str, max_results: int = 16, sort_by: str = "recent"):
        return [
            {
                "video_id": "junk111",
                "video_url": "https://www.youtube.com/watch?v=junk111",
                "title": "Top 10 House Tours Gameplay #shorts",
                "channel_name": "Random Clips Channel",
                "channel_url": "https://www.youtube.com/@randomclipsdemo",
                "published_label": "1 day ago",
                "published_at": datetime.now(timezone.utc) - timedelta(days=1),
                "age_days": 1,
                "subscriber_count": "25K",
                "duration_label": "0:45",
            },
            {
                "video_id": "offtopic333",
                "video_url": "https://www.youtube.com/watch?v=offtopic333",
                "title": "Standup Comedy Clips Podcast Ep 90",
                "channel_name": "Late Night Comedy Podcast",
                "channel_url": "https://www.youtube.com/@comedyshowdemo",
                "published_label": "1 day ago",
                "published_at": datetime.now(timezone.utc) - timedelta(days=1),
                "age_days": 1,
                "subscriber_count": "45K",
                "channel_country_code": "US",
                "duration_label": "35:00",
            },
            {
                "video_id": "good222",
                "video_url": "https://www.youtube.com/watch?v=good222",
                "title": "US PropTech Founders Podcast Ep 12 hosted by Rachel Monroe (rachel@proptechdemo.example)",
                "channel_name": "US PropTech Founders Podcast",
                "channel_url": "https://www.youtube.com/@proptechfoundersdemo",
                "published_label": "2 days ago",
                "published_at": datetime.now(timezone.utc) - timedelta(days=2),
                "age_days": 2,
                "subscriber_count": "18.2K",
                "channel_country_code": "US",
                "duration_label": "42:10",
            },
        ]

    llm_extract_spy = AsyncMock(return_value={})
    with (
        patch("app.services.page_extractor.search_youtube_http", side_effect=fake_yt_mixed),
        patch("app.services.page_extractor.search_itunes_podcasts", new=AsyncMock(return_value=[])),
        patch("app.services.tavily_search.search_tavily", new=AsyncMock(return_value=[])),
        patch("app.services.research_workflow.ai_planner.extract_podcast_and_host_entities", new=llm_extract_spy),
    ):
        resp = await async_client.post(
            "/api/v1/agent/start",
            json={
                "instruction": "real estate proptech podcast in us",
                "use_browser": False,
            },
        )
        assert resp.status_code == 200
        tid = resp.json()["id"]
        try:
            leads = []
            for _ in range(30):
                st = await async_client.get(f"/api/v1/agent/status?task_id={tid}")
                leads = st.json()["recent_leads"]
                if len(leads) >= 1 and any(l.get("lead_stage") not in (None, "Discovered") for l in leads):
                    break
                await asyncio.sleep(0.2)

            await asyncio.sleep(0.3)
            st_final = await async_client.get(f"/api/v1/agent/status?task_id={tid}")
            leads = st_final.json()["recent_leads"]
            names = [l["podcast_name"] for l in leads]
            assert any("US PropTech Founders" in n for n in names)
            assert all("Random Clips" not in n and "Gameplay" not in n and "Comedy" not in n for n in names)
            assert llm_extract_spy.call_count == 0
        finally:
            await async_client.post(f"/api/v1/agent/stop?task_id={tid}")


@pytest.mark.asyncio
async def test_icp_15_point_usa_uk_podcast_production_prompt_and_export(async_client):
    """Verify full 15-point USA/UK podcast production ICP prompt parsing, 30d/60d counts, Shorts/formats, and export columns."""
    from datetime import datetime, timedelta, timezone
    from app.services.ai_planner import analyze_prompt_deterministically
    from app.services.export_service import EXCEL_COLUMNS
    from app.services.page_extractor import classify_video_format_types, compute_publishing_metrics

    icp_prompt = (
        "Your primary task is to identify active podcast creators, podcast production companies and business podcasts "
        "in the USA and UK that could become potential clients for professional podcast production services. "
        "For every lead, identify: "
        "1. Podcast name, niche and country. "
        "2. YouTube channel URL and subscriber count (between 1,000 and 40,000). "
        "4. Number of videos published in the last 30 and 60 days. "
        "8. Whether they publish YouTube Shorts or other short-form content. "
        "Target the USA and UK, with a subscriber range of 1,000-50,000."
    )
    plan = analyze_prompt_deterministically(icp_prompt)
    assert set(plan["country_codes"]) == {"US", "GB"}
    assert plan["min_subscribers"] == 1000
    assert plan["max_subscribers"] == 50000
    assert plan["topic"] == "Business Podcast"
    assert all("primary task" not in q.lower() for q in plan["search_queries"])

    now = datetime.now(timezone.utc)
    dates = [now - timedelta(days=d) for d in (2, 9, 16, 23, 38, 52, 75)]
    pub_m = compute_publishing_metrics(dates)
    assert pub_m["videos_last_30d"] == 4
    assert pub_m["videos_last_60d"] == 6
    fmt = classify_video_format_types(["Founder Interview Ep 10 with CEO", "Panel Roundtable"], ["45:00", "52:00"], has_shorts=False)
    assert "Full-Length Interviews" in fmt and "Panel Discussions" in fmt

    # Run through DB + Export check
    db = SessionLocal()
    try:
        t = ResearchTask(
            user_instruction=icp_prompt,
            search_keyword=plan["topic"],
            task_status="stopped",
            progress=100,
        )
        db.add(t)
        db.commit()
        db.refresh(t)
        await workflow_manager.process_single_post(
            db=db,
            task_id=t.id,
            post_data={
                "post_url": "https://www.youtube.com/watch?v=icp12345",
                "post_caption": "UK Founders Business Podcast Episode 40 hosted by Oliver Grant, Founder at Grant Advisory. Email: oliver@grantadvisory.example",
                "posting_account": "UK Founders Business Podcast",
                "youtube_channel_url": "https://www.youtube.com/@UKFoundersBiz",
                "video_url": "https://www.youtube.com/watch?v=icp12345",
                "podcast_name": "UK Founders Business Podcast",
                "subscriber_count": "24.5K",
                "channel_country": "United Kingdom",
                "channel_country_code": "GB",
                "videos_last_30d": 4,
                "videos_last_60d": 6,
                "has_youtube_shorts": "No",
                "video_format_types": "Full-Length Interviews",
                "publishing_frequency": "Weekly",
                "podcast_category": "Business & Entrepreneurship",
                "host_linkedin_url": "https://www.linkedin.com/in/oliver-grant-uk",
                "official_website": "https://grantadvisory.example",
                "published_at": now - timedelta(days=2),
                "published_label": "2 days ago",
                "age_days": 2,
                "is_podcast_source": True,
                "keywords_matched": ["business", "podcast"],
            },
            allow_live_browser=False,
            keyword=plan["topic"],
            prompt_plan=plan,
        )
        leads = query_research_leads(db, research_task_id=t.id)
        assert len(leads) == 1
        row = leads[0]
        assert row["country"] == "United Kingdom"
        assert row["videos_last_30d"] == 4
        assert row["videos_last_60d"] == 6
        assert row["has_youtube_shorts"] == "No"
        assert row["video_format_types"] == "Full-Length Interviews"
        assert "Shorts" in row["production_requirements"]

        xlsx = await async_client.get(f"/api/v1/export/excel?research_task_id={t.id}")
        assert xlsx.status_code == 200
        wb = load_workbook(BytesIO(xlsx.content))
        ws = wb["All Leads"]
        headers = [ws.cell(row=1, column=i).value for i in range(1, ws.max_column + 1)]
        for expected_col in ("Country", "Videos (30d)", "Videos (60d)", "Video Format Types", "YouTube Shorts", "Production Requirements"):
            assert expected_col in headers
    finally:
        db.close()
