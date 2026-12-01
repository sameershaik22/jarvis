from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_agency_id
from app.db.models import AgentActivityLog, AgentMessage, ResearchTask
from app.db.session import get_db
from app.schemas.agent import (
    AgentCommandRequest,
    AgentCommandResponse,
    AgentStartRequest,
    AgentStatusResponse,
    AgentTaskSummary,
)
from app.services.browser_controller import browser_controller
from app.services.browser_manager import browser_manager
from app.services.chat_command import handle_jarvis_command
from app.services.research_workflow import workflow_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])


def _task_to_summary(task: ResearchTask) -> AgentTaskSummary:
    return AgentTaskSummary(
        id=task.id,
        user_instruction=task.user_instruction,
        search_keyword=task.search_keyword,
        task_status=task.task_status,
        current_stage=task.current_stage,
        current_url=task.current_url,
        progress=task.progress,
        max_posts=task.max_posts,
        quality_threshold=task.quality_threshold,
        started_at=task.started_at,
        completed_at=task.completed_at,
        error_message=task.error_message,
        created_at=task.created_at,
    )


@router.post("/start", response_model=AgentTaskSummary)
async def start_research(
    payload: AgentStartRequest,
    agency_id: str = Depends(get_agency_id),
) -> AgentTaskSummary:
    invalidate_agent_cache(agency_id)
    task = await workflow_manager.start_task(
        instruction=payload.instruction,
        search_keyword=payload.search_keyword,
        max_posts=payload.max_posts,
        quality_threshold=payload.quality_threshold,
        use_browser=payload.use_browser,
        agency_id=agency_id,
    )
    invalidate_agent_cache(agency_id)
    return _task_to_summary(task)


@router.post("/pause")
async def pause_research(task_id: int | None = None, agency_id: str = Depends(get_agency_id)) -> dict[str, bool]:
    invalidate_agent_cache(agency_id)
    return {"paused": await workflow_manager.pause_task(task_id)}


@router.post("/resume")
async def resume_research(task_id: int | None = None, agency_id: str = Depends(get_agency_id)) -> dict[str, bool]:
    invalidate_agent_cache(agency_id)
    return {"resumed": await workflow_manager.resume_task(task_id)}


@router.post("/stop")
async def stop_research(task_id: int | None = None, agency_id: str = Depends(get_agency_id)) -> dict[str, bool]:
    invalidate_agent_cache(agency_id)
    stopped = await workflow_manager.stop_task(task_id)
    invalidate_agent_cache(agency_id)
    return {"stopped": stopped}


# High-performance in-memory cache partitioned per tenant/workspace
_cached_stats: dict[str, tuple[float, dict[str, Any]]] = {}
_cached_leads: dict[str, tuple[float, list[Any]]] = {}
_cached_status_responses: dict[str, tuple[float, AgentStatusResponse]] = {}


def invalidate_agent_cache(agency_id: str | None = None) -> None:
    """Invalidate in-memory status & lead caches so freshly retrieved leads appear immediately in UI."""
    global _cached_stats, _cached_leads, _cached_status_responses
    if agency_id:
        for k in list(_cached_stats.keys()):
            if k == agency_id or k.startswith(f"{agency_id}:"):
                _cached_stats.pop(k, None)
        for k in list(_cached_leads.keys()):
            if k == agency_id or k.startswith(f"{agency_id}:"):
                _cached_leads.pop(k, None)
        for k in list(_cached_status_responses.keys()):
            if k == agency_id or k.startswith(f"{agency_id}:"):
                _cached_status_responses.pop(k, None)
    else:
        _cached_stats.clear()
        _cached_leads.clear()
        _cached_status_responses.clear()


@router.get("/status", response_model=AgentStatusResponse)
async def get_agent_status(
    task_id: int | None = None,
    agency_id: str = Depends(get_agency_id),
    db: Session = Depends(get_db),
) -> AgentStatusResponse:
    global _cached_stats, _cached_leads, _cached_status_responses
    now = time.time()
    cache_key = f"{agency_id}:{task_id if task_id is not None else 'auto'}"

    # Fast-path cache return (short TTL while running, cleared on every lead/log update)
    cached_entry = _cached_status_responses.get(cache_key)
    ttl = 1.0 if workflow_manager.agent_state == "running" else 2.5
    if cached_entry and (now - cached_entry[0]) < ttl:
        cached_resp = cached_entry[1]
        cached_resp.agent_state = workflow_manager.agent_state  # type: ignore[assignment]
        session = browser_manager.get_session(agency_id)
        cached_resp.bridge_connected = session.is_local_connected
        cached_resp.device_name = session.device_name if session.is_local_connected else None
        return cached_resp

    active_task = None
    all_recent_tasks: list[ResearchTask] = []
    logs = []
    messages = []
    try:
        # Auto-heal: Any DB task still marked running/pending without an active in-memory worker is stale from a restart
        active_mem_ids = {
            tid for tid, ctx in workflow_manager._active_tasks.items()
            if ctx.status in ("running", "paused")
        }
        stale_tasks = (
            db.query(ResearchTask)
            .filter(ResearchTask.agency_id == agency_id, ResearchTask.task_status.in_(["running", "pending"]))
            .all()
        )
        healed = False
        for st in stale_tasks:
            if st.id not in active_mem_ids:
                st.task_status = "stopped"
                st.current_stage = "stopped"
                healed = True
        if healed:
            db.commit()

        recent_tasks_rows = (
            db.query(ResearchTask)
            .filter(ResearchTask.agency_id == agency_id)
            .order_by(ResearchTask.id.desc())
            .limit(12)
            .all()
        )
        # Keep currently running/paused tasks first, then newest historical tasks (up to 6 total)
        running_rows = [t for t in recent_tasks_rows if t.task_status in ("running", "paused")]
        other_rows = [t for t in recent_tasks_rows if t.task_status not in ("running", "paused")]
        all_recent_tasks = running_rows + other_rows[: max(1, 6 - len(running_rows))]

        if task_id is not None:
            active_task = (
                db.query(ResearchTask)
                .filter(ResearchTask.id == task_id, ResearchTask.agency_id == agency_id)
                .first()
            )
        if active_task is None and workflow_manager.active_task_id is not None:
            active_task = (
                db.query(ResearchTask)
                .filter(ResearchTask.id == workflow_manager.active_task_id, ResearchTask.agency_id == agency_id)
                .first()
            )
        if active_task is None and recent_tasks_rows:
            active_task = recent_tasks_rows[0]

        log_q = db.query(AgentActivityLog).filter(AgentActivityLog.agency_id == agency_id)
        if active_task is not None:
            log_q = log_q.filter(AgentActivityLog.research_task_id == active_task.id)
        logs = log_q.order_by(AgentActivityLog.id.desc()).limit(25).all()

        recent_messages = (
            db.query(AgentMessage)
            .filter(AgentMessage.agency_id == agency_id)
            .order_by(AgentMessage.id.desc())
            .limit(50)
            .all()
        )
        messages = list(reversed(recent_messages))
    except Exception as db_exc:
        logger.warning("DB query notice in get_agent_status: %s", db_exc)
        try:
            db.rollback()
        except Exception:
            pass
        if cached_entry:
            return cached_entry[1]

    session = browser_manager.get_session(agency_id)
    selected_is_running = bool(active_task and active_task.task_status == "running")
    running_now = workflow_manager.agent_state == "running" and workflow_manager.active_task_id is not None
    if session.is_local_connected:
        status_info = await session.compute_browser_status()
        cur_url = session.current_url or (active_task.current_url if selected_is_running else None)
        browser_active = True
        shot = session.last_screenshot_path
    else:
        status_info = await browser_controller.compute_browser_status()
        cur_url = browser_controller.current_url or (active_task.current_url if selected_is_running else None)
        browser_active = browser_controller.is_active
        shot = await browser_controller.get_live_screenshot()

    cur_site = urlparse(cur_url).netloc if cur_url else None
    shot_url = f"/api/v1/agent/screenshot?agency_id={agency_id}" if shot and Path(shot).exists() else None

    # Cached Neon PostgreSQL queries per workspace & selected task
    from app.services.research_query import compute_dashboard_statistics, query_research_leads
    cached_s = _cached_stats.get(agency_id)
    if not cached_s or (now - cached_s[0]) > 3.0:
        try:
            stats_val = dict(compute_dashboard_statistics(db, agency_id=agency_id))
            _cached_stats[agency_id] = (now, stats_val)
        except Exception:
            stats_val = dict(cached_s[1]) if cached_s else {}
    else:
        stats_val = dict(cached_s[1])

    task_id_for_leads = active_task.id if active_task else None
    cached_l = _cached_leads.get(cache_key)
    if not cached_l or (now - cached_l[0]) > 1.5:
        try:
            if task_id_for_leads is not None:
                leads_val = query_research_leads(
                    db=db,
                    agency_id=agency_id,
                    research_task_id=task_id_for_leads,
                    filter_incomplete=False,
                )
            else:
                leads_val = query_research_leads(db=db, agency_id=agency_id, filter_incomplete=False)[:50]
            _cached_leads[cache_key] = (now, leads_val)
        except Exception:
            leads_val = cached_l[1] if cached_l else []
    else:
        leads_val = cached_l[1]

    # Attach exact per-task counts cleanly into stats payload
    stats_val["task_discovered_count"] = len(leads_val)
    stats_val["task_qualified_count"] = sum(1 for l in leads_val if l.get("qualification_status") == "Qualified")
    stats_val["task_hosts_count"] = sum(1 for l in leads_val if l.get("host_full_name"))
    stats_val["task_emails_count"] = sum(1 for l in leads_val if l.get("business_email"))

    resp = AgentStatusResponse(
        agent_state=workflow_manager.agent_state,  # type: ignore[arg-type]
        browser_active=browser_active,
        browser_status=status_info["browser_status"],
        bridge_connected=session.is_local_connected,
        device_name=session.device_name if session.is_local_connected else None,
        agency_id=agency_id,
        linkedin_authenticated=status_info["linkedin_authenticated"],
        youtube_authenticated=status_info["youtube_authenticated"],
        current_url=cur_url,
        current_website=cur_site,
        latest_screenshot_url=shot_url,
        active_task=_task_to_summary(active_task) if active_task else None,
        active_tasks=[_task_to_summary(t) for t in all_recent_tasks],
        recent_logs=list(reversed(logs)),
        messages=messages,
        recent_leads=leads_val,
        stats=stats_val,
    )
    _cached_status_responses[cache_key] = (time.time(), resp)
    return resp


@router.post("/browser/launch")
async def launch_external_browser(
    payload: dict[str, Any] | None = None,
    agency_id: str = Depends(get_agency_id),
) -> dict[str, Any]:
    """Launch visible external Chrome window on desktop or local agent."""
    target = (payload or {}).get("target", "linkedin")
    session = browser_manager.get_session(agency_id)
    if session.is_local_connected:
        return await session.launch_external_browser(target=target)
    return await browser_controller.launch_external_browser(target=target)


@router.post("/browser/close")
async def close_external_browser(agency_id: str = Depends(get_agency_id)) -> dict[str, Any]:
    """Close external Chrome window."""
    session = browser_manager.get_session(agency_id)
    if session.is_local_connected:
        return await session.close_external_browser()
    return await browser_controller.close_external_browser()


@router.post("/browser/reconnect")
async def reconnect_external_browser(
    payload: dict[str, Any] | None = None,
    agency_id: str = Depends(get_agency_id),
) -> dict[str, Any]:
    """Close and cleanly restart external Chrome window."""
    target = (payload or {}).get("target", "linkedin")
    session = browser_manager.get_session(agency_id)
    if session.is_local_connected:
        return await session.reconnect_external_browser(target=target)
    return await browser_controller.reconnect_external_browser(target=target)


@router.post("/command", response_model=AgentCommandResponse)
async def send_command(
    payload: AgentCommandRequest,
    agency_id: str = Depends(get_agency_id),
    db: Session = Depends(get_db),
) -> AgentCommandResponse:
    _cached_status_responses.pop(agency_id, None)
    res = await handle_jarvis_command(db, payload.command, agency_id=agency_id)
    return AgentCommandResponse(**res)


@router.get("/screenshot")
def get_latest_screenshot(agency_id: str = Depends(get_agency_id)) -> FileResponse:
    session = browser_manager.get_session(agency_id)
    shot = session.last_screenshot_path or browser_controller.last_screenshot_path
    if not shot or not Path(shot).exists():
        raise HTTPException(status_code=404, detail="No browser screenshot captured yet.")
    return FileResponse(path=shot, media_type="image/png", filename=Path(shot).name)


@router.get("/events")
async def stream_agent_events() -> StreamingResponse:
    queue = workflow_manager.events.subscribe()

    async def event_generator():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'agent_state': workflow_manager.agent_state})}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield f"data: {json.dumps({'type': 'heartbeat', 'agent_state': workflow_manager.agent_state})}\n\n"
        finally:
            workflow_manager.events.unsubscribe(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

