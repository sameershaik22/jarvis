from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import urllib.request
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from app.config import get_settings

logger = logging.getLogger(__name__)

_gemini_cooldown_until: float = 0.0


def _call_gemini_sync(
    prompt: str, inline_parts: list[dict[str, Any]] | None = None, json_mode: bool = True
) -> dict[str, Any] | None:
    global _gemini_cooldown_until
    if time.monotonic() < _gemini_cooldown_until:
        return None
    settings = get_settings()
    if settings.environment == "test" or not settings.gemini_api_key or not settings.gemini_api_key.strip():
        return None
    model = settings.gemini_model or "gemini-flash-latest"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if inline_parts:
        parts.extend(inline_parts)
    payload: dict[str, Any] = {"contents": [{"parts": parts}]}
    if json_mode:
        payload["generationConfig"] = {"response_mime_type": "application/json"}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": settings.gemini_api_key.strip()},
    )
    for attempt in range(1):
        try:
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                data = json.loads(resp.read().decode())
                cand = data.get("candidates", [])
                if cand:
                    text_out = cand[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    logger.info("Gemini (%s) response: %d chars", model, len(text_out))
                    if json_mode:
                        return json.loads(text_out)
                    return {"text": text_out}
        except Exception as exc:  # noqa: BLE001
            _gemini_cooldown_until = time.monotonic() + 300.0
            logger.warning("Gemini call attempt %d error: %s (cooling down 300s)", attempt + 1, exc)
    return None


def _parse_human_number(num_str: str, suffix: str = "") -> int | None:
    try:
        val = float(num_str.replace(",", "").strip())
        s = (suffix or "").strip().lower()
        if s == "k":
            val *= 1_000
        elif s == "m":
            val *= 1_000_000
        return int(val)
    except Exception:
        return None


def _normalize_prompt_typos(text: str) -> str:
    """Fix common natural-language typing errors in podcast/subscriber/region prompts."""
    import re

    out = text or ""
    replacements = [
        (r"\bpoadcasts?\b|\bpodcats?\b|\bpodacsts?\b", "podcast"),
        (r"\bsubscripers?\b|\bsubcribers?\b|\bsubscibers?\b|\bsubscribres?\b", "subscribers"),
        (r"\bfolowers?\b|\bfollwers?\b", "followers"),
        (r"\blinkden\b|\blinkdin\b", "linkedin"),
        (r"\bepisods?\b|\bepisod\b", "episodes"),
        (r"\bintervews?\b", "interview"),
        (r"\brealestate\b", "real estate"),
    ]
    for pat, rep in replacements:
        out = re.sub(pat, rep, out, flags=re.IGNORECASE)
    return out


def analyze_prompt_deterministically(command: str) -> dict[str, Any]:
    """Parse user prompt into structured search topic, multi-region filters, subscriber ranges, and search queries."""
    import re

    raw = _normalize_prompt_typos((command or "").strip())
    lower = raw.lower()

    # 1. Detect ALL requested regions / countries (e.g. "in US and UK" -> ["US", "GB"])
    region_rules = [
        ("US", "US", r"\b(us|usa|u\.s\.?|united states|america|american)\b"),
        ("GB", "UK", r"\b(uk|u\.k\.?|united kingdom|britain|british|england|london)\b"),
        ("IN", "India", r"\b(india|indian|mumbai|bangalore|bengaluru|delhi)\b"),
        ("CA", "Canada", r"\b(canada|canadian|toronto|vancouver)\b"),
        ("AU", "Australia", r"\b(australia|australian|sydney|melbourne)\b"),
        ("AE", "UAE", r"\b(uae|dubai|abu dhabi)\b"),
    ]
    country_codes: list[str] = []
    region_labels: list[str] = []
    for code, lbl, pat in region_rules:
        if re.search(pat, lower):
            if code not in country_codes:
                country_codes.append(code)
                region_labels.append(lbl)
    explicit_regions = bool(country_codes)
    if not country_codes:
        country_codes = ["US"]
    country_code = country_codes[0]

    # 2. Detect active upload window (default 31 days)
    active_days = get_settings().research_active_max_days
    m_days = re.search(r"\b(?:last|past|within)\s+(\d+)\s*(day|week|month|year)s?\b", lower)
    if m_days:
        qty = int(m_days.group(1))
        unit = m_days.group(2)
        if unit == "day":
            active_days = max(1, qty)
        elif unit == "week":
            active_days = max(1, qty * 7)
        elif unit == "month":
            active_days = max(1, qty * 31)
        elif unit == "year":
            active_days = max(1, qty * 365)
    elif re.search(r"\b(?:last|past)\s+week\b", lower):
        active_days = 7
    elif re.search(r"\b(?:last|past)\s+month\b", lower):
        active_days = 31

    # 3. Launch stage (newly launched vs established vs any)
    launch_stage = "any"
    if re.search(r"\b(newly\s+launched|new\s+podcasts?|just\s+launched|recently\s+started|fresh\s+podcasts?)\b", lower):
        launch_stage = "newly_launched"
    elif re.search(r"\b(established|long[\s\-]running|veteran|mature)\b", lower):
        launch_stage = "established"

    # 4. Subscriber / follower RANGE FIRST (e.g. "30k to 50k subscribers", "subscriber count (between 1,000 and 40,000)", "1,000-50,000")
    min_subscribers: int | None = None
    max_subscribers: int | None = None
    range_matches = list(
        re.finditer(
            r"(?:subscriber(?:s|\s+count|\s+range)?|followers?)[^\d\n]{0,20}"
            r"(\d[\d,\.]*)\s*([km]?)\s*(?:to|and|-|–|—)\s*(\d[\d,\.]*)\s*([km]?)\+?",
            lower,
        )
    ) + list(
        re.finditer(
            r"(?:under|between|from|within|around|with)?\s*"
            r"(\d[\d,\.]*)\s*([km]?)\s*(?:to|and|-|–|—)\s*"
            r"(\d[\d,\.]*)\s*([km]?)\+?\s*(?:subscribers?|subs?|followers?)",
            lower,
        )
    )
    if range_matches:
        mins_found: list[int] = []
        maxs_found: list[int] = []
        for m_r in range_matches:
            n1, s1, n2, s2 = m_r.group(1), m_r.group(2), m_r.group(3), m_r.group(4)
            if not s1 and s2:
                s1 = s2
            v1 = _parse_human_number(n1, s1)
            v2 = _parse_human_number(n2, s2)
            if v1 is not None and v2 is not None and (v1 >= 100 or v2 >= 100):
                mins_found.append(min(v1, v2))
                maxs_found.append(max(v1, v2))
        if mins_found and maxs_found:
            min_subscribers = min(mins_found)
            max_subscribers = max(maxs_found)
    else:
        m_min_sub = re.search(
            r"(?:at\s+least|min(?:imum)?|more\s+than|above|over|>=\s*|>\s*)(\d[\d,\.]*)\s*([km]?)\+?\s*(?:subscribers?|subs?|followers?)",
            lower,
        )
        if not m_min_sub:
            m_min_sub = re.search(r"\b(\d[\d,\.]*)\s*([km]?)\+\s*(?:subscribers?|subs?|followers?)", lower)
        if m_min_sub:
            min_subscribers = _parse_human_number(m_min_sub.group(1), m_min_sub.group(2))

        m_max_sub = re.search(
            r"(?:under|less\s+than|below|up\s+to|max(?:imum)?|<=\s*|<\s*)(\d[\d,\.]*)\s*([km]?)\s*(?:subscribers?|subs?|followers?)",
            lower,
        )
        if m_max_sub:
            max_subscribers = _parse_human_number(m_max_sub.group(1), m_max_sub.group(2))

    # 5. Episode count bounds
    min_episodes: int | None = None
    max_episodes: int | None = None
    m_min_ep = re.search(r"(?:at\s+least|min(?:imum)?|more\s+than|>\s*)(\d+)\s*episodes?", lower)
    if m_min_ep:
        min_episodes = int(m_min_ep.group(1))
    m_max_ep = re.search(r"(?:under|less\s+than|below|max(?:imum)?|<\s*)(\d+)\s*episodes?", lower)
    if m_max_ep:
        max_episodes = int(m_max_ep.group(1))

    # 6. Publishing frequency preference
    pub_freq: str | None = None
    if re.search(r"\bweekly\b", lower):
        pub_freq = "Weekly"
    elif re.search(r"\bbi[\s\-]?weekly\b", lower):
        pub_freq = "Bi-Weekly"
    elif re.search(r"\bmonthly\b", lower):
        pub_freq = "Monthly"
    elif re.search(r"\bdaily\b", lower):
        pub_freq = "Daily"

    # 7. Category inference
    podcast_category: str | None = None
    category_map = [
        (("real estate", "property", "multifamily", "commercial real estate", "proptech", "mortgage"), "Real Estate"),
        (("saas", "b2b", "software", "tech", "developer", "startup", "ai ", "artificial intelligence", "cloud"), "Technology & SaaS"),
        (("finance", "fintech", "investing", "wealth", "private equity", "venture capital", "vc", "crypto"), "Finance & Investing"),
        (("marketing", "growth", "seo", "agency", "ecommerce", "branding", "sales"), "Marketing & Growth"),
        (("health", "medical", "wellness", "fitness", "biotech"), "Health & Wellness"),
        (("founder", "entrepreneur", "business", "leadership", "ceo"), "Business & Entrepreneurship"),
    ]
    for keys, label in category_map:
        if any(k in lower for k in keys):
            podcast_category = label
            break

    # 8. Platforms
    platforms = ["youtube", "linkedin", "rss"]
    if "only youtube" in lower or "youtube only" in lower:
        platforms = ["youtube"]
    elif "only linkedin" in lower or "linkedin only" in lower:
        platforms = ["linkedin"]

    # 9. Strip filter/range/region & multi-line brief clauses cleanly so topic stays tight & searchable
    cleaned_for_topic = raw
    is_structured_brief = len(raw) > 140 or bool(re.search(r"\b(?:your\s+primary\s+task|for\s+every\s+lead|prioritize\s+channels)\b", lower))
    if is_structured_brief:
        if podcast_category == "Real Estate":
            topic = "Real Estate Podcast"
        elif podcast_category == "Technology & SaaS":
            topic = "Tech & SaaS Podcast"
        elif podcast_category == "Finance & Investing":
            topic = "Finance Podcast"
        elif podcast_category == "Marketing & Growth":
            topic = "Marketing Podcast"
        elif podcast_category == "Health & Wellness":
            topic = "Health Podcast"
        elif "business" in lower or "production" in lower or "creator" in lower:
            topic = "Business Podcast"
        else:
            topic = "Podcast"
    else:
        filter_strip_patterns = [
            r"(?:with|having|under|between|from|within|around)?\s*\d[\d,\.]*\s*[km]?\s*(?:to|and|-|–|—)\s*\d[\d,\.]*\s*[km]?\+?\s*(?:subscribers?|subs?|followers?)",
            r"\b(?:with|having)?\s*(?:at\s+least|min(?:imum)?|more\s+than|above|over|under|less\s+than|below|up\s+to|max(?:imum)?)\s*\d[\d,\.]*\s*[km]?\+?\s*(?:subscribers?|subs?|followers?|episodes?)\b",
            r"\b\d[\d,\.]*\s*[km]?\+\s*(?:subscribers?|subs?|followers?|episodes?)\b",
            r"\b(?:uploaded|posted|active|published|launched|started)\s+(?:in\s+the\s+|within\s+the\s+|at\s+least\s+)?(?:last|past)?\s*\d*\s*(?:days?|weeks?|months?|years?|week|month)\b",
            r"\b(?:newly\s+launched|established|weekly|bi-?weekly|monthly)\b",
            r"\b(?:with|and)\s+(?:their\s+)?(?:business\s+emails?|emails?|linkedin(?:\s+profiles?|\s+links?)?|subscribers?|followers?|company\s+profiles?|websites?|contact\s+pages?)\b",
            r"\b(?:from|on)\s+(?:both\s+)?(?:youtube\s+and\s+linkedin|linkedin\s+and\s+youtube|youtube|linkedin)\b",
            r"\bin\s+(?:the\s+)?(?:us|usa|uk|united states|united kingdom|india|canada|australia|uae)(?:\s*(?:,|and)\s*(?:the\s+)?(?:us|usa|uk|united states|united kingdom|india|canada|australia|uae))*\b",
        ]
        for fp in filter_strip_patterns:
            cleaned_for_topic = re.sub(fp, " ", cleaned_for_topic, flags=re.IGNORECASE)
        cleaned_for_topic = re.sub(r"\s+", " ", cleaned_for_topic).strip(" ,.;:-")
        topic = extract_keyword_from_text(cleaned_for_topic or raw)

    # Build intelligent search queries tailored to regions, niche & subscriber scale (saves API/token waste)
    search_queries: list[str] = []
    is_generic_podcast = topic.lower() in ("podcast", "podcasts", "general podcast")
    active_regs = region_labels if region_labels else ["US"]
    is_small_scale = max_subscribers is not None and max_subscribers <= 100000
    scale_terms = ["indie", "small business", "boutique", "growing"] if is_small_scale else ["business founder", "entrepreneurship", "tech SaaS"]
    for reg in active_regs:
        reg_alt = "British" if reg == "UK" else reg
        if is_generic_podcast:
            if is_small_scale:
                search_queries.extend([
                    f"{reg} indie podcast host",
                    f"{reg_alt} small business podcast channel",
                    f"{reg} startup founder podcast interview",
                    f"{reg} niche podcast episode",
                ])
            else:
                search_queries.extend([
                    f"{reg} business founder podcast channel",
                    f"{reg} entrepreneurship marketing podcast",
                    f"{reg} tech SaaS podcast interview",
                    f"{reg} real estate investing podcast",
                ])
        else:
            if explicit_regions:
                if is_small_scale:
                    search_queries.append(f"{reg} indie {topic}")
                    search_queries.append(f"{reg_alt} {topic} host interview")
                else:
                    search_queries.append(f"{topic} {reg}")
                    search_queries.append(f"{topic} {reg} host interview")
            else:
                search_queries.append(f"indie {topic}" if is_small_scale else topic)
                search_queries.append(f"{topic} host interview")
                search_queries.append(f"{topic} founder")
    search_queries = list(dict.fromkeys(search_queries))[:6]

    sub_summary = ""
    if min_subscribers is not None and max_subscribers is not None:
        sub_summary = f", Subscribers={min_subscribers:,}-{max_subscribers:,}"
    elif min_subscribers is not None:
        sub_summary = f", MinSubs={min_subscribers:,}+"
    elif max_subscribers is not None:
        sub_summary = f", MaxSubs<={max_subscribers:,}"

    return {
        "topic": topic,
        "country_code": country_code,
        "country_codes": country_codes,
        "region_labels": region_labels,
        "explicit_regions": explicit_regions,
        "active_within_days": active_days,
        "launch_stage": launch_stage,
        "min_subscribers": min_subscribers,
        "max_subscribers": max_subscribers,
        "strict_subscriber_filter": bool(min_subscribers is not None or max_subscribers is not None),
        "min_episodes": min_episodes,
        "max_episodes": max_episodes,
        "publishing_frequency": pub_freq,
        "podcast_category": podcast_category,
        "platforms": platforms,
        "require_email": "email" in lower or "contact" in lower,
        "require_linkedin": "linkedin" in lower,
        "search_queries": search_queries,
        "summary": (
            f"Topic='{topic}', Regions={','.join(country_codes)}, Active<={active_days}d"
            f"{sub_summary}"
            f"{f', Launch={launch_stage}' if launch_stage != 'any' else ''}"
            f"{f', Category={podcast_category}' if podcast_category else ''}"
        ),
    }


def extract_keyword_from_text(command: str) -> str:
    """Extract targeted podcast topic, niche, or role from user command with smart normalization."""
    import re

    cleaned = command.strip()

    # 1. Normalize common typos and variations
    cleaned = re.sub(r"\bpoadcasts?\b", "Podcast", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\brealestate\b", "Real Estate", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\blinkden\b", "LinkedIn", cleaned, flags=re.IGNORECASE)

    # 2. Strip leading action triggers
    lead_patterns = [
        r"^(?:can\s+you\s+)?(?:please\s+)?(?:search|find|look\s+for|research|discover|scrape|get|show\s+me)\s+(?:for\s+)?(?:me\s+)?(?:the\s+|some\s+|any\s+)?",
        r"^(?:start\s+automation\s+for|automate\s+search\s+for|run\s+research\s+on)\s+",
        r"^(?:i\s+want\s+to\s+search\s+for|i\s+need\s+to\s+search\s+for|i\s+want\s+to\s+find|i\s+want)\s+",
        r"^(?:can\s+you\s+please\s+find|can\s+you\s+find)\s+",
        r"^(?:please\s+)?(?:export|download)\s+(?:all\s+)?",
    ]
    for pat in lead_patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE).strip()

    # 3. Strip trailing boilerplates
    trail_patterns = [
        r"\s+(?:and\s+)?show\s+me\s+what\s+results\s+(?:is\s+it\s+giving|it\s+gives|are\s+there).*$",
        r"\s+(?:and\s+)?show\s+me\s+results.*$",
        r"\s+(?:and\s+)?show\s+me.*$",
        r"\s+for\s+me.*$",
        r"\s+type\s+this.*$",
        r"\s+(?:and\s+)?(?:locate|find)\s+(?:their\s+)?(?:business\s+)?(?:emails?|contacts?).*$",
        r"\s+(?:and\s+)?(?:identify|extract)\s+hosts?.*$",
        r"\s+prioritize\s+recent\s+video\s+posts.*$",
        r"\s+and\s+search.*$",
        r"\s+hosts?\s+and\s+emails?.*$",
        r"\s+hosts?.*$",
        r"\s+leads\s+to\s+(?:excel|csv|xlsx).*$",
        r"\s+to\s+(?:excel|csv|xlsx).*$",
        r"\s+leads.*$",
        r"\s+right.*$",
    ]
    for pat in trail_patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE).strip()

    cleaned = cleaned.strip(" ,.?!:;\"\'")
    if not cleaned:
        return "Real Estate Podcast"

    # Normalize 's podcast' shorthand or typo to 'SaaS Podcast'
    cleaned = re.sub(r"\b[sS]\s+[pP]odcast\b", "SaaS Podcast", cleaned)

    # Deduplicate repeated 'podcast' words (e.g. 'Real Estate Podcast in US Podcast' -> 'Real Estate Podcast in US')
    cleaned = re.sub(r"\b([Pp]odcasts?)\s+(in\s+us|in\s+usa)\s+[Pp]odcasts?\b", r"\1 \2", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b[Pp]odcasts?\s+[Pp]odcasts?\b", "Podcast", cleaned, flags=re.IGNORECASE)

    if "podcast" not in cleaned.lower() and "show" not in cleaned.lower():
        cleaned = f"{cleaned} Podcast"

    words = cleaned.split()
    capitalized = []
    for w in words:
        w_lower = w.lower()
        if w_lower == "saas":
            capitalized.append("SaaS")
        elif w_lower in ("ai", "b2b", "b2c", "cto", "ceo", "cmo", "vc", "cre", "it", "llm", "hr", "us", "usa", "uk"):
            capitalized.append(w.upper())
        elif w_lower in ("and", "or", "for", "of", "in", "on", "with", "the", "to", "by"):
            capitalized.append(w_lower)
        else:
            capitalized.append(w.capitalize())
    return " ".join(capitalized)


class AIPlanner:
    """Multi-provider AI planner supporting OpenAI GPT-4o and Google Gemini with deterministic fallback."""

    def __init__(self) -> None:
        self._client: AsyncOpenAI | None = None

    def _get_client(self) -> AsyncOpenAI | None:
        settings = get_settings()
        if settings.environment == "test" or not settings.openai_api_key or not settings.openai_api_key.strip():
            return None
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=settings.openai_api_key.strip(),
                timeout=6.0,
                max_retries=1,
            )
        return self._client

    @property
    def is_configured(self) -> bool:
        settings = get_settings()
        has_openai = bool(settings.openai_api_key and settings.openai_api_key.strip())
        has_gemini = bool(settings.gemini_api_key and settings.gemini_api_key.strip())
        return has_openai or has_gemini

    async def parse_command_intent(self, command: str) -> dict[str, Any]:
        """Classify user's Jarvis instruction into actionable intent and parameters."""
        lower = command.lower().strip()

        # Deterministic fast-path for explicit control/export/status queries
        if any(w in lower for w in ("export", "download", "excel", "xlsx", "csv")):
            fmt = "csv" if "csv" in lower else "xlsx"
            preset = "all"
            if "verified" in lower:
                preset = "verified"
            elif "email" in lower:
                preset = "email_available"
            elif "manual review" in lower or "review" in lower:
                preset = "manual_review"
            elif "qualified" in lower:
                preset = "qualified"
            days = 7 if ("7 day" in lower or "seven day" in lower or "last week" in lower) else None

            # Extract target keyword if user asked to export a specific topic (e.g. "export SaaS podcast leads")
            kw_clean = extract_keyword_from_text(command)
            kw_target = None
            if kw_clean and kw_clean.lower() not in (
                "excel podcast", "csv podcast", "export podcast", "leads podcast", "download podcast",
                "all podcast", "verified podcast"
            ):
                kw_target = kw_clean

            return {
                "intent": "export_leads",
                "format": fmt,
                "preset": preset,
                "last_days": days,
                "keyword": kw_target,
                "summary": f"Prepare {fmt.upper()} export ({preset}){f' for {kw_target}' if kw_target else ''}.",
            }

        # Deterministic fast-path for stop / pause / resume commands
        if any(w in lower for w in ("stop", "cancel", "halt", "terminate", "kill", "abort", "shut down", "end research")):
            return {"intent": "stop_research", "summary": "Stop the active research task."}
        if any(w in lower for w in ("pause", "freeze", "hold on")):
            return {"intent": "pause_research", "summary": "Pause the active research task."}
        if any(w in lower for w in ("resume", "continue", "unpause")):
            return {"intent": "resume_research", "summary": "Resume the paused research task."}
        if any(p in lower for p in ("show me the research", "research completed so far", "status", "summary", "overview", "what leads", "how many")):
            return {"intent": "show_research_summary", "summary": "Summarize collected research from PostgreSQL."}
        if lower in {"hi", "hello", "hey", "help", "what can you do", "who are you"}:
            return {"intent": "conversational_help", "summary": "Provide conversational help and guidance."}

        # Check scope exclusions (Section 2)
        excluded_phrases = ("guest company", "marketing decision", "marketing employee", "cold email", "send email", "send linkedin message", "whatsapp")
        if any(phrase in lower for phrase in excluded_phrases):
            return {
                "intent": "out_of_scope",
                "summary": "This request includes functionality outside Jarvis AI v1 scope (strictly podcast discovery & podcast-host research, no guest prospecting or automated messaging).",
            }

        # Fast deterministic path for explicit podcast research prompts (avoids wasting LLM tokens)
        if any(w in lower for w in ("podcast", "poadcast", "subscribe", "subscriper", "youtuber", "youtube")) and not any(
            v in lower for v in ("verify ", "check youtube email")
        ):
            prompt_plan = analyze_prompt_deterministically(command)
            keyword = prompt_plan.get("topic") or extract_keyword_from_text(command)
            return {
                "intent": "start_research",
                "keyword": keyword,
                "max_posts": get_settings().max_posts_per_run,
                "prompt_plan": prompt_plan,
                "summary": prompt_plan.get("summary") or f"Run Podcast Lead Discovery & Contact Research for '{keyword}'.",
            }

        prompt = (
            "You are the planning engine for Jarvis AI, an autonomous podcast-host research assistant. "
            "Extract the user's intent and specific target topic/role/niche. "
            "Return valid JSON with keys: "
            "intent (start_research | verify_host | check_youtube_email | show_research_summary | export_leads | pause_research | resume_research | stop_research | out_of_scope), "
            "keyword (the specific podcast topic/niche/role extracted from command, e.g. 'SaaS Podcast and Tech Podcast', 'AI Podcast', 'Fintech Podcast', or 'Real Estate Podcast' if no topic specified), "
            "max_posts (int 1..25, default 10), "
            "target_name (string or null), "
            "summary (short human-readable plan). "
            f"User command: {command}"
        )

        # 1. Try Gemini
        gemini_parsed = await asyncio.to_thread(_call_gemini_sync, prompt)
        if gemini_parsed and isinstance(gemini_parsed, dict) and "intent" in gemini_parsed:
            if gemini_parsed.get("intent") == "start_research" and "prompt_plan" not in gemini_parsed:
                det_plan = analyze_prompt_deterministically(command)
                if gemini_parsed.get("keyword"):
                    det_plan["topic"] = str(gemini_parsed["keyword"]).strip()
                gemini_parsed["prompt_plan"] = det_plan
            return gemini_parsed

        # 2. Try OpenAI
        client = self._get_client()
        if client is not None:
            try:
                settings = get_settings()
                resp = await client.chat.completions.create(
                    model=settings.openai_model,
                    response_format={"type": "json_object"},
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "You are the planning engine for Jarvis AI. "
                                "Classify command into JSON with intent, keyword, max_posts, target_name, summary."
                            ),
                        },
                        {"role": "user", "content": command},
                    ],
                    temperature=0.1,
                )
                content = resp.choices[0].message.content or "{}"
                parsed = json.loads(content)
                if "intent" in parsed:
                    if parsed.get("intent") == "start_research" and "prompt_plan" not in parsed:
                        det_plan = analyze_prompt_deterministically(command)
                        if parsed.get("keyword"):
                            det_plan["topic"] = str(parsed["keyword"]).strip()
                        parsed["prompt_plan"] = det_plan
                    return parsed
            except Exception as exc:  # noqa: BLE001
                logger.warning("OpenAI intent parsing fallback due to error: %s", exc)

        # Deterministic research command fallback + structured prompt filter plan
        prompt_plan = await self.analyze_prompt_requirements(command)
        keyword = prompt_plan.get("topic") or extract_keyword_from_text(command)

        return {
            "intent": "start_research",
            "keyword": keyword,
            "max_posts": get_settings().max_posts_per_run,
            "prompt_plan": prompt_plan,
            "summary": prompt_plan.get("summary") or f"Run Podcast Lead Discovery & Contact Research for '{keyword}'.",
        }

    async def analyze_prompt_requirements(self, command: str) -> dict[str, Any]:
        """Deeply analyze user prompt filters, niche, region, launch criteria, and target lead data."""
        base_plan = analyze_prompt_deterministically(command)
        settings = get_settings()
        if settings.environment == "test" or not self.is_configured:
            return base_plan

        analysis_prompt = (
            "You are the query understanding & lead-planning brain (like ChatGPT/Claude) for Jarvis AI, a podcast lead-finding agent.\n"
            "Handle typos naturally (e.g. 'subscripers' = subscribers, 'poadcast' = podcast, 'under 30k to 50k' = min 30000 max 50000).\n"
            "Extract exact topic, regions, subscriber bounds, and targeted search queries. Return strict JSON with keys:\n"
            "topic (clean search topic e.g. 'B2B SaaS Podcast' or 'Podcast'), "
            "country_codes (array of 2-letter ISO codes e.g. ['US', 'GB']), "
            "active_within_days (int, default 31), "
            "launch_stage ('newly_launched' | 'established' | 'any'), "
            "min_subscribers (int or null), max_subscribers (int or null), "
            "publishing_frequency ('Weekly' | 'Bi-Weekly' | 'Monthly' | null), "
            "podcast_category (string or null), "
            "search_queries (array of 4-6 realistic high-yield podcast search queries covering every requested country/niche), "
            "summary (one-line summary of exact filters & target leads).\n"
            f"User prompt: {command}"
        )

        ai_plan: dict[str, Any] | None = None
        gemini_res = await asyncio.to_thread(_call_gemini_sync, analysis_prompt)
        if gemini_res and isinstance(gemini_res, dict) and gemini_res.get("topic"):
            ai_plan = gemini_res
        else:
            client = self._get_client()
            if client is not None:
                try:
                    resp = await client.chat.completions.create(
                        model=settings.openai_model,
                        response_format={"type": "json_object"},
                        messages=[
                            {"role": "system", "content": "Extract structured podcast research filters and search queries into JSON."},
                            {"role": "user", "content": analysis_prompt},
                        ],
                        temperature=0.1,
                    )
                    parsed_oai = json.loads(resp.choices[0].message.content or "{}")
                    if isinstance(parsed_oai, dict) and parsed_oai.get("topic"):
                        ai_plan = parsed_oai
                except Exception as exc:  # noqa: BLE001
                    logger.debug("OpenAI prompt analysis notice: %s", exc)

        if ai_plan:
            merged = dict(base_plan)
            if isinstance(ai_plan.get("topic"), str) and ai_plan["topic"].strip():
                merged["topic"] = ai_plan["topic"].strip()
            if isinstance(ai_plan.get("country_codes"), list) and ai_plan["country_codes"]:
                codes = [str(c).strip().upper() for c in ai_plan["country_codes"] if len(str(c).strip()) == 2]
                if codes:
                    merged["country_codes"] = codes
                    merged["country_code"] = codes[0]
                    merged["explicit_regions"] = True
            elif isinstance(ai_plan.get("country_code"), str) and len(ai_plan["country_code"].strip()) == 2:
                c_up = ai_plan["country_code"].strip().upper()
                if not merged.get("explicit_regions"):
                    merged["country_code"] = c_up
                    merged["country_codes"] = [c_up]
            if isinstance(ai_plan.get("active_within_days"), (int, float)) and ai_plan["active_within_days"] > 0:
                merged["active_within_days"] = int(ai_plan["active_within_days"])
            if ai_plan.get("launch_stage") in ("newly_launched", "established", "any"):
                merged["launch_stage"] = ai_plan["launch_stage"]
            if ai_plan.get("min_subscribers") is not None and merged.get("min_subscribers") is None:
                merged["min_subscribers"] = int(ai_plan["min_subscribers"])
            if ai_plan.get("max_subscribers") is not None and merged.get("max_subscribers") is None:
                merged["max_subscribers"] = int(ai_plan["max_subscribers"])
            merged["strict_subscriber_filter"] = bool(
                merged.get("min_subscribers") is not None or merged.get("max_subscribers") is not None
            )
            if ai_plan.get("publishing_frequency") and not merged.get("publishing_frequency"):
                merged["publishing_frequency"] = str(ai_plan["publishing_frequency"])
            if ai_plan.get("podcast_category"):
                merged["podcast_category"] = str(ai_plan["podcast_category"])
            if isinstance(ai_plan.get("search_queries"), list) and ai_plan["search_queries"]:
                merged["search_queries"] = [str(q).strip() for q in ai_plan["search_queries"] if str(q).strip()][:5]
            if ai_plan.get("summary"):
                merged["summary"] = str(ai_plan["summary"])
            return merged

        return base_plan

    async def assess_video_frames_with_vision(
        self,
        frame_paths: list[str],
        caption: str,
        video_meta: dict[str, Any],
        audio_accessible: bool,
    ) -> dict[str, Any] | None:
        """Analyze actual captured video frames with Gemini or OpenAI Vision."""
        if not frame_paths:
            return None

        prompt = (
            "Evaluate these real extracted frames from a LinkedIn video post for a real estate podcast research task.\n"
            f"Post caption: {caption[:1200]}\n"
            f"Video element metadata: {json.dumps(video_meta)}\n"
            f"Audio stream accessible: {audio_accessible}\n"
            "Return strict JSON with keys:\n"
            "video_score (0-100), video_quality (Low|Medium|High), "
            "audio_quality (Low|Medium|High|Unknown - MUST be 'Unknown' if audio_accessible is false), "
            "lighting (Poor|Average|Good), setup_quality (Poor|Average|Professional), "
            "content_relevance (Relevant|Partially Relevant|Not Relevant), "
            "is_podcast (bool), is_real_estate (bool), "
            "assessment_notes (concise factual explanation referencing what is visible)."
        )

        inline_images: list[dict[str, Any]] = []
        for path_str in frame_paths[:2]:
            p = Path(path_str)
            if p.exists() and p.is_file():
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                inline_images.append({
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": b64
                    }
                })

        # Try Gemini Vision
        gemini_res = await asyncio.to_thread(_call_gemini_sync, prompt, inline_images)
        if gemini_res and isinstance(gemini_res, dict) and "video_score" in gemini_res:
            if not audio_accessible:
                gemini_res["audio_quality"] = "Unknown"
            return gemini_res

        # Try OpenAI Vision
        client = self._get_client()
        if client is not None:
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for path_str in frame_paths[:2]:
                p = Path(path_str)
                if p.exists() and p.is_file():
                    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "low"},
                    })
            try:
                settings = get_settings()
                resp = await client.chat.completions.create(
                    model=settings.openai_model,
                    response_format={"type": "json_object"},
                    messages=[{"role": "user", "content": content_parts}],
                    temperature=0.1,
                )
                result = json.loads(resp.choices[0].message.content or "{}")
                if not audio_accessible:
                    result["audio_quality"] = "Unknown"
                return result
            except Exception as exc:  # noqa: BLE001
                logger.warning("OpenAI vision assessment failed: %s", exc)

        return None

    async def extract_podcast_and_host_entities(
        self, caption: str, posting_account: str, comments_text: str = ""
    ) -> dict[str, Any] | None:
        """Use Gemini or OpenAI reasoning to distinguish podcast name, episode title, and HOST (not guest)."""
        # Fast deterministic path for explicit podcast research prompts (avoids wasting LLM tokens)
        if any(w in lower for w in ("podcast", "poadcast", "subscribe", "subscriper", "youtuber", "youtube")):
            prompt_plan = analyze_prompt_deterministically(command)
            keyword = prompt_plan.get("topic") or extract_keyword_from_text(command)
            return {
                "intent": "start_research",
                "keyword": keyword,
                "max_posts": get_settings().max_posts_per_run,
                "prompt_plan": prompt_plan,
                "summary": prompt_plan.get("summary") or f"Run Podcast Lead Discovery & Contact Research for '{keyword}'.",
            }

        prompt = (
            "Identify ONLY the podcast show name, episode title, and the PODCAST HOST (not the guest or interviewee). "
            "If uncertain who the host is, set host_name to null and needs_manual_review to true. Never guess. "
            f"Posting account: {posting_account}\nCaption:\n{caption[:2500]}\nComments:\n{comments_text[:1500]}\n"
            "Return JSON: {podcast_name, episode_title, host_name, host_confidence (0-100), distinctive_phrases (list[str]), needs_manual_review (bool), reasoning (str)}."
        )

        # 1. Try Gemini
        gemini_res = await asyncio.to_thread(_call_gemini_sync, prompt)
        if gemini_res and isinstance(gemini_res, dict) and "host_name" in gemini_res:
            return gemini_res

        # 2. Try OpenAI
        client = self._get_client()
        if client is not None:
            try:
                settings = get_settings()
                resp = await client.chat.completions.create(
                    model=settings.openai_model,
                    response_format={"type": "json_object"},
                    messages=[
                        {
                            "role": "system",
                            "content": "Identify ONLY the podcast show name and PODCAST HOST. Never guess.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.1,
                )
                return json.loads(resp.choices[0].message.content or "{}")
            except Exception as exc:  # noqa: BLE001
                logger.warning("OpenAI host extraction failed: %s", exc)

        return None


ai_planner = AIPlanner()


