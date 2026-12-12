from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import inspect
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import AgentActivityLog, AgentMessage, ResearchTask, ResearchTaskLead
from app.db.session import SessionLocal
from app.services.ai_planner import ai_planner
from app.services.browser_controller import BrowserController, browser_controller
from app.services.browser_manager import browser_manager
from app.services.company_researcher import research_host_company
from app.services.contact_discovery import discover_host_contacts
from app.services.host_identifier import HOST_PATTERNS, identify_podcast_host, is_valid_person_name
from app.services.identity_verifier import verify_host_and_contact
from app.services.original_podcast_finder import find_original_podcast, normalize_podcast_show_name
from app.services.research_query import compute_dashboard_statistics
from app.services.page_extractor import (
    build_linkedin_video_search_url,
    build_youtube_search_url,
    canonicalize_url,
    fetch_youtube_channel_metrics,
    is_active_within_days,
    parse_linkedin_posts_from_html,
    parse_subscriber_number,
    parse_upload_date,
    parse_youtube_search_results_from_html,
)
from app.services.persistence import (
    add_evidence,
    upsert_company,
    upsert_contact,
    upsert_host_person,
    upsert_linkedin_post,
    upsert_person_company_role,
    upsert_podcast,
    upsert_quality_assessment,
    upsert_task_lead,
)
from app.services.video_quality import _evaluate_relevance, assess_podcast_video, derive_production_requirements, evaluate_lead_quality_and_opportunity

logger = logging.getLogger(__name__)


class LiveEventBus:
    """In-memory pub/sub for SSE live dashboard updates."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    async def publish(self, event: dict[str, Any]) -> None:
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self._subscribers:
            try:
                if q.full():
                    _ = q.get_nowait()
                q.put_nowait(event)
            except Exception:  # noqa: BLE001
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)


def generate_search_keyword_variations(primary_keyword: str) -> list[str]:
    """Generate dynamic contextual search queries based on the user's chosen topic or niche, avoiding specific brand name repetition."""
    import re
    kw = (primary_keyword or "Real Estate Podcast").strip()
    results = [kw]

    # Clean common typos like 'poadcast' -> 'podcast'
    kw_norm = re.sub(r"\bpoadcasts?\b", "podcast", kw, flags=re.IGNORECASE)
    if kw_norm != kw and kw_norm not in results:
        results.append(kw_norm)

    # Split composite keywords ('X and Y')
    parts = [p.strip() for p in kw_norm.split(" and ") if p.strip()]
    for p in parts:
        if p not in results:
            results.append(p)

    # Check for geographic or regional qualifier (e.g. 'in US', 'in USA', 'US based', 'UK')
    geo_match = re.search(r"\b(in\s+us|in\s+usa|us\s+based|in\s+uk|in\s+canada|in\s+india|in\s+europe)\b", kw_norm, flags=re.IGNORECASE)
    geo_suffix = f" {geo_match.group(0)}" if geo_match else ""

    is_real_estate = any(w in kw_norm.lower() for w in ("real estate", "property", "multifamily", "commercial real estate", "cre", "realtor"))
    if is_real_estate:
        re_defaults = [
            f"Commercial Real Estate Podcast{geo_suffix}",
            f"Multifamily Real Estate Investing Podcast{geo_suffix}",
            f"Residential Real Estate Podcast{geo_suffix}",
            f"Real Estate Host Interview{geo_suffix}",
            f"PropTech and Real Estate Innovation Podcast{geo_suffix}",
            f"Real Estate Broker and Agent Podcast{geo_suffix}",
            f"Real Estate Development Podcast{geo_suffix}",
            f"Real Estate Capital and Financing Show{geo_suffix}",
            f"Industrial Real Estate Podcast{geo_suffix}",
            f"Latest Real Estate Podcast 2026{geo_suffix}",
            f"Top Real Estate Investing Show 2025{geo_suffix}",
            f"Recent Real Estate Episodes{geo_suffix}",
            f"CRE Daily Market Podcast{geo_suffix}",
            f"Real Estate Syndication Podcast{geo_suffix}",
            f"Short Term Rental Investment Podcast{geo_suffix}",
            f"Land and Property Acquisition Podcast{geo_suffix}",
            f"Real Estate Technology Show{geo_suffix}",
            f"New Real Estate Channels{geo_suffix}",
        ]
        for r in re_defaults:
            if r not in results:
                results.append(r)
    else:
        # Build contextual variations based on the user's specific topics/roles
        for p in parts:
            clean = re.sub(r"\b(podcasts?|poadcasts?|shows?)\b", "", p, flags=re.IGNORECASE).strip()
            if not clean:
                continue
            variations = [
                f"{clean} Podcast{geo_suffix}",
                f"Latest {clean} Podcast 2026{geo_suffix}",
                f"Top {clean} Show 2025{geo_suffix}",
                f"{clean} Host Interview{geo_suffix}",
                f"{clean} Founder and Creator Podcast{geo_suffix}",
                f"B2B {clean} Podcast{geo_suffix}",
                f"Independent {clean} Podcast{geo_suffix}",
                f"Weekly {clean} Episodes{geo_suffix}",
                f"New {clean} Podcast Channels{geo_suffix}",
                f"Recent {clean} Talks and Interviews{geo_suffix}",
                f"{clean} Leadership Podcast{geo_suffix}",
                f"{clean} Studio Podcast Show{geo_suffix}",
            ]
            for v in variations:
                if v not in results:
                    results.append(v)

    return results[:30]


def get_cycle_keyword(primary_keyword: str, variations: list[str], cycle_index: int) -> str:
    """Return a fresh search variation for continuous research beyond initial fixed variations."""
    if cycle_index < len(variations):
        return variations[cycle_index]
    import re
    clean_base = re.sub(r"\b(in\s+us|in\s+usa|us\s+based|in\s+uk|in\s+canada|in\s+india|in\s+europe)\b", "", primary_keyword or "Real Estate Podcast", flags=re.IGNORECASE).strip()
    clean_base = re.sub(r"\b(podcasts?|poadcasts?|shows?)\b", "", clean_base, flags=re.IGNORECASE).strip() or "Real Estate"
    modifiers = [
        "New York", "California", "Texas", "Florida", "Chicago", "Miami", "Austin", "Dallas",
        "Atlanta", "Boston", "Seattle", "Phoenix", "Denver", "Founders", "Investors", "Executives",
        "Independent", "Weekly Show", "Host Roundtable", "Video Series", "Insider", "Network",
    ]
    mod = modifiers[(cycle_index - len(variations)) % len(modifiers)]
    return f"{clean_base} {mod} Podcast"


@dataclass
class TaskExecutionContext:
    task_id: int
    search_keyword: str
    agency_id: str = "default"
    bg_task: asyncio.Task[None] | None = None
    resume_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_requested: bool = False
    status: str = "running"


class ResearchWorkflowManager:
    """Orchestrates Jarvis-like autonomous browser research with pause/resume/stop & checkpoints."""

    def __init__(self, browser: BrowserController | None = None) -> None:
        self.browser = browser or browser_controller
        self.events = LiveEventBus()
        self._active_tasks: dict[int, TaskExecutionContext] = {}
        self._latest_task_id: int | None = None
        self._active_task_id: int | None = None
        self._bg_task: asyncio.Task[None] | None = None
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._stop_requested = False
        self._agent_state: str = "idle"

    @property
    def agent_state(self) -> str:
        if any(t.status == "running" for t in self._active_tasks.values()):
            return "running"
        if any(t.status == "paused" for t in self._active_tasks.values()):
            return "paused"
        return self._agent_state

    @property
    def active_task_id(self) -> int | None:
        for t in reversed(list(self._active_tasks.values())):
            if t.status == "running":
                return t.task_id
        return self._latest_task_id or self._active_task_id

    async def _log(
        self,
        task_id: int | None,
        stage: str,
        action: str,
        message: str,
        url: str | None = None,
        level: str = "INFO",
        screenshot_path: str | None = None,
        progress: int | None = None,
    ) -> None:
        db: Session = SessionLocal()
        try:
            entry = AgentActivityLog(
                agency_id="default",
                research_task_id=task_id,
                level=level,
                stage=stage,
                action=action,
                url=url,
                message=message,
                screenshot_path=screenshot_path,
            )
            db.add(entry)
            if task_id is not None:
                task = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if task:
                    entry.agency_id = task.agency_id
                    task.current_stage = stage
                    if url is not None:
                        task.current_url = url
                    if progress is not None:
                        task.progress = max(0, min(100, progress))
            db.commit()
        finally:
            db.close()

        await self.events.publish(
            {
                "type": "activity",
                "task_id": task_id,
                "agent_state": self._agent_state,
                "level": level,
                "stage": stage,
                "action": action,
                "url": url,
                "message": message,
                "screenshot_path": screenshot_path,
                "progress": progress,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    async def _checkpoint(self, task_id: int, checkpoint_data: dict[str, Any]) -> None:
        db: Session = SessionLocal()
        try:
            task = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
            if task:
                task.checkpoint_data = checkpoint_data
                db.commit()
        finally:
            db.close()

    async def _wait_if_paused(self, task_id: int, ctx: TaskExecutionContext | None = None) -> bool:
        """Returns False if stop was requested while paused."""
        if ctx is None:
            ctx = self._active_tasks.get(task_id)
        is_stopped = (ctx.stop_requested if ctx else False) or self._stop_requested
        if is_stopped:
            return False

        resume_evt = ctx.resume_event if ctx else self._resume_event
        if not resume_evt.is_set():
            if ctx:
                ctx.status = "paused"
            self._agent_state = "paused"
            db = SessionLocal()
            try:
                t = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if t:
                    t.task_status = "paused"
                    db.commit()
            finally:
                db.close()

            await self._log(
                task_id,
                "paused",
                "wait",
                "Research paused: waiting for authentication or user resume. (Click Resume to continue).",
            )

            # Wait loop: checks for user Resume click, Stop click, or auto-detects login completion
            while not resume_evt.is_set() and not ((ctx.stop_requested if ctx else False) or self._stop_requested):
                try:
                    await asyncio.wait_for(resume_evt.wait(), timeout=3.0)
                    break
                except asyncio.TimeoutError:
                    try:
                        auth = await self.browser.check_platform_auth("linkedin")
                        if auth.get("status") == "Logged In":
                            await self._log(
                                task_id,
                                "access_gate",
                                "authenticated",
                                "LinkedIn login detected! Resuming research automatically...",
                            )
                            resume_evt.set()
                            break
                    except Exception:  # noqa: BLE001
                        pass

            curr_stopped = (ctx.stop_requested if ctx else False) or self._stop_requested
            if not curr_stopped:
                if ctx:
                    ctx.status = "running"
                self._agent_state = "running"
                db = SessionLocal()
                try:
                    t = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                    if t:
                        t.task_status = "running"
                        db.commit()
                finally:
                    db.close()
                await self._log(task_id, "resumed", "resume", "Resuming research from saved checkpoint.")
        return not ((ctx.stop_requested if ctx else False) or self._stop_requested)

    async def start_task(
        self,
        instruction: str,
        search_keyword: str | None = None,
        max_posts: int | None = None,
        quality_threshold: int | None = None,
        use_browser: bool = True,
        agency_id: str = "default",
        prompt_plan: dict[str, Any] | None = None,
    ) -> ResearchTask:
        settings = get_settings()
        if prompt_plan is None:
            prompt_plan = await ai_planner.analyze_prompt_requirements(
                instruction or search_keyword or settings.default_search_keyword
            )
        keyword = (
            (search_keyword.strip() if search_keyword and search_keyword.strip() else None)
            or prompt_plan.get("topic")
            or settings.default_search_keyword
        )
        keyword = str(keyword).strip() or "Real Estate Podcast"
        limit = max_posts or settings.max_posts_per_run
        threshold = quality_threshold if quality_threshold is not None else settings.quality_threshold

        db: Session = SessionLocal()
        try:
            task = ResearchTask(
                agency_id=agency_id,
                user_instruction=instruction,
                search_keyword=keyword,
                task_status="pending",
                current_stage="queued",
                progress=0,
                max_posts=limit,
                quality_threshold=threshold,
                checkpoint_data={"stage": "init", "processed_urls": [], "prompt_plan": prompt_plan},
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            task_id = task.id
        finally:
            db.close()

        ctx = TaskExecutionContext(
            task_id=task_id,
            search_keyword=keyword,
            agency_id=agency_id,
            stop_requested=False,
            status="running",
        )
        ctx.resume_event.set()
        self._active_tasks[task_id] = ctx
        self._latest_task_id = task_id
        self._active_task_id = task_id
        self._stop_requested = False
        self._agent_state = "running"

        bg = asyncio.create_task(self._execute_task(task_id, use_browser=use_browser, ctx=ctx))
        ctx.bg_task = bg
        self._bg_task = bg
        return task

    async def pause_task(self, task_id: int | None = None) -> bool:
        if task_id is not None:
            ctx = self._active_tasks.get(task_id)
            if ctx and ctx.status == "running":
                ctx.resume_event.clear()
                ctx.status = "paused"
                db = SessionLocal()
                try:
                    t = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                    if t:
                        t.task_status = "paused"
                        db.commit()
                finally:
                    db.close()
                await self._log(task_id, "paused", "pause", f"Task #{task_id} paused.")
                return True
            return False

        paused_any = False
        for tid, ctx in list(self._active_tasks.items()):
            if ctx.status == "running":
                ctx.resume_event.clear()
                ctx.status = "paused"
                paused_any = True
                db = SessionLocal()
                try:
                    t = db.query(ResearchTask).filter(ResearchTask.id == tid).first()
                    if t:
                        t.task_status = "paused"
                        db.commit()
                finally:
                    db.close()
                await self._log(tid, "paused", "pause", f"Task #{tid} paused.")
        if paused_any:
            self._resume_event.clear()
            self._agent_state = "paused"
        elif self._active_task_id is not None:
            self._resume_event.clear()
            self._agent_state = "paused"
            return True
        return paused_any

    async def resume_task(self, task_id: int | None = None) -> bool:
        if task_id is not None:
            ctx = self._active_tasks.get(task_id)
            if ctx and ctx.status == "paused":
                ctx.status = "running"
                ctx.resume_event.set()
                db = SessionLocal()
                try:
                    t = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                    if t:
                        t.task_status = "running"
                        db.commit()
                finally:
                    db.close()
                await self._log(task_id, "resumed", "resume", f"Task #{task_id} resumed.")
                return True
            return False

        resumed_any = False
        for tid, ctx in list(self._active_tasks.items()):
            if ctx.status == "paused":
                ctx.status = "running"
                ctx.resume_event.set()
                resumed_any = True
                db = SessionLocal()
                try:
                    t = db.query(ResearchTask).filter(ResearchTask.id == tid).first()
                    if t:
                        t.task_status = "running"
                        db.commit()
                finally:
                    db.close()
                await self._log(tid, "resumed", "resume", f"Task #{tid} resumed.")
        if resumed_any:
            self._resume_event.set()
            self._agent_state = "running"
        elif self._active_task_id is not None:
            self._resume_event.set()
            self._agent_state = "running"
            return True
        return resumed_any

    async def stop_task(self, task_id: int | None = None) -> bool:
        if task_id is not None:
            ctx = self._active_tasks.get(task_id)
            agency_id = "default"
            if ctx:
                agency_id = ctx.agency_id
                ctx.stop_requested = True
                ctx.status = "stopped"
                ctx.resume_event.set()
                if ctx.bg_task and not ctx.bg_task.done():
                    ctx.bg_task.cancel()

            db = SessionLocal()
            updated_db = False
            try:
                t = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if t:
                    agency_id = t.agency_id
                    if t.task_status in ("running", "paused", "pending") or ctx is not None:
                        t.task_status = "stopped"
                        t.current_stage = "stopped"
                        t.completed_at = datetime.now(timezone.utc)
                        db.commit()
                        updated_db = True
            finally:
                db.close()

            if ctx is not None or updated_db:
                await self._log(task_id, "stopped", "stop", f"Task #{task_id} stopped by user.")
                if not any(t.status == "running" for t in self._active_tasks.values()):
                    self._agent_state = "idle"
                try:
                    from app.api.v1.agent import invalidate_agent_cache
                    invalidate_agent_cache(agency_id)
                except Exception:
                    pass
                await self.events.publish({"type": "task_stopped", "task_id": task_id})
                return True
            return False

        stopped_any = False
        self._stop_requested = True
        self._resume_event.set()
        for tid, ctx in list(self._active_tasks.items()):
            ctx.stop_requested = True
            ctx.status = "stopped"
            ctx.resume_event.set()
            if ctx.bg_task and not ctx.bg_task.done():
                ctx.bg_task.cancel()
            stopped_any = True
            db = SessionLocal()
            try:
                t = db.query(ResearchTask).filter(ResearchTask.id == tid).first()
                if t:
                    t.task_status = "stopped"
                    t.current_stage = "stopped"
                    t.completed_at = datetime.now(timezone.utc)
                    db.commit()
            finally:
                db.close()
            await self._log(tid, "stopped", "stop", f"Task #{tid} stopped by user.")
            await self.events.publish({"type": "task_stopped", "task_id": tid})
        self._agent_state = "idle"
        return stopped_any or (self._active_task_id is not None)

    async def _publish_lead_event(self, event_type: str, task_id: int, agency_id: str, **extra: Any) -> None:
        try:
            from app.api.v1.agent import invalidate_agent_cache
            invalidate_agent_cache(agency_id)
        except Exception:
            pass
        await self.events.publish({"type": event_type, "task_id": task_id, **extra})

    async def process_single_post(
        self,
        db: Session,
        task_id: int,
        post_data: dict[str, Any],
        quality_threshold: int = 65,
        frame_paths: list[str] | None = None,
        video_meta: dict[str, Any] | None = None,
        audio_accessible: bool = False,
        allow_live_browser: bool = True,
        agency_id: str = "default",
        browser: Any = None,
        stop_requested: bool = False,
        keyword: str | None = None,
        prompt_plan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute Modules 3 -> 8 progressively for a single discovered podcast post."""
        ctx = self._active_tasks.get(task_id)

        def is_stopped() -> bool:
            return bool(stop_requested or (ctx.stop_requested if ctx else False) or (ctx is None and self._stop_requested))

        if is_stopped():
            return {"status": "Stopped", "is_new": False}

        active_b = browser or self.browser
        post, is_new = upsert_linkedin_post(db, task_id, post_data, agency_id=agency_id)
        add_evidence(
            db,
            task_id,
            "linkedin_post",
            post.id,
            post.post_url,
            "LinkedIn Post",
            f"Caption: {post.post_caption[:400]} | Account: {post.posting_account}",
            agency_id=agency_id,
        )

        # Stage 1 (Discovered): Persist initial podcast & task association right away so lead appears immediately
        initial_pod_name = normalize_podcast_show_name(
            post_data.get("podcast_name"),
            caption=post.post_caption,
            episode_title=post_data.get("episode_title"),
            posting_account=post.posting_account,
        )
        initial_orig_url = post_data.get("video_url") or post_data.get("official_website") or post_data.get("post_url")
        initial_podcast = upsert_podcast(
            db=db,
            linkedin_post_id=post.id,
            host_id=None,
            podcast_name=initial_pod_name,
            episode_title=post_data.get("episode_title"),
            original_podcast_url=initial_orig_url,
            youtube_channel_name=post.posting_account,
            youtube_channel_url=post_data.get("youtube_channel_url"),
            discovery_method="stream_discovery",
            confidence_score=40,
            manual_review_required=True,
            research_notes="Discovered podcast; queued for quality and host research.",
            agency_id=agency_id,
        )
        upsert_task_lead(
            db=db,
            research_task_id=task_id,
            linkedin_post_id=post.id,
            podcast_id=initial_podcast.id,
            lead_stage="Discovered",
            agency_id=agency_id,
        )
        db.commit()
        await self._publish_lead_event("lead_discovered", task_id, agency_id, podcast_id=initial_podcast.id, channel=initial_pod_name, lead_stage="Discovered")

        if is_stopped():
            return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Stopped", "is_new": is_new}

        # Stage 2 (Module 3 — Video Quality Assessment)
        frames = frame_paths or []
        v_meta = video_meta or {"found": bool(post.video_url)}
        if allow_live_browser and not frames and post.post_url and getattr(active_b, "is_active", False):
            try:
                nav = await active_b.open_url(post.post_url, screenshot_label=f"post_{post.id}")
                if nav.success and (not nav.gate or not nav.gate.restricted):
                    cap = await active_b.capture_video_frames(max_frames=2)
                    frames = cap.get("frame_paths", [])
                    v_meta = cap.get("video_meta", {})
                    audio_accessible = cap.get("audio_accessible", False)
            except Exception as b_err:
                logger.debug("Frame capture skipped or failed: %s", b_err)

        qa_res = await assess_podcast_video(
            caption=post.post_caption,
            frame_paths=frames,
            video_meta=v_meta,
            audio_accessible=audio_accessible,
            quality_threshold=quality_threshold,
            keyword=keyword,
        )
        qa = upsert_quality_assessment(
            db=db,
            linkedin_post_id=post.id,
            video_score=qa_res.video_score,
            video_quality=qa_res.video_quality,
            audio_quality=qa_res.audio_quality,
            lighting=qa_res.lighting,
            setup_quality=qa_res.setup_quality,
            content_relevance=qa_res.content_relevance,
            qualification_status=qa_res.qualification_status,
            assessment_notes=qa_res.assessment_notes,
            frame_paths=qa_res.frame_paths,
            audio_inspected=qa_res.audio_inspected,
            agency_id=agency_id,
        )

        # Commit QA before network awaits so SQLite never holds an open write lock across async calls
        db.commit()

        # Reject early ONLY if content is not a podcast (or explicit captured video frames failed badly)
        if not qa_res.is_podcast or (bool(frames) and qa.qualification_status == "Rejected"):
            upsert_task_lead(
                db=db,
                research_task_id=task_id,
                linkedin_post_id=post.id,
                podcast_id=initial_podcast.id,
                lead_stage="Rejected",
                agency_id=agency_id,
            )
            db.commit()
            await self._publish_lead_event("lead_updated", task_id, agency_id, podcast_id=initial_podcast.id, lead_stage="Rejected")
            return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Rejected", "is_new": is_new}

        if is_stopped():
            return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Stopped", "is_new": is_new}

        # Extract podcast & host AI reasoning only when deterministic signals lack a clear host (bounded 4.5s)
        det_host = (post_data.get("rss_host_name") or "").strip()
        if not det_host:
            acct_url = (post.posting_account_url or "").lower()
            if "/in/" in acct_url and is_valid_person_name(post.posting_account or ""):
                det_host = (post.posting_account or "").strip()
        if not det_host:
            cap_text = post.post_caption or ""
            for pat in HOST_PATTERNS:
                m_h = pat.search(cap_text)
                if m_h and is_valid_person_name(m_h.group(1)):
                    det_host = m_h.group(1).strip()
                    break
        if det_host:
            ai_entities = {
                "podcast_name": post_data.get("podcast_name") or initial_podcast.podcast_name,
                "host_name": det_host,
                "company_name": None,
                "confidence": 85,
            }
        else:
            comments_text = "\n".join(post_data.get("comments") or [])
            try:
                ai_entities = await asyncio.wait_for(
                    ai_planner.extract_podcast_and_host_entities(
                        post.post_caption, post.posting_account, comments_text
                    ),
                    timeout=4.5,
                )
            except asyncio.TimeoutError:
                ai_entities = {}

        # Stage 3: Original Podcast Discovery + Host Identification (bounded timeout)
        try:
            orig_res = await asyncio.wait_for(
                find_original_podcast(
                    post_data=post_data,
                    ai_entities=ai_entities,
                    browser=active_b if allow_live_browser else None,
                    allow_live_search=allow_live_browser,
                ),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            from app.services.original_podcast_finder import OriginalPodcastResult
            orig_res = OriginalPodcastResult(
                podcast_name=initial_pod_name,
                episode_title=post_data.get("episode_title"),
                original_podcast_url=post_data.get("video_url") or post_data.get("post_url"),
                youtube_channel_name=post.posting_account,
                youtube_channel_url=post_data.get("youtube_channel_url"),
                discovery_method="timeout_fallback",
                confidence_score=55,
                manual_review_required=True,
                research_notes="Original podcast lookup timed out; kept discovered source links.",
                evidence_urls=[u for u in (post_data.get("post_url"), post_data.get("youtube_channel_url")) if u],
            )

        # Enrich YouTube subscriber count, last upload, latest video link, & LinkedIn links if newly resolved
        if (
            get_settings().environment != "test"
            and orig_res.youtube_channel_url
            and (not post.published_at or not (post.raw_metadata or {}).get("subscriber_count") or not post.video_url)
        ):
            try:
                yt_metrics = await asyncio.wait_for(
                    fetch_youtube_channel_metrics(
                        orig_res.youtube_channel_url,
                        video_url=post.video_url or (
                            orig_res.original_podcast_url
                            if orig_res.original_podcast_url and "watch?v=" in orig_res.original_podcast_url
                            else None
                        ),
                    ),
                    timeout=5.5,
                )
                meta_copy = dict(post.raw_metadata or {})
                if yt_metrics.get("subscriber_count"):
                    meta_copy["subscriber_count"] = yt_metrics["subscriber_count"]
                if yt_metrics.get("last_upload_at"):
                    post.published_at = yt_metrics["last_upload_at"]
                    meta_copy["last_upload_iso"] = yt_metrics["last_upload_at"].isoformat()
                if yt_metrics.get("last_upload_label"):
                    post.published_label = yt_metrics["last_upload_label"]
                    meta_copy["last_upload_label"] = yt_metrics["last_upload_label"]
                if yt_metrics.get("latest_video_url") and not post.video_url:
                    post.video_url = yt_metrics["latest_video_url"]
                    meta_copy["latest_video_url"] = yt_metrics["latest_video_url"]
                    if not orig_res.original_podcast_url:
                        orig_res.original_podcast_url = yt_metrics["latest_video_url"]
                if yt_metrics.get("linkedin_urls"):
                    li_list = list(dict.fromkeys([*(meta_copy.get("linkedin_urls") or []), *yt_metrics["linkedin_urls"]]))
                    meta_copy["linkedin_urls"] = li_list
                    ext_list = list(dict.fromkeys([*(post_data.get("external_urls") or []), *yt_metrics["linkedin_urls"]]))
                    post_data["external_urls"] = ext_list
                for rk in (
                    "first_episode_date",
                    "podcast_launch_date",
                    "latest_episode_date",
                    "total_episodes",
                    "publishing_frequency",
                    "consistency_score",
                    "launch_stage",
                    "podcast_category",
                    "channel_country",
                    "channel_country_code",
                    "videos_last_30d",
                    "videos_last_60d",
                    "has_youtube_shorts",
                    "video_format_types",
                ):
                    if yt_metrics.get(rk) is not None and not meta_copy.get(rk):
                        meta_copy[rk] = yt_metrics[rk]
                        post_data[rk] = yt_metrics[rk]
                if yt_metrics.get("latest_episode_title") and (
                    not orig_res.episode_title or "Official Show" in orig_res.episode_title
                ):
                    orig_res.episode_title = yt_metrics["latest_episode_title"]
                if yt_metrics.get("emails"):
                    post_data["rss_emails"] = list(dict.fromkeys([*(post_data.get("rss_emails") or []), *yt_metrics["emails"]]))
                if yt_metrics.get("host_candidate") and not post_data.get("rss_host_name"):
                    post_data["rss_host_name"] = yt_metrics["host_candidate"]
                post.raw_metadata = meta_copy
                db.flush()
            except Exception as enrich_err:
                logger.debug("Post channel enrichment notice: %s", enrich_err)

        # Post-enrichment prompt filter check (for LinkedIn/RSS leads whose YouTube channel/subscribers just resolved)
        if prompt_plan:
            p_min_sub = prompt_plan.get("min_subscribers")
            p_max_sub = prompt_plan.get("max_subscribers")
            p_strict_sub = bool(prompt_plan.get("strict_subscriber_filter") or p_min_sub is not None or p_max_sub is not None)
            p_explicit_reg = bool(prompt_plan.get("explicit_regions"))
            p_countries = [str(c).upper() for c in (prompt_plan.get("country_codes") or [prompt_plan.get("country_code") or "US"])]
            eff_sub_str = (post.raw_metadata or {}).get("subscriber_count") or post_data.get("subscriber_count")
            eff_sub_num = parse_subscriber_number(eff_sub_str)
            eff_ctry_code = ((post.raw_metadata or {}).get("channel_country_code") or post_data.get("channel_country_code") or "").upper()

            filter_reason = None
            if p_min_sub is not None and eff_sub_num is not None and eff_sub_num < int(p_min_sub):
                filter_reason = f"Subscribers ({eff_sub_str}) below minimum {int(p_min_sub):,}"
            elif p_max_sub is not None and eff_sub_num is not None and eff_sub_num > int(p_max_sub):
                filter_reason = f"Subscribers ({eff_sub_str}) above maximum {int(p_max_sub):,}"
            elif p_strict_sub and eff_sub_num is None and get_settings().environment != "test":
                filter_reason = "Subscriber count unavailable for strict subscriber-range prompt"
            elif p_explicit_reg and eff_ctry_code and eff_ctry_code not in p_countries:
                filter_reason = f"Channel country ({eff_ctry_code}) outside requested regions {','.join(p_countries)}"

            if filter_reason:
                upsert_task_lead(
                    db=db,
                    research_task_id=task_id,
                    linkedin_post_id=post.id,
                    podcast_id=initial_podcast.id,
                    lead_stage="FilteredOut",
                    agency_id=agency_id,
                )
                db.commit()
                await self._publish_lead_event("lead_updated", task_id, agency_id, podcast_id=initial_podcast.id, lead_stage="FilteredOut")
                return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Rejected", "reason": filter_reason, "is_new": is_new}

        try:
            host_res = await asyncio.wait_for(
                identify_podcast_host(
                    post_data=post_data,
                    podcast_name=orig_res.podcast_name,
                    ai_entities=ai_entities,
                    browser=active_b if allow_live_browser else None,
                ),
                timeout=4.5,
            )
        except asyncio.TimeoutError:
            from app.services.host_identifier import HostIdentificationResult
            host_res = HostIdentificationResult(
                host_name=det_host or None,
                host_role="Podcast Host",
                host_linkedin_url=post_data.get("host_linkedin_url"),
                associated_company=None,
                confidence_score=60 if det_host else 25,
                manual_review_required=not bool(det_host),
                evidence_urls=[],
                notes="Host identification timed out; used available metadata.",
            )

        host_person = None
        if host_res.host_name and is_valid_person_name(host_res.host_name, orig_res.podcast_name):
            host_person = upsert_host_person(
                db=db,
                full_name=host_res.host_name,
                linkedin_url=host_res.host_linkedin_url,
                designation=host_res.host_role,
                identity_status="Unverified",
                confidence_score=host_res.confidence_score,
                manual_review_required=host_res.manual_review_required,
                notes=host_res.notes,
                agency_id=agency_id,
            )
            podcast = upsert_podcast(
                db=db,
                linkedin_post_id=post.id,
                host_id=host_person.id,
                podcast_name=orig_res.podcast_name,
                episode_title=orig_res.episode_title,
                original_podcast_url=orig_res.original_podcast_url,
                youtube_channel_name=orig_res.youtube_channel_name,
                youtube_channel_url=orig_res.youtube_channel_url,
                discovery_method=orig_res.discovery_method,
                confidence_score=orig_res.confidence_score,
                manual_review_required=orig_res.manual_review_required,
                research_notes=orig_res.research_notes,
                agency_id=agency_id,
            )
        db.commit()

        if is_stopped():
            return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Stopped", "is_new": is_new}

        # Stage 4: Host Company Research (never invent a company name when none is found; bounded 4.5s)
        try:
            comp_res = await asyncio.wait_for(
                research_host_company(
                    host_name=host_res.host_name,
                    host_linkedin_url=host_res.host_linkedin_url,
                    initial_company_name=host_res.associated_company,
                    post_external_urls=post_data.get("external_urls"),
                    browser=active_b if allow_live_browser else None,
                    allow_live_browser=allow_live_browser,
                    podcast_name=orig_res.podcast_name,
                    discovered_emails=post_data.get("rss_emails"),
                ),
                timeout=4.5,
            )
        except asyncio.TimeoutError:
            from app.services.company_researcher import HostCompanyResearchResult
            comp_res = HostCompanyResearchResult(
                company_name=host_res.associated_company,
                company_linkedin_url=None,
                official_website=post_data.get("official_website"),
                company_location=None,
                host_designation=host_res.host_role,
                host_linkedin_url=host_res.host_linkedin_url,
                relationship_status="Unverified",
                evidence_urls=[],
                notes="Company lookup timed out; kept available website/company fields.",
            )

        company_obj = None
        effective_company_name = comp_res.company_name
        if effective_company_name:
            clean_c = effective_company_name.strip()
            if clean_c.lower().startswith(("http://", "https://", "/")) or "www." in clean_c.lower():
                effective_company_name = None
        if effective_company_name:
            company_obj = upsert_company(
                db=db,
                company_name=effective_company_name,
                linkedin_url=comp_res.company_linkedin_url,
                website=comp_res.official_website,
                location=comp_res.company_location,
                agency_id=agency_id,
            )
            for ev_url in comp_res.evidence_urls:
                add_evidence(
                    db, task_id, "company", company_obj.id, ev_url, "Company Research", comp_res.notes, agency_id=agency_id
                )
            if host_person:
                upsert_person_company_role(
                    db=db,
                    person_id=host_person.id,
                    company_id=company_obj.id,
                    designation=comp_res.host_designation or host_res.host_role,
                    relationship_status=comp_res.relationship_status,
                    evidence_url=comp_res.company_linkedin_url or comp_res.host_linkedin_url,
                    agency_id=agency_id,
                )
        db.commit()

        if is_stopped():
            return {"post_id": post.id, "podcast_id": initial_podcast.id, "status": "Stopped", "is_new": is_new}

        # Stage 5: Host Contact Discovery & Cross-Source Verification (bounded 5.0s)
        try:
            contacts_found = await asyncio.wait_for(
                discover_host_contacts(
                    post_data=post_data,
                    host_name=host_res.host_name,
                    host_linkedin_url=comp_res.host_linkedin_url or host_res.host_linkedin_url,
                    company_name=comp_res.company_name,
                    official_website=comp_res.official_website,
                    youtube_channel_url=orig_res.youtube_channel_url,
                    browser=active_b if allow_live_browser else None,
                    allow_live_browser=allow_live_browser,
                ),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            contacts_found = []

        primary_contact = contacts_found[0] if contacts_found else None

        # If contact discovery revealed a custom-domain email/website and company is still missing, resolve company from that domain
        if not effective_company_name and (
            (primary_contact and primary_contact.email)
            or (primary_contact and primary_contact.official_website)
        ):
            extra_emails = [primary_contact.email] if (primary_contact and primary_contact.email) else []
            extra_urls = [primary_contact.official_website] if (primary_contact and primary_contact.official_website) else []
            try:
                backfill_comp = await asyncio.wait_for(
                    research_host_company(
                        host_name=host_res.host_name,
                        host_linkedin_url=comp_res.host_linkedin_url or host_res.host_linkedin_url,
                        initial_company_name=None,
                        post_external_urls=extra_urls,
                        allow_live_browser=False,
                        podcast_name=orig_res.podcast_name,
                        discovered_emails=extra_emails,
                    ),
                    timeout=3.5,
                )
                if backfill_comp.company_name:
                    effective_company_name = backfill_comp.company_name
                    comp_res.company_name = backfill_comp.company_name
                    if backfill_comp.official_website and not comp_res.official_website:
                        comp_res.official_website = backfill_comp.official_website
                    if backfill_comp.company_linkedin_url and not comp_res.company_linkedin_url:
                        comp_res.company_linkedin_url = backfill_comp.company_linkedin_url
                    if backfill_comp.host_linkedin_url and not comp_res.host_linkedin_url:
                        comp_res.host_linkedin_url = backfill_comp.host_linkedin_url
                    company_obj = upsert_company(
                        db=db,
                        company_name=effective_company_name,
                        linkedin_url=comp_res.company_linkedin_url,
                        website=comp_res.official_website,
                        location=comp_res.company_location,
                        agency_id=agency_id,
                    )
                    db.commit()
            except Exception:
                pass

        ver = verify_host_and_contact(
            host_name=host_res.host_name,
            host_linkedin_url=comp_res.host_linkedin_url or host_res.host_linkedin_url,
            company_name=comp_res.company_name,
            official_website=comp_res.official_website or (primary_contact.official_website if primary_contact else None),
            youtube_channel_url=orig_res.youtube_channel_url,
            email=primary_contact.email if primary_contact else None,
            email_category=primary_contact.email_category if primary_contact else "unknown",
            contact_source_type=primary_contact.source_type if primary_contact else None,
            host_confidence=host_res.confidence_score,
        )

        effective_host_name = host_res.host_name
        if not effective_host_name and contacts_found:
            for c in contacts_found:
                if getattr(c, "discovered_host", None) and is_valid_person_name(c.discovered_host, orig_res.podcast_name):
                    effective_host_name = c.discovered_host
                    break

        if effective_host_name and is_valid_person_name(effective_host_name, orig_res.podcast_name):
            host_person = upsert_host_person(
                db=db,
                full_name=effective_host_name,
                linkedin_url=comp_res.host_linkedin_url or host_res.host_linkedin_url,
                designation=comp_res.host_designation or host_res.host_role,
                location=comp_res.company_location,
                identity_status=ver.identity_status,
                confidence_score=max(ver.confidence_score, host_res.confidence_score),
                manual_review_required=ver.manual_review_required or host_res.manual_review_required,
                notes=f"{host_res.notes} | {ver.notes}",
                agency_id=agency_id,
            )
            for ev_url in host_res.evidence_urls:
                add_evidence(
                    db, task_id, "person", host_person.id, ev_url, "Host Discovery", host_res.notes, agency_id=agency_id
                )

        if host_person and company_obj:
            upsert_person_company_role(
                db=db,
                person_id=host_person.id,
                company_id=company_obj.id,
                designation=comp_res.host_designation or host_res.host_role,
                relationship_status=comp_res.relationship_status,
                evidence_url=comp_res.company_linkedin_url or comp_res.host_linkedin_url,
                agency_id=agency_id,
            )

        podcast = upsert_podcast(
            db=db,
            linkedin_post_id=post.id,
            host_id=host_person.id if host_person else None,
            podcast_name=orig_res.podcast_name,
            episode_title=orig_res.episode_title,
            original_podcast_url=orig_res.original_podcast_url,
            youtube_channel_name=orig_res.youtube_channel_name,
            youtube_channel_url=orig_res.youtube_channel_url,
            discovery_method=orig_res.discovery_method,
            confidence_score=orig_res.confidence_score,
            manual_review_required=orig_res.manual_review_required or ver.manual_review_required,
            research_notes=orig_res.research_notes,
            agency_id=agency_id,
        )
        for ev_url in orig_res.evidence_urls:
            add_evidence(
                db, task_id, "podcast", podcast.id, ev_url, "Podcast Discovery", orig_res.research_notes, agency_id=agency_id
            )

        for c in contacts_found:
            contact_status = ver.contact_status if c.email else "Unverified"
            c_obj = upsert_contact(
                db=db,
                person_id=host_person.id if host_person else None,
                podcast_id=podcast.id,
                email=c.email,
                email_category=c.email_category,
                phone=c.phone,
                official_website=c.official_website or comp_res.official_website,
                contact_page=c.contact_page,
                verification_status=contact_status,
                confidence_score=max(c.confidence_score, ver.confidence_score if c.email else 0),
                research_notes=c.notes,
                source_type=c.source_type,
                source_url=c.source_url,
                discovery_method=c.discovery_method,
                agency_id=agency_id,
            )
            if c.source_url:
                add_evidence(db, task_id, "contact", c_obj.id, c.source_url, c.source_type, c.notes, agency_id=agency_id)

        # Consolidate all verified LinkedIn & video links + Lead Score / Production Opportunity
        final_meta = dict(post.raw_metadata or {})
        li_collected = [u for u in (final_meta.get("linkedin_urls") or []) if u]
        for cand_li in (
            *(post_data.get("linkedin_urls") or []),
            post.post_url if (post.post_url and "linkedin.com" in post.post_url.lower()) else None,
            comp_res.host_linkedin_url or host_res.host_linkedin_url,
            comp_res.company_linkedin_url,
        ):
            if cand_li:
                c_li = canonicalize_url(cand_li) or cand_li
                if c_li not in li_collected:
                    li_collected.append(c_li)
        if li_collected:
            final_meta["linkedin_urls"] = li_collected
        if post.video_url and not final_meta.get("latest_video_url"):
            final_meta["latest_video_url"] = post.video_url
        if primary_contact and primary_contact.contact_page and not final_meta.get("contact_page"):
            final_meta["contact_page"] = primary_contact.contact_page

        for rk in (
            "first_episode_date",
            "podcast_launch_date",
            "latest_episode_date",
            "total_episodes",
            "publishing_frequency",
            "consistency_score",
            "launch_stage",
            "podcast_category",
            "channel_country",
            "channel_country_code",
            "videos_last_30d",
            "videos_last_60d",
            "has_youtube_shorts",
            "video_format_types",
        ):
            if post_data.get(rk) is not None and not final_meta.get(rk):
                final_meta[rk] = post_data[rk]

        eff_host_li = (
            comp_res.host_linkedin_url
            or host_res.host_linkedin_url
            or next((u for u in li_collected if "linkedin.com/in/" in u.lower()), None)
        )
        if host_person and not host_person.linkedin_url and eff_host_li:
            host_person.linkedin_url = eff_host_li
        eff_website = comp_res.official_website or (primary_contact.official_website if primary_contact else None)
        eff_email = primary_contact.email if primary_contact else None
        eff_contact_page = final_meta.get("contact_page") or (primary_contact.contact_page if primary_contact else None)
        eff_age_days = post_data.get("age_days")
        if eff_age_days is None and post.published_at:
            pub_tz = post.published_at if post.published_at.tzinfo else post.published_at.replace(tzinfo=timezone.utc)
            eff_age_days = max(0, (datetime.now(timezone.utc) - pub_tz).days)

        lead_score, prod_opportunity = evaluate_lead_quality_and_opportunity(
            is_podcast=qa_res.is_podcast,
            is_topic_match=qa_res.is_topic_match,
            has_youtube_or_rss=bool(orig_res.youtube_channel_url or post_data.get("is_podcast_source")),
            subscriber_count=final_meta.get("subscriber_count"),
            total_episodes=final_meta.get("total_episodes"),
            publishing_frequency=final_meta.get("publishing_frequency"),
            podcast_category=final_meta.get("podcast_category"),
            launch_stage=final_meta.get("launch_stage"),
            host_name=host_person.full_name if host_person else None,
            host_linkedin_url=eff_host_li,
            company_name=effective_company_name,
            company_website=eff_website,
            company_linkedin_url=comp_res.company_linkedin_url,
            business_email=eff_email,
            email_category=primary_contact.email_category if primary_contact else None,
            contact_page=eff_contact_page,
            video_quality=qa.video_quality,
            lighting=qa.lighting,
            active_age_days=eff_age_days,
        )
        final_meta["lead_score"] = lead_score
        final_meta["production_opportunity"] = prod_opportunity
        final_meta["production_requirements"] = derive_production_requirements(
            has_youtube_shorts=final_meta.get("has_youtube_shorts"),
            publishing_frequency=final_meta.get("publishing_frequency"),
            launch_stage=final_meta.get("launch_stage"),
            video_format_types=final_meta.get("video_format_types"),
            video_quality=qa.video_quality,
        )
        post.raw_metadata = final_meta

        # Lead-first qualification in Cloud Autonomous Mode (no local frames captured):
        # Never block real niche-matching podcast leads with actionable host/business/email data
        has_actionable_reach = bool(host_person and (eff_email or eff_host_li or eff_website))
        if (
            not frames
            and qa_res.is_podcast
            and qa_res.is_topic_match
            and lead_score >= 65
            and has_actionable_reach
        ):
            qa.qualification_status = "Qualified"
            if lead_score >= qa.video_score:
                qa.video_score = lead_score
            if "Lead qualified based on host/business/contact completeness" not in (qa.assessment_notes or ""):
                qa.assessment_notes = f"{qa.assessment_notes} Lead qualified based on host/business/contact completeness (lead_score={lead_score}/100)."
            db.flush()

        if qa.qualification_status == "Qualified" and (
            has_actionable_reach or not (orig_res.manual_review_required or ver.manual_review_required)
        ):
            final_stage = "Qualified"
        elif primary_contact and primary_contact.email and qa.qualification_status != "Rejected":
            final_stage = "Email Found"
        elif effective_company_name or eff_website:
            final_stage = "Company Found"
        elif host_person:
            final_stage = "Host Identified"
        else:
            final_stage = "Needs Review"

        upsert_task_lead(
            db=db,
            research_task_id=task_id,
            linkedin_post_id=post.id,
            podcast_id=podcast.id,
            lead_stage=final_stage,
            agency_id=agency_id,
        )
        db.commit()
        await self._publish_lead_event("lead_updated", task_id, agency_id, podcast_id=podcast.id, lead_stage=final_stage)
        return {
            "post_id": post.id,
            "podcast_id": podcast.id,
            "status": qa.qualification_status,
            "lead_stage": final_stage,
            "host_name": host_person.full_name if host_person else None,
            "email": primary_contact.email if primary_contact else None,
        }

    async def _execute_task(self, task_id: int, use_browser: bool = True, ctx: TaskExecutionContext | None = None) -> None:
        if ctx is None:
            ctx = self._active_tasks.get(task_id)

        def is_stop() -> bool:
            if ctx is not None:
                return ctx.stop_requested
            return self._stop_requested

        def is_stopped_in_db() -> bool:
            with SessionLocal() as db_chk:
                row = db_chk.query(ResearchTask.task_status).filter(ResearchTask.id == task_id).first()
                return bool(row and row[0] == "stopped")

        settings = get_settings()
        cancelled_exc = False

        db = SessionLocal()
        prompt_plan: dict[str, Any] = {}
        try:
            task = db.query(ResearchTask).filter(ResearchTask.id == task_id).first()
            if not task:
                return
            keyword = task.search_keyword
            threshold = task.quality_threshold
            agency_id = task.agency_id
            ckpt = task.checkpoint_data if isinstance(task.checkpoint_data, dict) else {}
            prompt_plan = ckpt.get("prompt_plan") if isinstance(ckpt.get("prompt_plan"), dict) else {}
            task.task_status = "running"
            task.started_at = datetime.now(timezone.utc)
            db.commit()
        finally:
            db.close()

        if prompt_plan:
            await self._log(
                task_id,
                "prompt_analysis",
                "plan",
                f"Prompt filters applied: {prompt_plan.get('summary') or keyword}",
                progress=4,
            )

        try:
            await self._log(task_id, "browser_init", "start", f"Starting research for '{keyword}'.", progress=5)

            active_browser = None
            browser_started = False
            info: dict[str, Any] = {}
            if use_browser:
                agency_session = browser_manager.get_session(agency_id)
                active_browser = agency_session if agency_session.is_local_connected else None
                if active_browser is not None:
                    try:
                        info = await active_browser.start()
                        browser_started = bool(info.get("started", True) and getattr(active_browser, "is_active", False))
                    except Exception as b_exc:
                        logger.warning("Browser startup notice: %s", b_exc)
                        browser_started = False

            if browser_started:
                await self._log(
                    task_id,
                    "browser_ready",
                    "launch",
                    f"Local desktop Chrome active. Navigating research tabs.",
                    url=info.get("url"),
                    progress=10,
                )
            else:
                await self._log(
                    task_id,
                    "cloud_research",
                    "cloud_start",
                    f"Cloud AI Research Engine active (Zero-Browser RAM Mode). Researching '{keyword}' via Tavily, YouTube API & Gemini.",
                    url=None,
                    progress=10,
                )

            # Continuous Autonomous Research Loop
            # Searches across user-specified podcast topic keywords across YouTube & LinkedIn
            SEARCH_KEYWORDS = generate_search_keyword_variations(keyword)
            seen_urls: set[str] = set()
            seen_channel_urls: set[str] = set()
            seen_channel_names: set[str] = set()
            seen_podcast_names: set[str] = set()
            seen_host_names: set[str] = set()
            seen_emails: set[str] = set()
            total_processed = 0
            cycle = 0
            consecutive_empty_cycles = 0

            GENERIC_IGNORE_TITLES = {
                "podcast", "podcasts", "real estate podcast", "real estate podcast in us",
                "saas podcast", "tech podcast", "ai podcast", "general", "unresolved podcast",
                "real estate", "commercial real estate", "property podcast", "show", "shows",
            }
            # Track entities discovered in current task execution to avoid duplicate processing across cycles
            seen_urls: set[str] = set()
            seen_channel_urls: set[str] = set()
            seen_channel_names: set[str] = set()
            seen_podcast_names: set[str] = set()
            seen_emails: set[str] = set()
            seen_host_names: set[str] = set()
            yt_channel_cache: dict[str, dict[str, Any]] = {}
            active_max_days = max(
                1,
                int(prompt_plan.get("active_within_days") or getattr(settings, "research_active_max_days", 31) or 31),
            )
            country_code_plan = str(prompt_plan.get("country_code") or "US").upper()
            country_codes_plan = [str(c).upper() for c in (prompt_plan.get("country_codes") or [country_code_plan]) if c]
            explicit_regions_plan = bool(prompt_plan.get("explicit_regions"))
            launch_filter = str(prompt_plan.get("launch_stage") or "any")
            min_subs_plan = prompt_plan.get("min_subscribers")
            max_subs_plan = prompt_plan.get("max_subscribers")
            strict_subs_plan = bool(prompt_plan.get("strict_subscriber_filter") or min_subs_plan is not None or max_subs_plan is not None)
            min_ep_plan = prompt_plan.get("min_episodes")
            max_ep_plan = prompt_plan.get("max_episodes")
            freq_filter = prompt_plan.get("publishing_frequency")
            clean_topic = str(prompt_plan.get("topic") or prompt_plan.get("clean_topic") or "").strip()
            platforms_plan = prompt_plan.get("platforms") or ["youtube", "linkedin", "rss"]
            plan_queries = [str(q).strip() for q in (prompt_plan.get("search_queries") or []) if str(q).strip()]
            if plan_queries:
                SEARCH_KEYWORDS = list(dict.fromkeys([*plan_queries, *SEARCH_KEYWORDS]))

            def _yt_item_to_candidate(y: dict[str, Any], kw_label: str) -> dict[str, Any] | None:
                candidate_url = y.get("video_url") or y.get("channel_url")
                if not candidate_url or candidate_url in seen_urls:
                    return None
                if "/shorts/" in str(candidate_url):
                    return None
                pub_raw = y.get("published_at") or y.get("published_time")
                is_active, pub_dt, pub_norm, age_days = is_active_within_days(pub_raw, max_days=active_max_days)
                if not is_active:
                    return None
                ch_name = (y.get("channel_name") or y.get("title") or kw_label).strip()
                clean_ch = re.sub(r"[^\w\s]", "", ch_name.lower()).strip() if ch_name else ""
                ch_u = canonicalize_url(y.get("channel_url")) or ""
                clean_chu = ch_u.lower().rstrip("/") if ch_u else ""

                if clean_chu and clean_chu in seen_channel_urls:
                    return None
                if clean_ch and clean_ch not in GENERIC_IGNORE_TITLES and len(clean_ch) >= 8:
                    if clean_ch in seen_channel_names or clean_ch in seen_podcast_names:
                        return None

                seen_urls.add(candidate_url)
                if clean_chu:
                    seen_channel_urls.add(clean_chu)
                if clean_ch and clean_ch not in GENERIC_IGNORE_TITLES and len(clean_ch) >= 8:
                    seen_channel_names.add(clean_ch)

                pub_lbl = y.get("published_time") or pub_norm or "YouTube"
                return {
                    "post_url": candidate_url,
                    "post_caption": f"{y.get('title', '')} by {ch_name}. {y.get('description', '')}".strip(),
                    "posting_account": ch_name,
                    "posting_account_url": y.get("channel_url"),
                    "video_url": y.get("video_url") if (y.get("video_url") and "/watch?v=" in str(y.get("video_url"))) else None,
                    "has_video_element": True,
                    "published_at": pub_dt,
                    "published_label": pub_lbl,
                    "last_upload_at": pub_dt,
                    "last_upload_label": y.get("published_time") or pub_norm,
                    "age_days": age_days if age_days is not None else y.get("age_days"),
                    "subscriber_count": y.get("subscriber_count"),
                    "channel_country": y.get("channel_country"),
                    "channel_country_code": y.get("channel_country_code"),
                    "duration_label": y.get("duration_label"),
                    "keywords_matched": [kw_label, "podcast"],
                    "external_urls": [u for u in [candidate_url, y.get("channel_url")] if u],
                    "comments": [],
                    "youtube_channel_url": y.get("channel_url"),
                    "podcast_name": ch_name,
                    "episode_title": y.get("title"),
                }

            while not is_stop():
                if not await self._wait_if_paused(task_id, ctx) or is_stop() or is_stopped_in_db():
                    if ctx:
                        ctx.stop_requested = True
                    break
                current_kw = get_cycle_keyword(keyword, SEARCH_KEYWORDS, cycle)
                cycle += 1
                batch_candidates: list[dict[str, Any]] = []

                # 1. YouTube Discovery (Target region `gl` and scale so mega-channels/wrong countries aren't fetched)
                country_code = country_codes_plan[(cycle - 1) % len(country_codes_plan)] if country_codes_plan else "US"
                is_small_subs = max_subs_plan is not None and int(max_subs_plan) <= 100000
                cycle_mod = (cycle - 1) % 6
                sort_mode = "channel" if (is_small_subs and cycle_mod in (0, 2)) else "recent"
                if cycle_mod == 0:
                    yt_query = f"{current_kw} podcast" if "podcast" not in current_kw.lower() else current_kw
                elif cycle_mod == 1:
                    yt_query = (
                        f"indie {current_kw} podcast"
                        if is_small_subs
                        else f"Latest {current_kw} {datetime.now(timezone.utc).year}"
                    )
                elif cycle_mod == 2:
                    yt_query = f"{current_kw} podcast channel" if is_small_subs else f"Top {current_kw} podcast channel"
                    sort_mode = "channel"
                elif cycle_mod == 3:
                    yt_query = f"{current_kw} podcast host interview" if is_small_subs else f"Best {current_kw} podcast host interview"
                elif cycle_mod == 4:
                    yt_query = f"{current_kw} founder podcast show"
                else:
                    yt_query = f"{current_kw} podcast episode"
                    sort_mode = "relevance"

                yt_search_url = build_youtube_search_url(yt_query, sort_by=sort_mode, gl=country_code)
                await self._log(
                    task_id,
                    "youtube_search",
                    "navigate",
                    f"Searching YouTube (active <= {active_max_days}d) for '{yt_query}' (cycle {cycle})...",
                    url=yt_search_url,
                    progress=min(95, 20 + (cycle % 12) * 5),
                )
                is_browser_live = bool(browser_started and getattr(active_browser, "is_active", False))
                if is_browser_live:
                    try:
                        yt_nav = await active_browser.open_url(yt_search_url, screenshot_label=f"yt_search_{cycle}")
                        if yt_nav.success:
                            await active_browser.scroll("down", 1000)
                            await asyncio.sleep(1)
                            yt_html = await active_browser.get_html()
                            yt_results = parse_youtube_search_results_from_html(yt_html)
                            for y in yt_results:
                                cand = _yt_item_to_candidate(y, current_kw)
                                if cand:
                                    batch_candidates.append(cand)
                    except Exception as yt_err:
                        logger.warning("YouTube search step encountered error: %s", yt_err)

                    # 2. LinkedIn Discovery (Dedicated LinkedIn Tab in Chrome)
                    use_cloud_li = False
                    if "linkedin" in platforms_plan:
                        li_search_url = build_linkedin_video_search_url(current_kw)
                        await self._log(
                            task_id,
                            "linkedin_search",
                            "navigate",
                            f"Searching LinkedIn Posts (video) for '{current_kw}' (cycle {cycle})...",
                            url=li_search_url,
                            progress=min(95, 22 + (cycle % 12) * 5),
                        )
                        try:
                            li_nav = await active_browser.open_url(li_search_url, screenshot_label=f"li_search_{cycle}")
                            if li_nav.gate and li_nav.gate.restricted:
                                use_cloud_li = True
                                await self._log(
                                    task_id,
                                    "access_gate",
                                    li_nav.gate.gate_type or "login_wall",
                                    "LinkedIn login gate detected in Chrome. Automatically switching LinkedIn discovery to Cloud Web Search while YouTube & Podcast directories continue.",
                                    url=li_nav.url,
                                    level="WARNING",
                                    screenshot_path=li_nav.screenshot_path,
                                )
                            elif li_nav.success:
                                for scroll_idx in range(2):
                                    if is_stop() or not await self._wait_if_paused(task_id, ctx):
                                        break
                                    html = await active_browser.get_html()
                                    parsed = parse_linkedin_posts_from_html(html, keyword=current_kw)
                                    for item in parsed:
                                        post_u = item.get("post_url")
                                        if not post_u or post_u in seen_urls:
                                            continue
                                        is_act, pub_dt, pub_norm, age_days = is_active_within_days(
                                            item.get("published_label"), max_days=active_max_days
                                        )
                                        if not is_act:
                                            continue
                                        if pub_dt:
                                            item["published_at"] = pub_dt
                                            item["last_upload_at"] = pub_dt
                                        if pub_norm:
                                            item["last_upload_label"] = pub_norm
                                        item["age_days"] = age_days
                                        acct = (item.get("posting_account") or "").strip()
                                        clean_acct = re.sub(r"[^\w\s]", "", acct.lower()).strip()
                                        if clean_acct and len(clean_acct) >= 4 and clean_acct in seen_channel_names:
                                            continue
                                        seen_urls.add(post_u)
                                        if clean_acct:
                                            seen_channel_names.add(clean_acct)
                                        batch_candidates.append(item)
                                    await active_browser.scroll("down", 800)
                        except Exception as li_err:
                            use_cloud_li = True
                            logger.warning("LinkedIn search step encountered error: %s", li_err)

                    if "linkedin" in platforms_plan and use_cloud_li:
                        try:
                            from app.services.tavily_search import search_tavily
                            li_term = ["podcast video", "podcast host", "founder interview", "podcast episode", "creator show"][cycle % 5]
                            li_results = await search_tavily(
                                f"site:linkedin.com/posts {current_kw} {li_term}",
                                max_results=6,
                                recent_days=active_max_days,
                            )
                            for r in li_results:
                                post_u = r.get("url", "")
                                if not post_u or post_u in seen_urls:
                                    continue
                                is_post_url = ("linkedin.com/posts" in post_u or "linkedin.com/feed" in post_u or "linkedin.com/pulse" in post_u)
                                is_profile_url = "linkedin.com/in/" in post_u
                                if not (is_post_url or is_profile_url):
                                    continue
                                content = r.get("content") or ""
                                raw_title = r.get("title") or ""
                                pub_raw = r.get("published_date")
                                if not pub_raw:
                                    m_sn_date = re.search(r"(\d+\s+(?:hour|day|week|month|year)s?\s+ago|[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})", content)
                                    if m_sn_date:
                                        pub_raw = m_sn_date.group(1)
                                is_act, pub_dt, pub_norm, age_days = is_active_within_days(pub_raw, max_days=active_max_days)
                                if not is_act:
                                    continue
                                acct_m = re.search(r"^([^|\-:–—]+?)(?:\s+(?:on\s+LinkedIn|[-|–—]|\–|\—))", raw_title)
                                acct = acct_m.group(1).strip() if acct_m else raw_title.split("-")[0].strip()[:50]
                                if not acct or acct.lower() in ("linkedin", "post", "activity", "video"):
                                    acct = f"{current_kw} Host"
                                clean_acct = re.sub(r"[^\w\s]", "", acct.lower()).strip()
                                if clean_acct and len(clean_acct) >= 4 and clean_acct in seen_channel_names:
                                    continue
                                pod_m = re.search(r"(?:podcast|show):\s*([\"'‘“]?)([A-Za-z0-9\s&'-]{3,50})\1", content, re.IGNORECASE)
                                pod_name = pod_m.group(2).strip() if pod_m else (f"{acct} Podcast" if "podcast" not in acct.lower() else acct)
                                seen_urls.add(post_u)
                                if clean_acct:
                                    seen_channel_names.add(clean_acct)
                                batch_candidates.append({
                                    "post_url": post_u,
                                    "post_caption": f"{raw_title}. {content}".strip(),
                                    "posting_account": acct,
                                    "posting_account_url": post_u if is_profile_url else None,
                                    "host_linkedin_url": post_u if is_profile_url else None,
                                    "video_url": post_u if is_post_url else None,
                                    "has_video_element": True,
                                    "published_at": pub_dt,
                                    "published_label": pub_norm or "LinkedIn",
                                    "last_upload_at": pub_dt,
                                    "last_upload_label": pub_norm,
                                    "age_days": age_days,
                                    "keywords_matched": [current_kw, "podcast", "linkedin"],
                                    "external_urls": [post_u],
                                    "linkedin_urls": [post_u],
                                    "comments": [],
                                    "podcast_name": pod_name,
                                    "episode_title": raw_title[:120],
                                })
                        except Exception as li_err:
                            logger.debug("LinkedIn cloud fallback notice: %s", li_err)

                    # 3. Cloud Podcast Directory & RSS Discovery (Apple Podcasts API)
                    if not is_stop() and ("rss" in platforms_plan or "youtube" in platforms_plan):
                        try:
                            from app.services.page_extractor import search_itunes_podcasts
                            country_code = country_codes_plan[(cycle - 1) % len(country_codes_plan)] if country_codes_plan else "US"
                            itunes_offset = ((cycle - 1) % 5) * 6
                            it_results = await search_itunes_podcasts(current_kw, max_results=8, country=country_code, offset=itunes_offset)
                            for item in it_results:
                                post_u = item.get("post_url")
                                if not post_u or post_u in seen_urls:
                                    continue
                                it_age = item.get("age_days")
                                if it_age is not None and it_age > active_max_days:
                                    continue
                                pod_n = (item.get("podcast_name") or "").strip()
                                clean_pod = re.sub(r"[^\w\s]", "", pod_n.lower()).strip()
                                if clean_pod and len(clean_pod) >= 4 and (clean_pod in seen_channel_names or clean_pod in seen_podcast_names):
                                    continue
                                seen_urls.add(post_u)
                                if clean_pod:
                                    seen_channel_names.add(clean_pod)
                                    seen_podcast_names.add(clean_pod)
                                batch_candidates.append(item)
                        except Exception as it_err:
                            logger.debug("Podcast directory discovery notice: %s", it_err)
                has_explicit_topic = bool(
                    clean_topic
                    and clean_topic.lower().strip() not in ("podcast", "podcasts", "show", "shows", "general podcast")
                )

                def _early_mismatch(c_item: dict[str, Any]) -> bool:
                    c_age = c_item.get("age_days")
                    if c_age is not None and c_age > active_max_days:
                        return True
                    c_ctry = str(c_item.get("channel_country_code") or "").upper()
                    if explicit_regions_plan and c_ctry and c_ctry not in country_codes_plan:
                        return True
                    c_sub = parse_subscriber_number(c_item.get("subscriber_count"))
                    if min_subs_plan and c_sub is not None and c_sub < int(min_subs_plan):
                        return True
                    if max_subs_plan and c_sub is not None and c_sub > int(max_subs_plan):
                        return True
                    p_txt = " ".join(
                        str(p)
                        for p in (
                            c_item.get("podcast_name"),
                            c_item.get("posting_account"),
                            c_item.get("episode_title"),
                            c_item.get("post_caption"),
                            c_item.get("podcast_category"),
                        )
                        if p
                    )
                    if any(j in p_txt.lower() for j in ("#shorts", "music video", "official trailer", "gameplay", "reaction video")):
                        return True
                    if has_explicit_topic:
                        _, is_t_rel, _ = _evaluate_relevance(p_txt, keyword=(clean_topic or keyword))
                        if not is_t_rel:
                            return True
                    return False

                from app.db import session as db_session
                lead_concurrency = 1 if (settings.environment == "test" or db_session.engine.dialect.name == "sqlite") else 4
                lead_sem = asyncio.Semaphore(lead_concurrency)

                async def _process_one_candidate(candidate: dict[str, Any], seq_num: int) -> None:
                    if is_stop() or not await self._wait_if_paused(task_id, ctx):
                        return
                    channel_name = candidate.get("posting_account") or candidate.get("podcast_name") or f"Channel #{seq_num}"
                    target_url = candidate.get("post_url") or candidate.get("youtube_channel_url")

                    await self._log(
                        task_id,
                        "channel_research",
                        "start",
                        f"Researching active channel/lead #{seq_num}: '{channel_name}'...",
                        url=target_url,
                        progress=min(95, 25 + (seq_num % 35) * 2),
                    )

                    async with lead_sem:
                        if is_stop() or not await self._wait_if_paused(task_id, ctx):
                            return
                        db_item = SessionLocal()
                        try:
                            res = await self.process_single_post(
                                db=db_item,
                                task_id=task_id,
                                post_data=candidate,
                                quality_threshold=threshold,
                                allow_live_browser=bool(browser_started),
                                agency_id=agency_id,
                                browser=active_browser,
                                stop_requested=is_stop(),
                                keyword=keyword,
                                prompt_plan=prompt_plan,
                            )
                            lead_name = res.get("host_name")
                            lead_email = res.get("email")
                            status_val = res.get("status") or "Processed"
                            if status_val == "Rejected" or (
                                status_val == "Stopped" and not lead_name and not lead_email
                            ) or (
                                res.get("lead_stage") == "Needs Review" and not lead_name and not lead_email
                            ):
                                if res.get("post_id"):
                                    lk = (
                                        db_item.query(ResearchTaskLead)
                                        .filter(
                                            ResearchTaskLead.research_task_id == task_id,
                                            ResearchTaskLead.linkedin_post_id == res["post_id"],
                                        )
                                        .first()
                                    )
                                    if lk and lk.lead_stage != "FilteredOut":
                                        lk.lead_stage = "FilteredOut"
                                        db_item.commit()
                                        await self._publish_lead_event(
                                            "lead_updated",
                                            task_id,
                                            agency_id,
                                            podcast_id=res.get("podcast_id"),
                                            lead_stage="FilteredOut",
                                        )
                                await self._log(
                                    task_id,
                                    "filter_rejected",
                                    "skip",
                                    f"Removed invalid candidate '{channel_name}' from this search.",
                                    url=target_url,
                                    progress=min(95, 28 + (seq_num % 35) * 2),
                                )
                            else:
                                if lead_name:
                                    clean_ln = re.sub(r"[^\w\s]", "", lead_name.lower()).strip()
                                    if clean_ln and clean_ln not in ("pending id", "unverified host", "none"):
                                        seen_host_names.add(clean_ln)
                                if lead_email and lead_email.strip():
                                    seen_emails.add(lead_email.strip().lower())

                                if lead_email:
                                    log_msg = f"Retrieved podcast '{channel_name}' (Host: {lead_name or 'Pending ID'}, Email: {lead_email}). Saved."
                                elif lead_name:
                                    log_msg = f"Retrieved podcast '{channel_name}' (Host: {lead_name}, Email searching...). Saved."
                                else:
                                    log_msg = f"Retrieved podcast '{channel_name}' (Status: {status_val}). Saved to workspace."

                                await self._log(
                                    task_id,
                                    "next_channel",
                                    "continue",
                                    log_msg,
                                    url=target_url,
                                    progress=min(95, 28 + (seq_num % 35) * 2),
                                )
                                from app.api.v1.agent import invalidate_agent_cache
                                invalidate_agent_cache(agency_id)
                                await self.events.publish({"type": "lead_discovered", "task_id": task_id, "channel": channel_name})
                        except Exception as exc:
                            logger.warning("Error processing channel '%s': %s", channel_name, exc)
                            try:
                                db_item.rollback()
                                if target_url:
                                    from app.db.models import LinkedinPost
                                    norm_u = canonicalize_url(target_url) or target_url
                                    lp = db_item.query(LinkedinPost).filter(LinkedinPost.post_url == norm_u).first()
                                    if lp:
                                        lk_err = (
                                            db_item.query(ResearchTaskLead)
                                            .filter(
                                                ResearchTaskLead.research_task_id == task_id,
                                                ResearchTaskLead.linkedin_post_id == lp.id,
                                                ResearchTaskLead.lead_stage == "Discovered",
                                            )
                                            .first()
                                        )
                                        if lk_err:
                                            lk_err.lead_stage = "FilteredOut"
                                            db_item.commit()
                                            await self._publish_lead_event("lead_updated", task_id, agency_id, podcast_id=lk_err.podcast_id, lead_stage="FilteredOut")
                            except Exception:
                                pass
                            await self._log(
                                task_id,
                                "next_channel",
                                "skip",
                                f"Notice: Could not fetch details for channel '{channel_name}': {exc}. Gracefully moving to next channel...",
                                url=target_url,
                                level="WARNING",
                            )
                        finally:
                            db_item.close()

                async def _process_candidate_stream(raw_items: list[dict[str, Any]]) -> int:
                    nonlocal total_processed
                    screened = [c for c in raw_items if not _early_mismatch(c)]
                    if not screened:
                        return 0
                    handled = 0
                    for chunk_start in range(0, len(screened), 4):
                        if is_stop() or not await self._wait_if_paused(task_id, ctx):
                            break
                        chunk = screened[chunk_start : chunk_start + 4]

                        # Concurrently pre-enrich only this mini-chunk (4 channels) so first leads stream fast
                        if settings.environment != "test":
                            to_prefetch: dict[str, tuple[str, str | None]] = {}
                            for c_item in chunk:
                                y_u = c_item.get("youtube_channel_url")
                                if (
                                    y_u
                                    and (not c_item.get("subscriber_count") or not c_item.get("last_upload_at") or not c_item.get("video_url"))
                                ):
                                    ck = y_u.lower().rstrip("/")
                                    if ck not in yt_channel_cache and ck not in to_prefetch:
                                        to_prefetch[ck] = (y_u, c_item.get("video_url"))
                            if to_prefetch:
                                async def _prefetch_yt(ck_key: str, y_url: str, v_url: str | None) -> tuple[str, dict[str, Any]]:
                                    try:
                                        return ck_key, await fetch_youtube_channel_metrics(y_url, video_url=v_url)
                                    except Exception:
                                        return ck_key, {}

                                prefetched = await asyncio.gather(*(_prefetch_yt(k, v[0], v[1]) for k, v in to_prefetch.items()))
                                for ck_key, m_res in prefetched:
                                    yt_channel_cache[ck_key] = m_res

                        valid_chunk: list[tuple[dict[str, Any], int]] = []
                        for candidate in chunk:
                            if is_stop() or not await self._wait_if_paused(task_id, ctx):
                                break
                            channel_name = candidate.get("posting_account") or candidate.get("podcast_name") or f"Channel #{total_processed + 1}"
                            target_url = candidate.get("post_url") or candidate.get("youtube_channel_url")
                            yt_ch_url = candidate.get("youtube_channel_url")
                            if (
                                settings.environment != "test"
                                and yt_ch_url
                                and (not candidate.get("subscriber_count") or not candidate.get("last_upload_at") or not candidate.get("video_url"))
                            ):
                                ch_key = yt_ch_url.lower().rstrip("/")
                                yt_metrics = yt_channel_cache.get(ch_key)
                                if yt_metrics is None:
                                    yt_metrics = await fetch_youtube_channel_metrics(yt_ch_url, video_url=candidate.get("video_url"))
                                    yt_channel_cache[ch_key] = yt_metrics
                                candidate["_yt_metrics_checked"] = True
                                if yt_metrics.get("subscriber_count") and not candidate.get("subscriber_count"):
                                    candidate["subscriber_count"] = yt_metrics["subscriber_count"]
                                if yt_metrics.get("last_upload_at") and not candidate.get("last_upload_at"):
                                    candidate["last_upload_at"] = yt_metrics["last_upload_at"]
                                    candidate["published_at"] = yt_metrics["last_upload_at"]
                                    candidate["last_upload_label"] = yt_metrics.get("last_upload_label")
                                    candidate["published_label"] = yt_metrics.get("last_upload_label") or candidate.get("published_label")
                                    if candidate.get("age_days") is None:
                                        candidate["age_days"] = yt_metrics.get("last_upload_age_days")
                                if yt_metrics.get("latest_video_url") and not candidate.get("video_url"):
                                    candidate["video_url"] = yt_metrics["latest_video_url"]
                                if yt_metrics.get("latest_episode_title") and (not candidate.get("episode_title") or candidate.get("episode_title") == f"{channel_name} Podcast Channel"):
                                    candidate["episode_title"] = yt_metrics["latest_episode_title"]
                                if yt_metrics.get("websites") and not candidate.get("official_website"):
                                    candidate["official_website"] = yt_metrics["websites"][0]
                                if yt_metrics.get("linkedin_urls"):
                                    candidate["linkedin_urls"] = list(dict.fromkeys([*(candidate.get("linkedin_urls") or []), *yt_metrics["linkedin_urls"]]))
                                    candidate["external_urls"] = list(dict.fromkeys([*(candidate.get("external_urls") or []), *yt_metrics["linkedin_urls"]]))
                                for rk in (
                                    "first_episode_date", "podcast_launch_date", "latest_episode_date",
                                    "total_episodes", "publishing_frequency", "consistency_score",
                                    "launch_stage", "podcast_category", "channel_country", "channel_country_code",
                                    "videos_last_30d", "videos_last_60d", "has_youtube_shorts", "video_format_types",
                                ):
                                    if yt_metrics.get(rk) is not None and not candidate.get(rk):
                                        candidate[rk] = yt_metrics[rk]
                                if yt_metrics.get("emails"):
                                    candidate["rss_emails"] = list(dict.fromkeys([*(candidate.get("rss_emails") or []), *yt_metrics["emails"]]))
                                if yt_metrics.get("host_candidate") and not candidate.get("rss_host_name"):
                                    candidate["rss_host_name"] = yt_metrics["host_candidate"]

                            eff_age = candidate.get("age_days")
                            if eff_age is not None and eff_age > active_max_days:
                                await self._log(task_id, "active_filter", "skip", f"Skipped inactive podcast '{channel_name}' (last upload: {candidate.get('last_upload_label') or f'{eff_age}d ago'} > {active_max_days} days).", url=target_url)
                                continue

                            cand_ctry_code = str(candidate.get("channel_country_code") or "").upper()
                            if explicit_regions_plan and cand_ctry_code and cand_ctry_code not in country_codes_plan:
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' (Country {cand_ctry_code} not in {','.join(country_codes_plan)}).", url=target_url)
                                continue

                            sub_num = parse_subscriber_number(candidate.get("subscriber_count"))
                            if min_subs_plan and sub_num is not None and sub_num < int(min_subs_plan):
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' ({candidate.get('subscriber_count')} < min {min_subs_plan:,} subs).", url=target_url)
                                continue
                            if max_subs_plan and sub_num is not None and sub_num > int(max_subs_plan):
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' ({candidate.get('subscriber_count')} > max {max_subs_plan:,} subs).", url=target_url)
                                continue
                            if strict_subs_plan and yt_ch_url and sub_num is None and settings.environment != "test":
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' (subscriber count unverified for strict subscriber range).", url=target_url)
                                continue
                            tot_ep_c = candidate.get("total_episodes")
                            l_stage_c = candidate.get("launch_stage")
                            if launch_filter == "newly_launched" and l_stage_c == "Established":
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' (Established show; user requested newly launched).", url=target_url)
                                continue
                            if launch_filter == "established" and l_stage_c == "Newly Launched":
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' (Newly Launched; user requested established).", url=target_url)
                                continue
                            if min_ep_plan and tot_ep_c is not None and int(tot_ep_c) < int(min_ep_plan):
                                continue
                            if max_ep_plan and tot_ep_c is not None and int(tot_ep_c) > int(max_ep_plan):
                                continue
                            if freq_filter and candidate.get("publishing_frequency") and candidate["publishing_frequency"].lower() != str(freq_filter).lower():
                                await self._log(task_id, "prompt_filter", "skip", f"Skipped '{channel_name}' (frequency {candidate.get('publishing_frequency')} != {freq_filter}).", url=target_url)
                                continue

                            pre_text = " ".join(
                                str(p)
                                for p in (
                                    candidate.get("podcast_name"),
                                    candidate.get("posting_account"),
                                    candidate.get("episode_title"),
                                    candidate.get("post_caption"),
                                    candidate.get("podcast_category"),
                                )
                                if p
                            )
                            pre_lower = pre_text.lower()
                            is_junk_format = any(j in pre_lower for j in ("#shorts", "music video", "official trailer", "gameplay", "reaction video"))
                            is_pod_rel, is_topic_rel, _ = _evaluate_relevance(pre_text, keyword=(clean_topic or keyword))
                            has_pod_source = (
                                is_pod_rel
                                or bool(candidate.get("is_podcast_source"))
                                or bool(candidate.get("rss_feed_url"))
                                or "podcasts.apple.com" in str(target_url or "").lower()
                            )
                            if is_junk_format or not has_pod_source or (has_explicit_topic and not is_topic_rel):
                                await self._log(task_id, "filter_invalid", "skip", f"Removed invalid/off-topic result '{channel_name}' from this search.", url=target_url)
                                continue

                            total_processed += 1
                            handled += 1
                            valid_chunk.append((candidate, total_processed))

                        if valid_chunk:
                            if lead_concurrency == 1:
                                for cand, s_num in valid_chunk:
                                    if is_stop() or not await self._wait_if_paused(task_id, ctx):
                                        break
                                    await _process_one_candidate(cand, s_num)
                            else:
                                await asyncio.gather(*(_process_one_candidate(cand, s_num) for cand, s_num in valid_chunk))
                    return handled

                cycle_found_count = 0
                if not is_browser_live:
                    # Streaming Cloud Discovery: start processing candidates immediately as EACH source finishes (YouTube ~0.5s first)
                    from app.services.page_extractor import search_itunes_podcasts, search_youtube_http
                    from app.services.tavily_search import search_tavily

                    li_term = ["podcast host", "podcast video", "founder interview", "podcast episode", "creator show"][cycle % 5]
                    itunes_offset = ((cycle - 1) % 5) * 6

                    async def _cloud_yt_tag() -> tuple[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
                        yt_raw: list[dict[str, Any]] = []
                        yt_fallback_raw: list[dict[str, Any]] = []
                        try:
                            if "gl" in inspect.signature(search_youtube_http).parameters:
                                yt_raw = await search_youtube_http(yt_query, max_results=10, sort_by=sort_mode, gl=country_code)
                            else:
                                yt_raw = await search_youtube_http(yt_query, max_results=10, sort_by=sort_mode)
                        except Exception as yt_err:
                            logger.warning("Cloud YouTube HTTP search step error: %s", yt_err)
                        if not yt_raw and settings.environment != "test":
                            try:
                                yt_fallback_raw = await search_tavily(
                                    f"site:youtube.com {current_kw} podcast",
                                    max_results=6,
                                    recent_days=active_max_days,
                                )
                            except Exception as yt_fallback_err:
                                logger.debug("YouTube web fallback error: %s", yt_fallback_err)
                        return ("yt", (yt_raw, yt_fallback_raw))

                    async def _cloud_li_tag() -> tuple[str, list[dict[str, Any]]]:
                        if "linkedin" not in platforms_plan:
                            return ("li", [])
                        try:
                            li_sub_path = "site:linkedin.com/posts" if cycle % 2 == 1 else "site:linkedin.com/in"
                            res = await search_tavily(
                                f"{li_sub_path} {current_kw} {li_term}",
                                max_results=6,
                                recent_days=active_max_days,
                            )
                            return ("li", res)
                        except Exception as li_err:
                            logger.warning("Cloud LinkedIn search encountered error: %s", li_err)
                            return ("li", [])

                    async def _cloud_it_tag() -> tuple[str, list[dict[str, Any]]]:
                        if not ("rss" in platforms_plan or "youtube" in platforms_plan):
                            return ("it", [])
                        try:
                            res = await search_itunes_podcasts(current_kw, max_results=8, country=country_code, offset=itunes_offset)
                            if not res:
                                res = await search_itunes_podcasts(keyword, max_results=8, country=country_code, offset=(cycle - 1) * 6)
                            return ("it", res)
                        except Exception as it_err:
                            logger.debug("Podcast directory discovery notice: %s", it_err)
                            return ("it", [])

                    disc_tasks = [
                        asyncio.create_task(_cloud_yt_tag()),
                        asyncio.create_task(_cloud_li_tag()),
                        asyncio.create_task(_cloud_it_tag()),
                    ]
                    for done_coro in asyncio.as_completed(disc_tasks):
                        if is_stop() or not await self._wait_if_paused(task_id, ctx):
                            for pending_t in disc_tasks:
                                if not pending_t.done():
                                    pending_t.cancel()
                            break
                        src_tag, src_payload = await done_coro
                        source_items: list[dict[str, Any]] = []
                        if src_tag == "yt":
                            yt_results, yt_web_res = src_payload
                            for y in yt_results:
                                cand = _yt_item_to_candidate(y, current_kw)
                                if cand:
                                    source_items.append(cand)
                            if not source_items and yt_web_res:
                                for r in yt_web_res:
                                    u = r.get("url", "")
                                    if not u or u in seen_urls or "/shorts/" in u:
                                        continue
                                    if not ("youtube.com" in u or "youtu.be" in u):
                                        continue
                                    is_act, pub_dt, pub_norm, age_days = is_active_within_days(
                                        r.get("published_date"), max_days=active_max_days
                                    )
                                    if not is_act:
                                        continue
                                    t = (r.get("title") or "").split("- YouTube")[0].split("|")[0].strip()
                                    clean_t = re.sub(r"[^\w\s]", "", t.lower()).strip()
                                    if clean_t and clean_t in seen_channel_names:
                                        continue
                                    seen_urls.add(u)
                                    if clean_t:
                                        seen_channel_names.add(clean_t)
                                    ch_u = u if ("/channel/" in u or "/@" in u or "/c/" in u) else None
                                    source_items.append({
                                        "post_url": u,
                                        "post_caption": r.get("content") or t,
                                        "posting_account": t,
                                        "posting_account_url": ch_u,
                                        "video_url": u if "watch?v=" in u else None,
                                        "has_video_element": True,
                                        "published_at": pub_dt,
                                        "published_label": pub_norm or "YouTube",
                                        "last_upload_at": pub_dt,
                                        "last_upload_label": pub_norm,
                                        "age_days": age_days,
                                        "keywords_matched": [current_kw, "podcast"],
                                        "external_urls": [u],
                                        "comments": [],
                                        "youtube_channel_url": ch_u,
                                        "podcast_name": t,
                                        "episode_title": t,
                                    })
                        elif src_tag == "li":
                            for r in src_payload:
                                post_u = r.get("url", "")
                                if not post_u or post_u in seen_urls:
                                    continue
                                is_post_url = ("linkedin.com/posts" in post_u or "linkedin.com/feed" in post_u or "linkedin.com/pulse" in post_u)
                                is_profile_url = "linkedin.com/in/" in post_u
                                if not (is_post_url or is_profile_url):
                                    continue
                                content = r.get("content") or ""
                                raw_title = r.get("title") or ""
                                pub_raw = r.get("published_date")
                                if not pub_raw:
                                    m_sn_date = re.search(r"(\d+\s+(?:hour|day|week|month|year)s?\s+ago|[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})", content)
                                    if m_sn_date:
                                        pub_raw = m_sn_date.group(1)
                                is_act, pub_dt, pub_norm, age_days = is_active_within_days(
                                    pub_raw, max_days=active_max_days
                                )
                                if not is_act:
                                    continue
                                acct_m = re.search(r"^([^|\-:–—]+?)(?:\s+(?:on\s+LinkedIn|[-|–—]|\–|\—))", raw_title)
                                acct = acct_m.group(1).strip() if acct_m else raw_title.split("-")[0].strip()[:50]
                                if not acct or acct.lower() in ("linkedin", "post", "activity", "video"):
                                    acct = f"{current_kw} Host"
                                clean_acct = re.sub(r"[^\w\s]", "", acct.lower()).strip()
                                if clean_acct and len(clean_acct) >= 4 and clean_acct in seen_channel_names:
                                    continue
                                pod_m = re.search(r"(?:podcast|show):\s*([\"'‘“]?)([A-Za-z0-9\s&'-]{3,50})\1", content, re.IGNORECASE)
                                pod_name = pod_m.group(2).strip() if pod_m else (f"{acct} Podcast" if "podcast" not in acct.lower() else acct)
                                seen_urls.add(post_u)
                                if clean_acct:
                                    seen_channel_names.add(clean_acct)
                                source_items.append({
                                    "post_url": post_u,
                                    "post_caption": f"{raw_title}. {content}".strip(),
                                    "posting_account": acct,
                                    "posting_account_url": post_u if is_profile_url else None,
                                    "host_linkedin_url": post_u if is_profile_url else None,
                                    "video_url": post_u if is_post_url else None,
                                    "has_video_element": True,
                                    "published_at": pub_dt,
                                    "published_label": pub_norm or "LinkedIn",
                                    "last_upload_at": pub_dt,
                                    "last_upload_label": pub_norm,
                                    "age_days": age_days,
                                    "keywords_matched": [current_kw, "podcast", "linkedin"],
                                    "external_urls": [post_u],
                                    "linkedin_urls": [post_u],
                                    "comments": [],
                                    "podcast_name": pod_name,
                                    "episode_title": raw_title[:120],
                                })
                        elif src_tag == "it":
                            for item in src_payload:
                                post_u = item.get("post_url")
                                if not post_u or post_u in seen_urls:
                                    continue
                                it_age = item.get("age_days")
                                if it_age is not None and it_age > active_max_days:
                                    continue
                                pod_n = (item.get("podcast_name") or "").strip()
                                clean_pod = re.sub(r"[^\w\s]", "", pod_n.lower()).strip()
                                if clean_pod and len(clean_pod) >= 4 and (clean_pod in seen_channel_names or clean_pod in seen_podcast_names):
                                    continue
                                seen_urls.add(post_u)
                                if clean_pod:
                                    seen_channel_names.add(clean_pod)
                                    seen_podcast_names.add(clean_pod)
                                source_items.append(item)

                        if source_items:
                            cycle_found_count += len(source_items)
                            await self._log(
                                task_id,
                                "multi_channel_discovery",
                                "found",
                                f"Discovered {len(source_items)} candidates from {src_tag.upper()} for '{current_kw}'. Streaming leads now...",
                                progress=min(95, 25 + (total_processed % 35) * 2),
                            )
                            await _process_candidate_stream(source_items)

                    if cycle_found_count == 0 and not is_stop() and settings.environment != "test":
                        try:
                            cycle_term = ["channel", "host", "founder", "interviews", "episodes"][cycle % 5]
                            t_res = await search_tavily(
                                f"{current_kw} podcast {cycle_term}",
                                max_results=6,
                                recent_days=active_max_days,
                            )
                            fallback_items: list[dict[str, Any]] = []
                            for r in t_res:
                                u = r.get("url", "")
                                if not u or u in seen_urls or "/shorts/" in u or any(d in u.lower() for d in ("instagram.com", "facebook.com", "tiktok.com")):
                                    continue
                                is_act, pub_dt, pub_norm, age_days = is_active_within_days(
                                    r.get("published_date"), max_days=active_max_days
                                )
                                if not is_act:
                                    continue
                                raw_t = (r.get("title") or "").split("|")[0].split(" - ")[0].split(" on Apple")[0].strip()[:80]
                                if not raw_t or raw_t.startswith("http://") or raw_t.startswith("https://") or "www." in raw_t:
                                    from urllib.parse import urlparse
                                    p_parts = [p for p in urlparse(u).path.split("/") if p]
                                    slug_words = []
                                    for p in reversed(p_parts):
                                        words = [w for w in re.split(r"[-_]+", p) if not w.isdigit() and len(w) > 1]
                                        if len(words) >= 2:
                                            slug_words = words
                                            break
                                    if slug_words:
                                        title = " ".join(slug_words).title()
                                        if "podcast" not in title.lower() and "show" not in title.lower():
                                            title = f"{title} Podcast"
                                    else:
                                        title = f"{current_kw} Show"
                                else:
                                    title = raw_t
                                clean_t = re.sub(r"[^\w\s]", "", title.lower()).strip()
                                if clean_t and len(clean_t) >= 4 and (clean_t in seen_channel_names or clean_t in seen_podcast_names):
                                    continue
                                seen_urls.add(u)
                                if clean_t:
                                    seen_channel_names.add(clean_t)
                                ch_url = u if ("youtube.com/@" in u or "youtube.com/channel/" in u or "youtube.com/c/" in u) else None
                                fallback_items.append({
                                    "post_url": u,
                                    "post_caption": r.get("content") or title,
                                    "posting_account": title,
                                    "posting_account_url": ch_url,
                                    "video_url": u if "youtube.com/watch" in u else None,
                                    "has_video_element": True,
                                    "published_at": pub_dt,
                                    "published_label": pub_norm or "Web/Tavily",
                                    "last_upload_at": pub_dt,
                                    "last_upload_label": pub_norm,
                                    "age_days": age_days,
                                    "keywords_matched": [current_kw, "podcast"],
                                    "external_urls": [u],
                                    "comments": [],
                                    "youtube_channel_url": ch_url,
                                    "podcast_name": title,
                                })
                            if fallback_items:
                                cycle_found_count += len(fallback_items)
                                await _process_candidate_stream(fallback_items)
                        except Exception as exc:
                            logger.debug("Tavily fallback: %s", exc)
                else:
                    if batch_candidates:
                        cycle_found_count = len(batch_candidates)
                        await self._log(
                            task_id,
                            "multi_channel_discovery",
                            "found",
                            f"Discovered {len(batch_candidates)} candidate podcast channels & episodes for '{current_kw}'. Processing research on each channel...",
                            progress=min(95, 25 + (total_processed % 35) * 2),
                        )
                        await _process_candidate_stream(batch_candidates)

                if cycle_found_count > 0:
                    consecutive_empty_cycles = 0
                else:
                    consecutive_empty_cycles += 1

                # Clean up any extra background tabs opened during research to free RAM and CPU
                if browser_started and getattr(active_browser, "is_active", False):
                    try:
                        await active_browser.cleanup_stray_tabs()
                    except Exception:
                        pass

                # Safeguard: stop gracefully if consecutive empty cycles exceed limit
                if consecutive_empty_cycles >= settings.research_max_empty_cycles:
                    await self._log(
                        task_id,
                        "safeguard_pause",
                        "stop",
                        f"Safeguard triggered after {consecutive_empty_cycles} consecutive cycles with no new unique leads. Stopping safely while preserving all discovered data.",
                        level="WARNING",
                    )
                    if ctx:
                        ctx.stop_requested = True
                    break

                # Pause briefly before next cycle with rate-limit backoff on empty cycles
                if is_stop():
                    break
                delay = settings.research_cycle_delay_seconds
                if consecutive_empty_cycles > 0:
                    delay = min(settings.research_backoff_max_seconds, delay * (1.5 ** min(consecutive_empty_cycles, 5)))
                await asyncio.sleep(delay)

            # Final state update when stopped or completed
            stopped_flag = is_stop() or cancelled_exc
            db_done = SessionLocal()
            try:
                t = db_done.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if t:
                    if stopped_flag:
                        t.task_status = "stopped"
                        t.current_stage = "stopped"
                        t.progress = min(t.progress or 0, 95)
                        t.completed_at = datetime.now(timezone.utc)
                    else:
                        t.task_status = "completed"
                        t.current_stage = "completed"
                        t.progress = 100
                        t.completed_at = datetime.now(timezone.utc)
                    from app.services.research_query import query_research_leads
                    task_leads = query_research_leads(db_done, research_task_id=task_id, agency_id=agency_id)
                    qualified_cnt = sum(1 for l in task_leads if l.get("qualification_status") == "Qualified")
                    hosts_cnt = sum(1 for l in task_leads if l.get("host_full_name"))
                    emails_cnt = sum(1 for l in task_leads if l.get("business_email"))
                    action_word = "stopped" if stopped_flag else "completed"
                    summary_msg = (
                        f"Research task #{task_id} {action_word} for '{keyword}'. "
                        f"Task summary: {len(task_leads)} discovered podcast(s), {qualified_cnt} qualified, "
                        f"{hosts_cnt} host(s) identified, and {emails_cnt} business email(s) retrieved."
                    )
                    db_done.add(
                        AgentMessage(
                            agency_id=agency_id,
                            research_task_id=task_id,
                            role="assistant",
                            content=summary_msg,
                            metadata_json={
                                "task_id": task_id,
                                "discovered": len(task_leads),
                                "qualified": qualified_cnt,
                                "hosts": hosts_cnt,
                                "emails": emails_cnt,
                            },
                        )
                    )
                    db_done.commit()
            finally:
                db_done.close()

            if stopped_flag:
                await self._log(task_id, "stopped", "stop", f"Research task #{task_id} stopped by user.")
                await self.events.publish({"type": "task_stopped", "task_id": task_id})
            else:
                await self._log(task_id, "completed", "done", "Research workflow finished. All data saved to PostgreSQL.", progress=100)

            # Best-effort n8n webhook trigger if configured
            if settings.n8n_webhook_url:
                try:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        await client.post(
                            settings.n8n_webhook_url,
                            json={"event": "research_completed", "task_id": task_id, "keyword": keyword},
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Optional n8n webhook notification failed: %s", exc)

        except asyncio.CancelledError:
            cancelled_exc = True
            if ctx:
                ctx.stop_requested = True
            db_cancel = SessionLocal()
            try:
                t = db_cancel.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if t:
                    t.task_status = "stopped"
                    t.current_stage = "stopped"
                    t.completed_at = datetime.now(timezone.utc)
                    db_cancel.commit()
            finally:
                db_cancel.close()
            try:
                await self._log(task_id, "stopped", "stop", f"Task #{task_id} cancelled cleanly; discovered leads preserved.")
                await self.events.publish({"type": "task_stopped", "task_id": task_id})
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("Research task %s failed", task_id)
            db_err = SessionLocal()
            try:
                t = db_err.query(ResearchTask).filter(ResearchTask.id == task_id).first()
                if t:
                    t.task_status = "failed"
                    t.error_message = str(exc)
                    t.completed_at = datetime.now(timezone.utc)
                    db_err.commit()
            finally:
                db_err.close()
            await self._log(task_id, "error", "exception", f"Task failed: {exc}", level="ERROR")
        finally:
            if ctx:
                ctx.status = "stopped" if (is_stop() or cancelled_exc) else "completed"
            self._active_tasks.pop(task_id, None)
            if not any(t.status == "running" for t in self._active_tasks.values()):
                self._agent_state = "idle"
            try:
                from app.api.v1.agent import invalidate_agent_cache
                invalidate_agent_cache(agency_id)
            except Exception:
                pass


workflow_manager = ResearchWorkflowManager()

