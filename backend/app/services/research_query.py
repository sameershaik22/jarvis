from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session, joinedload

from app.db.models import (
    Company,
    Contact,
    LinkedinPost,
    Person,
    PersonCompanyRole,
    Podcast,
    QualityAssessment,
    ResearchEvidence,
    ResearchTask,
    ResearchTaskLead,
)


def _parse_date(date_str: str | None, end_of_day: bool = False) -> datetime | None:
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if end_of_day and len(date_str.strip()) <= 10:
            dt = dt + timedelta(days=1) - timedelta(seconds=1)
        return dt
    except ValueError:
        return None


def _clean_display_show_name(raw_name: str | None, raw_url: str | None = None) -> str:
    """Normalize raw URLs or slugs into clean, human-readable podcast titles."""
    if not raw_name or not isinstance(raw_name, str):
        raw_name = ""
    clean = raw_name.strip()
    if clean.startswith("http://") or clean.startswith("https://") or "www." in clean or clean.startswith("/"):
        from urllib.parse import urlparse
        import re
        parsed = urlparse(clean if "://" in clean else f"https://{clean}")
        path_parts = [p for p in parsed.path.split("/") if p]
        slug_found = ""
        for p in reversed(path_parts):
            words = [w for w in re.split(r"[-_]+", p) if not w.isdigit() and len(w) > 1]
            if len(words) >= 2:
                slug_found = " ".join(words)
                break
        if slug_found:
            clean = slug_found.title()
            if "podcast" not in clean.lower() and "show" not in clean.lower():
                clean = f"{clean} Podcast"
        else:
            domain = parsed.netloc.replace("www.", "").split(".")[0].title()
            clean = f"{domain} Podcast"
    return clean or "Podcast Show"


def _build_lead_dict(
    podcast: Podcast | None,
    post: LinkedinPost | None,
    qa: QualityAssessment | None,
    host: Person | None,
    company: Company | None,
    contact: Contact | None,
    search_keyword: str | None = None,
    lead_stage: str | None = None,
    override_task_id: int | None = None,
    evidence_urls: list[str] | None = None,
) -> dict[str, Any]:
    source_type = None
    source_url = None
    if contact and contact.sources:
        source_type = contact.sources[0].source_type
        source_url = contact.sources[0].source_url

    lead_id = podcast.id if podcast else (post.id if post else 0)
    research_dt = (
        (podcast.updated_at if podcast else None)
        or (post.discovered_at if post else None)
    )
    confidence = max(
        (podcast.confidence_score if podcast else 0),
        (host.confidence_score if host else 0),
        (contact.confidence_score if contact else 0),
    )
    manual_review = bool(
        (podcast.manual_review_required if podcast else False)
        or (host.manual_review_required if host else False)
        or (qa and qa.qualification_status == "Manual Review")
        or (contact and contact.verification_status == "Manual Review Required")
    )

    notes_parts = []
    if qa and qa.assessment_notes:
        notes_parts.append(qa.assessment_notes)
    if podcast and podcast.research_notes:
        notes_parts.append(podcast.research_notes)
    if contact and contact.research_notes:
        notes_parts.append(contact.research_notes)

    raw_post_url = post.post_url if post else None
    is_li_profile_post = bool(raw_post_url and "linkedin.com/in/" in raw_post_url.lower())
    is_real_linkedin = bool(
        raw_post_url
        and "linkedin.com" in raw_post_url.lower()
        and not is_li_profile_post
    )
    is_youtube = bool(raw_post_url and ("youtube.com" in raw_post_url.lower() or "youtu.be" in raw_post_url.lower()))

    # Keep LinkedIn post URLs strictly separate from /in/ profile URLs and YouTube URLs
    clean_linkedin_url = raw_post_url if is_real_linkedin else None
    clean_original_podcast_url = (
        (podcast.original_podcast_url if podcast and podcast.original_podcast_url else None)
        or (raw_post_url if is_youtube else None)
    )

    # Strictly identify individual human podcast hosts (never channel/podcast names)
    valid_host_name = None
    if host and host.full_name:
        from app.services.host_identifier import is_valid_person_name
        pod_name = podcast.podcast_name if podcast else ""
        if is_valid_person_name(host.full_name, pod_name) and getattr(host, "role_type", "host") == "host":
            valid_host_name = host.full_name

    id_status = host.identity_status if (host and valid_host_name) else "Unverified"
    contact_status = contact.verification_status if (contact and contact.email) else "Unverified"
    if contact and contact.email_category == "channel_inquiry" and contact_status == "Verified":
        contact_status = "Unverified"

    kw_val = search_keyword or (post.keywords_matched[0] if (post and post.keywords_matched) else "General")

    raw_pod = podcast.podcast_name if podcast else (post.posting_account if post else "Podcast Show")
    clean_pod_name = _clean_display_show_name(raw_pod, raw_url=raw_post_url)
    # Never leave a bare person's name under Podcast Show if a show title or suffix is appropriate
    from app.services.host_identifier import is_valid_person_name as _is_person_name
    if _is_person_name(clean_pod_name) and not any(w in clean_pod_name.lower() for w in ("podcast", "show", "radio", "network")):
        ep_t = (podcast.episode_title if podcast else None) or ""
        import re as _re
        m_show = _re.search(r"([A-Z][A-Za-z0-9&'\- ]{3,55}(?:Podcast|Show))", ep_t, _re.IGNORECASE)
        if m_show and not _is_person_name(m_show.group(1)):
            clean_pod_name = m_show.group(1).strip()
        else:
            clean_pod_name = f"{clean_pod_name} Podcast"

    raw_comp = company.company_name if company else None
    clean_company = None
    if raw_comp and not raw_comp.strip().lower().startswith(("http://", "https://", "/")) and "www." not in raw_comp.lower():
        # Filter out legacy auto-fabricated "<Host> Media" placeholders when no website/LinkedIn backs them
        is_fabricated_media = bool(
            valid_host_name
            and raw_comp.strip().lower() == f"{valid_host_name.lower()} media"
            and not (company and (company.website or company.linkedin_url))
        )
        if not is_fabricated_media:
            clean_company = raw_comp.strip()

    effective_stage = lead_stage
    if not effective_stage:
        if qa and qa.qualification_status == "Rejected":
            effective_stage = "Rejected"
        elif qa and qa.qualification_status == "Qualified":
            effective_stage = "Qualified"
        elif qa and qa.qualification_status == "Manual Review":
            effective_stage = "Needs Review"
        elif contact and contact.email:
            effective_stage = "Email Found"
        elif clean_company:
            effective_stage = "Company Found"
        elif valid_host_name:
            effective_stage = "Host Identified"
        else:
            effective_stage = "Discovered"

    raw_meta = (post.raw_metadata if post and isinstance(post.raw_metadata, dict) else {})
    subscribers = raw_meta.get("subscriber_count") or None

    raw_last_label = raw_meta.get("last_upload_label") or (
        post.published_label
        if (post and post.published_label and post.published_label.lower() not in ("youtube", "linkedin", "apple podcasts", "web/tavily"))
        else None
    )
    last_upload_dt = post.published_at if (post and post.published_at) else _parse_date(raw_meta.get("last_upload_iso"))
    if last_upload_dt and raw_last_label and raw_last_label != last_upload_dt.strftime("%Y-%m-%d"):
        last_upload_str = f"{last_upload_dt.strftime('%Y-%m-%d')} ({raw_last_label})"
    elif last_upload_dt:
        last_upload_str = last_upload_dt.strftime("%Y-%m-%d")
    elif raw_last_label:
        last_upload_str = str(raw_last_label)
    else:
        last_upload_str = None

    video_link = (
        (post.video_url if post and post.video_url else None)
        or raw_meta.get("latest_video_url")
        or (
            clean_original_podcast_url
            if (clean_original_podcast_url and ("watch?v=" in clean_original_podcast_url or "youtu.be/" in clean_original_podcast_url or "linkedin.com" in clean_original_podcast_url))
            else None
        )
    )

    li_links_list: list[str] = []
    for cand_li in [
        clean_linkedin_url,
        host.linkedin_url if (host and valid_host_name) else None,
        (raw_post_url if is_li_profile_post else None),
        company.linkedin_url if company else None,
        *(raw_meta.get("linkedin_urls") or []),
    ]:
        if cand_li and isinstance(cand_li, str) and "linkedin.com" in cand_li.lower():
            norm_li = cand_li.strip()
            if norm_li not in li_links_list:
                li_links_list.append(norm_li)
    linkedin_links_str = " | ".join(li_links_list) if li_links_list else None

    effective_host_li = (
        (host.linkedin_url if (host and valid_host_name and host.linkedin_url) else None)
        or (raw_post_url if is_li_profile_post else None)
    )
    effective_website = company.website if (company and company.website) else (contact.official_website if contact else None)
    effective_contact_page = (contact.contact_page if (contact and contact.contact_page) else None) or raw_meta.get("contact_page")
    effective_latest_ep_date = raw_meta.get("latest_episode_date") or (
        last_upload_dt.strftime("%Y-%m-%d") if last_upload_dt else None
    )

    lead_score_val = raw_meta.get("lead_score")
    prod_opp_val = raw_meta.get("production_opportunity")
    if lead_score_val is None or prod_opp_val is None:
        from app.services.video_quality import evaluate_lead_quality_and_opportunity
        is_pod_flag = not (qa and qa.qualification_status == "Rejected")
        is_rel_flag = bool(not qa or qa.content_relevance in ("Relevant", "Partially Relevant"))
        calc_score, calc_opp = evaluate_lead_quality_and_opportunity(
            is_podcast=is_pod_flag,
            is_topic_match=is_rel_flag,
            has_youtube_or_rss=bool((podcast and podcast.youtube_channel_url) or clean_original_podcast_url),
            subscriber_count=subscribers,
            total_episodes=raw_meta.get("total_episodes"),
            publishing_frequency=raw_meta.get("publishing_frequency"),
            podcast_category=raw_meta.get("podcast_category"),
            launch_stage=raw_meta.get("launch_stage"),
            host_name=valid_host_name,
            host_linkedin_url=effective_host_li,
            company_name=clean_company,
            company_website=effective_website,
            company_linkedin_url=company.linkedin_url if company else None,
            business_email=contact.email if contact else None,
            email_category=contact.email_category if (contact and contact.email) else None,
            contact_page=effective_contact_page,
            video_quality=qa.video_quality if qa else None,
            lighting=qa.lighting if qa else None,
        )
        if lead_score_val is None:
            lead_score_val = calc_score
        if prod_opp_val is None:
            prod_opp_val = calc_opp

    src_urls_list: list[str] = []
    for cand_s in [
        *(evidence_urls or []),
        raw_post_url,
        podcast.youtube_channel_url if podcast else None,
        clean_original_podcast_url,
        effective_host_li,
        company.linkedin_url if company else None,
        effective_website,
        effective_contact_page,
        source_url,
        *(cs.source_url for cs in (contact.sources if contact and contact.sources else []) if cs.source_url),
    ]:
        if cand_s and isinstance(cand_s, str) and cand_s.strip().startswith(("http://", "https://")):
            cs_clean = cand_s.strip()
            if cs_clean not in src_urls_list:
                src_urls_list.append(cs_clean)
    research_source_urls_str = " | ".join(src_urls_list[:12]) if src_urls_list else None

    return {
        "lead_id": lead_id,
        "search_keyword": kw_val,
        "linkedin_post_id": post.id if post else None,
        "podcast_id": podcast.id if podcast else None,
        "host_id": host.id if (host and valid_host_name) else None,
        "company_id": company.id if (company and clean_company) else None,
        "contact_id": contact.id if contact else None,
        "research_task_id": override_task_id if override_task_id is not None else (post.research_task_id if post else None),
        "lead_stage": effective_stage,
        "podcast_name": clean_pod_name,
        "episode_title": podcast.episode_title if podcast else None,
        "linkedin_post_url": clean_linkedin_url,
        "video_posting_date": (
            last_upload_dt.strftime("%Y-%m-%d")
            if last_upload_dt
            else (post.published_label if post else None)
        ),
        "last_upload": last_upload_str,
        "podcast_launch_date": raw_meta.get("podcast_launch_date"),
        "first_episode_date": raw_meta.get("first_episode_date"),
        "latest_episode_date": effective_latest_ep_date,
        "total_episodes": raw_meta.get("total_episodes"),
        "publishing_frequency": raw_meta.get("publishing_frequency"),
        "podcast_category": raw_meta.get("podcast_category"),
        "country": raw_meta.get("channel_country") or raw_meta.get("channel_country_code") or "Unavailable",
        "videos_last_30d": raw_meta.get("videos_last_30d") if raw_meta.get("videos_last_30d") is not None else "Unavailable",
        "videos_last_60d": raw_meta.get("videos_last_60d") if raw_meta.get("videos_last_60d") is not None else "Unavailable",
        "video_format_types": raw_meta.get("video_format_types") or "Unavailable",
        "has_youtube_shorts": raw_meta.get("has_youtube_shorts") or "Unavailable",
        "company_industry": raw_meta.get("podcast_category") if clean_company else "Unavailable",
        "production_requirements": raw_meta.get("production_requirements") or "Unavailable",
        "subscribers": subscribers,
        "video_link": video_link,
        "linkedin_links": linkedin_links_str,
        "youtube_channel_name": podcast.youtube_channel_name if podcast else None,
        "youtube_channel_url": podcast.youtube_channel_url if podcast else None,
        "original_podcast_url": clean_original_podcast_url,
        "host_full_name": valid_host_name,
        "host_designation": host.designation if (host and valid_host_name) else None,
        "host_linkedin_url": effective_host_li,
        "host_company": clean_company,
        "company_linkedin_url": company.linkedin_url if company else None,
        "company_website": effective_website,
        "company_location": company.location if company else None,
        "business_email": contact.email if contact else None,
        "email_category": contact.email_category if contact and contact.email else None,
        "phone": contact.phone if contact else None,
        "contact_source": source_type,
        "contact_source_url": source_url,
        "contact_page": effective_contact_page,
        "video_quality_score": qa.video_score if qa else None,
        "video_quality": qa.video_quality if qa else None,
        "audio_quality": qa.audio_quality if qa else None,
        "lighting": qa.lighting if qa else None,
        "podcast_setup": qa.setup_quality if qa else None,
        "content_relevance": qa.content_relevance if qa else None,
        "qualification_status": qa.qualification_status if qa else "Pending",
        "identity_verification_status": id_status,
        "contact_verification_status": contact_status,
        "confidence_score": confidence,
        "production_opportunity": prod_opp_val,
        "lead_score": lead_score_val,
        "research_source_urls": research_source_urls_str,
        "manual_review_required": manual_review or (not valid_host_name),
        "research_date": research_dt,
        "discovered_at": research_dt.isoformat() if hasattr(research_dt, "isoformat") else (str(research_dt) if research_dt else None),
        "discovered_time": research_dt.strftime("%I:%M %p") if hasattr(research_dt, "strftime") else "Recent",
        "research_notes": " | ".join(notes_parts)[:1500] if notes_parts else None,
    }


def query_research_leads(
    db: Session,
    preset: str = "all",
    qualification_status: str | None = None,
    identity_verification_status: str | None = None,
    contact_verification_status: str | None = None,
    has_email: bool | None = None,
    company: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_quality_score: int | None = None,
    research_task_id: int | None = None,
    selected_ids: list[int] | None = None,
    search: str | None = None,
    agency_id: str = "default",
    filter_incomplete: bool = False,
) -> list[dict[str, Any]]:
    """Query joined research lead records directly from PostgreSQL/SQLAlchemy."""
    from sqlalchemy import or_

    task_link_map: dict[int, ResearchTaskLead] = {}
    try:
        q_links = db.query(ResearchTaskLead).filter(ResearchTaskLead.agency_id == agency_id)
        if research_task_id is not None:
            q_links = q_links.filter(ResearchTaskLead.research_task_id == research_task_id)
        else:
            q_links = q_links.order_by(ResearchTaskLead.id.asc())
        for lk in q_links.all():
            task_link_map[lk.linkedin_post_id] = lk
    except Exception:
        task_link_map = {}

    posts_query = db.query(LinkedinPost).filter(LinkedinPost.agency_id == agency_id)
    if research_task_id is not None:
        linked_post_ids = list(task_link_map.keys())
        if linked_post_ids:
            posts_query = posts_query.filter(
                or_(
                    LinkedinPost.research_task_id == research_task_id,
                    LinkedinPost.id.in_(linked_post_ids),
                )
            )
        else:
            posts_query = posts_query.filter(LinkedinPost.research_task_id == research_task_id)

    posts = (
        posts_query.options(
            joinedload(LinkedinPost.quality_assessment),
            joinedload(LinkedinPost.podcast)
            .joinedload(Podcast.host)
            .joinedload(Person.company_roles)
            .joinedload(PersonCompanyRole.company),
            joinedload(LinkedinPost.podcast)
            .joinedload(Podcast.contacts)
            .joinedload(Contact.sources),
        )
        .order_by(LinkedinPost.discovered_at.desc(), LinkedinPost.id.desc())
        .all()
    )

    records: list[dict[str, Any]] = []
    seen_podcast_ids: set[int] = set()
    seen_lead_podcasts: set[str] = set()
    seen_lead_hosts: set[str] = set()
    seen_lead_emails: set[str] = set()
    seen_lead_yt: set[str] = set()

    task_map: dict[int, str] = {}
    try:
        tasks = db.query(ResearchTask.id, ResearchTask.search_keyword).filter(ResearchTask.agency_id == agency_id).all()
        task_map = {t.id: t.search_keyword for t in tasks}
    except Exception:
        pass

    evidence_map: dict[tuple[str, int], list[str]] = {}
    try:
        ev_rows = (
            db.query(ResearchEvidence.entity_type, ResearchEvidence.entity_id, ResearchEvidence.source_url)
            .filter(ResearchEvidence.agency_id == agency_id)
            .all()
        )
        for et, eid, su in ev_rows:
            if su:
                evidence_map.setdefault((et, eid), []).append(su)
    except Exception:
        pass

    import re

    for post in posts:
        podcast = post.podcast
        if podcast:
            seen_podcast_ids.add(podcast.id)
        qa = post.quality_assessment
        host = podcast.host if podcast else None
        comp = None
        if host and host.company_roles:
            current_roles = [r for r in host.company_roles if r.is_current] or host.company_roles
            comp = current_roles[0].company
        contact = None
        if podcast and podcast.contacts:
            with_email = [c for c in podcast.contacts if c.email]
            contact = with_email[0] if with_email else podcast.contacts[0]
        elif host and host.contacts:
            with_email = [c for c in host.contacts if c.email]
            contact = with_email[0] if with_email else host.contacts[0]

        ev_list: list[str] = []
        ev_list.extend(evidence_map.get(("linkedin_post", post.id), []))
        if podcast:
            ev_list.extend(evidence_map.get(("podcast", podcast.id), []))
        if host:
            ev_list.extend(evidence_map.get(("person", host.id), []))
        if comp:
            ev_list.extend(evidence_map.get(("company", comp.id), []))
        if contact:
            ev_list.extend(evidence_map.get(("contact", contact.id), []))

        lk_obj = task_link_map.get(post.id)
        if research_task_id is not None and lk_obj is not None and lk_obj.lead_stage == "FilteredOut":
            continue
        eff_tid = research_task_id if (research_task_id is not None and lk_obj is not None) else (lk_obj.research_task_id if lk_obj else post.research_task_id)
        lead = _build_lead_dict(
            podcast,
            post,
            qa,
            host,
            comp,
            contact,
            search_keyword=task_map.get(eff_tid) if eff_tid else None,
            lead_stage=lk_obj.lead_stage if lk_obj else None,
            override_task_id=eff_tid,
            evidence_urls=ev_list,
        )
        if filter_incomplete:
            has_host = bool(lead.get("host_full_name"))
            has_email = bool(lead.get("business_email"))
            if not has_host and not has_email:
                continue

        # Lead deduplication across multiple posts/videos of the same show or host
        GENERIC_TITLES = {
            "podcast", "podcasts", "real estate podcast", "real estate podcast in us",
            "saas podcast", "tech podcast", "ai podcast", "general", "unresolved podcast",
            "real estate", "commercial real estate", "property podcast", "show", "shows",
        }
        pod_raw = (lead.get("podcast_name") or "").strip()
        clean_p = re.sub(r"[^\w\s]", "", pod_raw.lower()).strip()

        host_raw = (lead.get("host_full_name") or "").strip()
        clean_h = re.sub(r"[^\w\s]", "", host_raw.lower()).strip()

        email_val = (lead.get("business_email") or "").strip().lower()
        yt_u = (lead.get("youtube_channel_url") or "").strip().lower().rstrip("/")

        is_dup = False
        if email_val and email_val not in ("searching...", "not public", "none") and email_val in seen_lead_emails:
            is_dup = True
        elif clean_h and clean_h not in ("pending id", "unverified host", "none") and len(clean_h) >= 4 and clean_h in seen_lead_hosts:
            is_dup = True
        elif clean_p and clean_p not in GENERIC_TITLES and len(clean_p) >= 8 and clean_p in seen_lead_podcasts:
            is_dup = True
        elif yt_u and yt_u in seen_lead_yt:
            is_dup = True

        if is_dup:
            continue

        if email_val and email_val not in ("searching...", "not public", "none"):
            seen_lead_emails.add(email_val)
        if clean_h and clean_h not in ("pending id", "unverified host", "none") and len(clean_h) >= 4:
            seen_lead_hosts.add(clean_h)
        if clean_p and clean_p not in GENERIC_TITLES and len(clean_p) >= 8:
            seen_lead_podcasts.add(clean_p)
        if yt_u:
            seen_lead_yt.add(yt_u)

        records.append(lead)

    # Also include standalone podcasts that weren't attached to a LinkedinPost (if any)
    standalone_podcasts = (
        db.query(Podcast)
        .filter(Podcast.agency_id == agency_id, Podcast.linkedin_post_id.is_(None))
        .options(
            joinedload(Podcast.host).joinedload(Person.company_roles).joinedload(PersonCompanyRole.company),
            joinedload(Podcast.contacts).joinedload(Contact.sources),
        )
        .all()
    )
    for podcast in standalone_podcasts:
        if podcast.id in seen_podcast_ids:
            continue
        host = podcast.host
        comp = host.company_roles[0].company if host and host.company_roles else None
        contact = podcast.contacts[0] if podcast.contacts else None
        lead = _build_lead_dict(podcast, None, None, host, comp, contact)

        pod_raw = (lead.get("podcast_name") or "").strip()
        clean_p = re.sub(r"[^\w\s]", "", pod_raw.lower()).strip()
        host_raw = (lead.get("host_full_name") or "").strip()
        clean_h = re.sub(r"[^\w\s]", "", host_raw.lower()).strip()
        email_val = (lead.get("business_email") or "").strip().lower()
        yt_u = (lead.get("youtube_channel_url") or "").strip().lower().rstrip("/")

        is_dup = False
        if email_val and email_val not in ("searching...", "not public", "none") and email_val in seen_lead_emails:
            is_dup = True
        elif clean_h and clean_h not in ("pending id", "unverified host", "none") and len(clean_h) >= 4 and clean_h in seen_lead_hosts:
            is_dup = True
        elif clean_p and clean_p not in GENERIC_TITLES and len(clean_p) >= 8 and clean_p in seen_lead_podcasts:
            is_dup = True
        elif yt_u and yt_u in seen_lead_yt:
            is_dup = True

        if is_dup:
            continue

        if email_val and email_val not in ("searching...", "not public", "none"):
            seen_lead_emails.add(email_val)
        if clean_h and clean_h not in ("pending id", "unverified host", "none") and len(clean_h) >= 4:
            seen_lead_hosts.add(clean_h)
        if clean_p and clean_p not in GENERIC_TITLES and len(clean_p) >= 8:
            seen_lead_podcasts.add(clean_p)
        if yt_u:
            seen_lead_yt.add(yt_u)

        records.append(lead)

    # Apply filters
    dt_from = _parse_date(date_from, end_of_day=False)
    dt_to = _parse_date(date_to, end_of_day=True)
    selected_set = set(selected_ids) if selected_ids else None

    filtered: list[dict[str, Any]] = []
    for r in records:
        if selected_set is not None and r["lead_id"] not in selected_set:
            continue
        if research_task_id is not None and r["research_task_id"] != research_task_id:
            continue
        if preset == "qualified" and r["qualification_status"] != "Qualified":
            continue
        if preset == "verified" and not (
            r["identity_verification_status"] == "Verified"
            and r["contact_verification_status"] == "Verified"
        ):
            continue
        if preset == "email_available" and not r["business_email"]:
            continue
        if preset == "manual_review" and not (
            r["manual_review_required"]
            or r["qualification_status"] == "Manual Review"
            or r["identity_verification_status"] in ("Manual Review Required", "Possible Match")
            or r["contact_verification_status"] in ("Manual Review Required", "Possible Match")
        ):
            continue

        if qualification_status and r["qualification_status"] != qualification_status:
            continue
        if identity_verification_status and r["identity_verification_status"] != identity_verification_status:
            continue
        if contact_verification_status and r["contact_verification_status"] != contact_verification_status:
            continue
        if has_email is True and not r["business_email"]:
            continue
        if has_email is False and r["business_email"]:
            continue
        if company and company.lower() not in (r["host_company"] or "").lower():
            continue
        if min_quality_score is not None and (r["video_quality_score"] or 0) < min_quality_score:
            continue
        if dt_from and r["research_date"]:
            rd = r["research_date"]
            if rd.tzinfo is None:
                rd = rd.replace(tzinfo=timezone.utc)
            if rd < dt_from:
                continue
        if dt_to and r["research_date"]:
            rd = r["research_date"]
            if rd.tzinfo is None:
                rd = rd.replace(tzinfo=timezone.utc)
            if rd > dt_to:
                continue
        if search:
            q = search.lower()
            hay = " ".join(
                str(r.get(k) or "")
                for k in ("podcast_name", "episode_title", "host_full_name", "host_company", "business_email", "search_keyword")
            ).lower()
            if q not in hay:
                continue

        filtered.append(r)

    return filtered


def compute_dashboard_statistics(db: Session, agency_id: str = "default") -> dict[str, int]:
    from sqlalchemy import text

    stmt = text(
        """
        SELECT
            (SELECT count(*) FROM research_tasks WHERE agency_id = :aid) AS total_tasks,
            (SELECT count(*) FROM linkedin_posts WHERE agency_id = :aid) AS linkedin_videos,
            (SELECT count(*) FROM quality_assessments WHERE agency_id = :aid AND qualification_status = 'Qualified') AS qualified,
            (SELECT count(*) FROM quality_assessments WHERE agency_id = :aid AND qualification_status = 'Rejected') AS rejected,
            (SELECT count(*) FROM people WHERE agency_id = :aid AND role_type = 'host') AS hosts_identified,
            (SELECT count(*) FROM companies WHERE agency_id = :aid) AS companies_identified,
            (SELECT count(*) FROM contacts WHERE agency_id = :aid AND email IS NOT NULL AND email != '') AS emails_discovered,
            (SELECT count(*) FROM contacts WHERE agency_id = :aid AND verification_status = 'Verified') AS verified_contacts,
            (SELECT count(*) FROM quality_assessments WHERE agency_id = :aid AND qualification_status = 'Manual Review') AS manual_qa,
            (SELECT count(*) FROM people WHERE agency_id = :aid AND manual_review_required = TRUE) AS manual_people,
            (SELECT count(*) FROM podcasts WHERE agency_id = :aid AND manual_review_required = TRUE) AS manual_podcasts
        """
    )
    row = db.execute(stmt, {"aid": agency_id}).fetchone()
    if row:
        m = row._mapping
        return {
            "total_research_tasks": int(m["total_tasks"] or 0),
            "linkedin_videos_discovered": int(m["linkedin_videos"] or 0),
            "qualified_podcasts": int(m["qualified"] or 0),
            "rejected_videos": int(m["rejected"] or 0),
            "hosts_identified": int(m["hosts_identified"] or 0),
            "companies_identified": int(m["companies_identified"] or 0),
            "emails_discovered": int(m["emails_discovered"] or 0),
            "verified_contacts": int(m["verified_contacts"] or 0),
            "pending_manual_reviews": max(
                int(m["manual_qa"] or 0), int(m["manual_people"] or 0), int(m["manual_podcasts"] or 0)
            ),
        }

    return {
        "total_research_tasks": 0,
        "linkedin_videos_discovered": 0,
        "qualified_podcasts": 0,
        "rejected_videos": 0,
        "hosts_identified": 0,
        "companies_identified": 0,
        "emails_discovered": 0,
        "verified_contacts": 0,
        "pending_manual_reviews": 0,
    }

