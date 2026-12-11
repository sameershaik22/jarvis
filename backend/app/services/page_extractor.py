from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html as html_lib
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
import httpx

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
PHONE_REGEX = re.compile(r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}")
URL_REGEX = re.compile(r"https?://[^\s<>\"')\]}]+")

NOISE_EMAIL_DOMAINS = {
    "example.com",
    "sentry.io",
    "w3.org",
    "schema.org",
    "youtube.com",
    "linkedin.com",
    "googleusercontent.com",
    "gstatic.com",
    "tavily.com",
    "openai.com",
    "google.com",
    "cloudflare.com",
}


def canonicalize_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip().rstrip(".,;)")
    try:
        parsed = urlparse(cleaned)
        if not parsed.scheme or not parsed.netloc:
            return cleaned
        # Remove common tracking query parameters while keeping essential IDs (e.g. YouTube ?v=)
        qs = parse_qs(parsed.query, keep_blank_values=False)
        filtered_qs = {
            k: v
            for k, v in qs.items()
            if not k.lower().startswith("utm_")
            and k.lower() not in {"trk", "trkinfo", "rcm", "lipi", "licu", "ref", "fbclid", "gclid"}
        }
        new_query = urlencode(filtered_qs, doseq=True)
        path = parsed.path.rstrip("/") or "/"
        return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", new_query, ""))
    except Exception:  # noqa: BLE001
        return cleaned


def extract_emails_from_text(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in EMAIL_REGEX.findall(text):
        lower = match.lower().strip(".")
        # Trim accidental concatenated text after common TLDs (e.g. .commaster -> .com)
        for tld in (".com", ".org", ".net", ".edu", ".gov", ".io", ".co"):
            idx = lower.rfind(tld)
            if idx != -1 and idx + len(tld) < len(lower):
                trailing = lower[idx + len(tld):]
                if trailing.isalpha() and len(trailing) >= 2:
                    lower = lower[:idx + len(tld)]
                    break
        parts = lower.split("@")
        if len(parts) != 2:
            continue
        local_part, domain = parts[0], parts[1]
        # Filter out junk scraper artifacts (e.g. 1@withoyster.com, purely numeric, or < 2 chars)
        if len(local_part) < 2 or local_part.isdigit() or len(local_part) > 60:
            continue
        if domain in NOISE_EMAIL_DOMAINS:
            continue
        if any(lower.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif")):
            continue
        if lower not in seen:
            seen.add(lower)
            found.append(lower)
    return found


def extract_phones_from_text(text: str) -> list[str]:
    if not text:
        return []
    phones: list[str] = []
    for m in PHONE_REGEX.findall(text):
        cleaned = re.sub(r"\s+", " ", m).strip()
        if len(re.sub(r"\D", "", cleaned)) >= 10 and cleaned not in phones:
            phones.append(cleaned)
    return phones


def extract_urls_from_text(text: str) -> list[str]:
    if not text:
        return []
    urls: list[str] = []
    for raw in URL_REGEX.findall(text):
        c = canonicalize_url(raw)
        if c and c not in urls:
            urls.append(c)
    return urls


def classify_external_links(urls: list[str]) -> dict[str, list[str]]:
    youtube_videos: list[str] = []
    youtube_channels: list[str] = []
    podcast_platforms: list[str] = []
    linkedin_profiles: list[str] = []
    linkedin_companies: list[str] = []
    websites: list[str] = []

    for u in urls:
        lower = u.lower()
        if "youtube.com/watch" in lower or "youtu.be/" in lower:
            youtube_videos.append(u)
        elif "youtube.com/@" in lower or "youtube.com/channel/" in lower or "youtube.com/c/" in lower:
            youtube_channels.append(u)
        elif any(p in lower for p in ("podcasts.apple.com", "open.spotify.com/show", "open.spotify.com/episode", "buzzsprout", "libsyn", "podbean", "anchor.fm")):
            podcast_platforms.append(u)
        elif "linkedin.com/in/" in lower:
            linkedin_profiles.append(u)
        elif "linkedin.com/company/" in lower:
            linkedin_companies.append(u)
        elif not any(d in lower for d in (
            "linkedin.com", "google.com", "instagram.com", "facebook.com",
            "fb.com", "tiktok.com", "twitter.com", "x.com", "threads.net",
            "pinterest.com", "reddit.com", "t.me", "whatsapp.com"
        )):
            websites.append(u)

    return {
        "youtube_videos": youtube_videos,
        "youtube_channels": youtube_channels,
        "podcast_platforms": podcast_platforms,
        "linkedin_profiles": linkedin_profiles,
        "linkedin_companies": linkedin_companies,
        "websites": websites,
    }


GENERIC_SOURCE_LABELS = {
    "youtube",
    "linkedin",
    "apple podcasts",
    "web/tavily",
    "recent",
    "unknown",
    "just now",
}


def parse_subscriber_number(text: str | None) -> int | None:
    """Convert subscriber string ('48.2K', '1.25M', '12,400') into an integer for numeric filtering."""
    if not text or not isinstance(text, str):
        return None
    m = re.search(r"(\d[\d,\.]*)\s*([KMBkmb]?)", text.strip())
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", ""))
        suffix = m.group(2).upper()
        if suffix == "K":
            num *= 1_000
        elif suffix == "M":
            num *= 1_000_000
        elif suffix == "B":
            num *= 1_000_000_000
        return int(num)
    except Exception:
        return None


def compute_publishing_metrics(
    episode_dates: list[datetime],
    reported_total: int | None = None,
    is_partial_window: bool = False,
) -> dict[str, Any]:
    """Compute first/launch episode date, latest date, total episodes, cadence, and launch stage."""
    clean_dates = sorted(
        {
            (d if d.tzinfo else d.replace(tzinfo=timezone.utc))
            for d in episode_dates
            if isinstance(d, datetime)
        }
    )
    total_ep = max(len(clean_dates), int(reported_total or 0))
    if not clean_dates:
        stage = "Unknown"
        if total_ep >= 20:
            stage = "Established"
        elif 0 < total_ep <= 12:
            stage = "Newly Launched"
        return {
            "first_episode_date": None,
            "podcast_launch_date": None,
            "latest_episode_date": None,
            "total_episodes": total_ep or None,
            "publishing_frequency": None,
            "consistency_score": None,
            "launch_stage": stage,
            "videos_last_30d": 0,
            "videos_last_60d": 0,
        }

    earliest = clean_dates[0]
    latest = clean_dates[-1]
    now = datetime.now(timezone.utc)
    span_days = max(0, (now - earliest).days)

    # Calculate cadence from consecutive episode intervals
    frequency = "Single Episode"
    consistency_score = 45
    if len(clean_dates) >= 2:
        gaps = [
            max(0.25, (clean_dates[i] - clean_dates[i - 1]).total_seconds() / 86400.0)
            for i in range(1, len(clean_dates))
        ]
        gaps_sorted = sorted(gaps)
        median_gap = gaps_sorted[len(gaps_sorted) // 2]
        if median_gap <= 2.5:
            frequency = "Daily / Multi-Weekly"
        elif median_gap <= 9.5:
            frequency = "Weekly"
        elif median_gap <= 18.0:
            frequency = "Bi-Weekly"
        elif median_gap <= 36.0:
            frequency = "Monthly"
        else:
            frequency = "Irregular"

        # Regularity + recency consistency score (0-100)
        avg_gap = sum(gaps) / len(gaps)
        spread = sum(abs(g - avg_gap) for g in gaps) / len(gaps)
        rel_jitter = spread / max(1.0, avg_gap)
        cadence_pts = 85 if median_gap <= 35 else 50
        jitter_penalty = min(35, int(rel_jitter * 25))
        recency_bonus = 15 if (now - latest).days <= 14 else (8 if (now - latest).days <= 31 else -15)
        consistency_score = max(10, min(100, cadence_pts - jitter_penalty + recency_bonus))

    # Newly launched vs Established classification
    # If full RSS was read (or total <= len(clean_dates)), earliest IS exact launch date
    exact_history = (not is_partial_window) or (reported_total is not None and reported_total <= len(clean_dates) + 2)
    if exact_history and span_days <= 180 and total_ep <= 20:
        launch_stage = "Newly Launched"
    elif total_ep >= 20 or span_days > 180:
        launch_stage = "Established"
    elif total_ep <= 12:
        launch_stage = "Newly Launched"
    else:
        launch_stage = "Active"

    first_str = earliest.strftime("%Y-%m-%d")
    launch_str = first_str if exact_history else f"On or before {first_str}"
    videos_last_30d = sum(1 for d in clean_dates if (now - d).days <= 30)
    videos_last_60d = sum(1 for d in clean_dates if (now - d).days <= 60)
    return {
        "first_episode_date": first_str if exact_history else None,
        "podcast_launch_date": launch_str,
        "latest_episode_date": latest.strftime("%Y-%m-%d"),
        "total_episodes": total_ep or None,
        "publishing_frequency": frequency,
        "consistency_score": consistency_score,
        "launch_stage": launch_stage,
        "videos_last_30d": videos_last_30d,
        "videos_last_60d": videos_last_60d,
    }


def classify_video_format_types(titles: list[str], durations: list[str], has_shorts: bool = False) -> str:
    """Classify podcast video production styles (interviews, solo/talking-head, panel, shorts)."""
    formats: list[str] = []
    joined = " ".join(titles).lower()
    if any(k in joined for k in ("interview", "ft.", "feat.", "with ", "guest", "ep.", "episode", "founder", "ceo")):
        formats.append("Full-Length Interviews")
    if any(k in joined for k in ("panel", "roundtable", "debate", "town hall")):
        formats.append("Panel Discussions")
    if any(k in joined for k in ("solo", "monologue", "commentary", "breakdown", "q&a")):
        formats.append("Solo Podcast")
    if not formats:
        formats.append("Talking-Head Podcast")
    if has_shorts or any(k in joined for k in ("#shorts", "clip", "highlight")):
        if "Short-Form Clips" not in formats:
            formats.append("Short-Form Clips")
    return ", ".join(formats[:3])


def parse_subscriber_count(text: str | None) -> str | None:
    """Normalize subscriber text (e.g. '48.2K subscribers') into a clean count string ('48.2K')."""
    if not text or not isinstance(text, str):
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    m = re.search(r"(\d[\d,\.]*\s*[KMBkmb]?)\s*(?:subscribers?|subs?)\b", cleaned, re.IGNORECASE)
    if m:
        val = re.sub(r"\s+", "", m.group(1)).upper()
        return val
    # Direct numeric fallback if already cleaned (e.g. "48.2K" or "12,400")
    m2 = re.fullmatch(r"\d[\d,\.]*\s*[KMBkmb]?", cleaned)
    if m2:
        return re.sub(r"\s+", "", cleaned).upper()
    return None


def parse_upload_date(raw_value: Any) -> tuple[datetime | None, str | None, int | None]:
    """Parse relative ('4 days ago', '2w', '1 month ago'), RFC 2822, or ISO upload timestamps.

    Returns (utc_datetime, display_label, age_days). Generic platform names return (None, None, None).
    """
    if raw_value is None:
        return None, None, None

    now = datetime.now(timezone.utc)
    if isinstance(raw_value, datetime):
        dt = raw_value if raw_value.tzinfo else raw_value.replace(tzinfo=timezone.utc)
        age = max(0, (now - dt).days)
        return dt, dt.strftime("%Y-%m-%d"), age

    text = re.sub(r"\s+", " ", str(raw_value)).strip()
    if not text:
        return None, None, None
    lower = text.lower()
    if lower in GENERIC_SOURCE_LABELS and lower != "just now":
        return None, None, None

    if lower in ("just now", "today"):
        return now, now.strftime("%Y-%m-%d"), 0
    if "yesterday" in lower:
        dt = now - timedelta(days=1)
        return dt, text, 1

    # Strip prefixes like 'Streamed 4 days ago', 'Premiered Jan 5, 2026', 'Updated 2 weeks ago'
    stripped = re.sub(
        r"^(?:streamed|premiered|uploaded|published|updated|posted|aired)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    # LinkedIn feed sub-description like '2w •' or '3d • Edited •'
    li_part = stripped.split("•")[0].strip()

    # Relative full words: '3 hours ago', '2 weeks ago', '1 month ago', '2 years ago'
    m_rel = re.search(
        r"\b(\d+)\s*(second|sec|s|minute|min|m|hour|hr|h|day|d|week|wk|w|month|mo|year|yr|y)s?(?:\s+ago)?\b",
        li_part,
        re.IGNORECASE,
    )
    if m_rel and (
        "ago" in li_part.lower()
        or re.fullmatch(r"\d+\s*(?:s|m|h|d|w|wk|mo|y|yr)s?", li_part.strip(), re.IGNORECASE)
    ):
        qty = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if unit in ("second", "sec", "s", "minute", "min", "m", "hour", "hr", "h"):
            delta = timedelta(hours=qty if unit.startswith("h") else 0, minutes=qty if unit in ("minute", "min", "m") else 0)
            dt = now - delta
            return dt, stripped, 0
        if unit in ("day", "d"):
            dt = now - timedelta(days=qty)
            return dt, stripped, qty
        if unit in ("week", "wk", "w"):
            days = qty * 7
            return now - timedelta(days=days), stripped, days
        if unit in ("month", "mo"):
            days = qty * 30
            return now - timedelta(days=days), stripped, days
        if unit in ("year", "yr", "y"):
            days = qty * 365
            return now - timedelta(days=days), stripped, days

    # ISO date / timestamp
    iso_match = re.search(r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)", stripped)
    if iso_match:
        try:
            iso_str = iso_match.group(1).replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = max(0, (now - dt).days)
            return dt, dt.strftime("%Y-%m-%d"), age
        except ValueError:
            pass

    # RFC 2822 (RSS <pubDate>: 'Wed, 02 Dec 2026 10:00:00 +0000')
    try:
        dt = parsedate_to_datetime(stripped)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = max(0, (now - dt).days)
            return dt, dt.strftime("%Y-%m-%d"), age
    except Exception:
        pass

    # Human date formats like 'Nov 18, 2026' or '18 Nov 2026'
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            dt = datetime.strptime(stripped, fmt).replace(tzinfo=timezone.utc)
            age = max(0, (now - dt).days)
            return dt, dt.strftime("%Y-%m-%d"), age
        except ValueError:
            continue

    return None, None, None


def is_active_within_days(raw_value: Any, max_days: int = 31) -> tuple[bool, datetime | None, str | None, int | None]:
    """Check whether an upload date is within `max_days`. Returns (is_active, dt, label, age_days).

    When date cannot be determined, is_active defaults to True so callers decide fallback behavior.
    """
    dt, label, age_days = parse_upload_date(raw_value)
    if age_days is None:
        return True, dt, label, None
    return (age_days <= max_days), dt, label, age_days


def build_linkedin_video_search_url(keyword: str = "Real Estate Podcast") -> str:
    encoded = quote_plus(keyword.strip() or "Real Estate Podcast")
    return (
        f"https://www.linkedin.com/search/results/content/"
        f"?keywords={encoded}&origin=FACETED_SEARCH&sortBy=%22date_posted%22"
        f"&contentType=%22videos%22&datePosted=%22past-month%22"
    )


def build_youtube_search_url(query: str, sort_by: str = "relevance", gl: str = "US") -> str:
    sp_param = ""
    if sort_by == "recent":
        sp_param = "&sp=CAI%253D"
    elif sort_by == "channel":
        sp_param = "&sp=EgIQAg%253D%253D"
    gl_code = (gl or "US").strip().upper()
    return f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}{sp_param}&gl={gl_code}"


def build_google_search_url(query: str) -> str:
    return f"https://www.google.com/search?q={quote_plus(query.strip())}"


def parse_linkedin_posts_from_html(html: str, keyword: str = "Real Estate Podcast") -> list[dict[str, Any]]:
    """Deterministic HTML parser for LinkedIn search content/posts DOM."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    posts: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    # Support both standard LinkedIn feed cards and generic semantic article/result containers
    containers = soup.select(
        "div.feed-shared-update-v2, li.reusable-search__result-container, div.search-content__result, article"
    )
    if not containers:
        containers = [soup]

    kw_tokens = [t.lower() for t in keyword.split() if len(t) > 2]

    for node in containers:
        links = [a.get("href", "") for a in node.find_all("a", href=True)]
        post_url = None
        account_url = None
        account_name = ""
        for href in links:
            abs_href = href if href.startswith("http") else f"https://www.linkedin.com{href}"
            if any(marker in abs_href for marker in ("/feed/update/", "/posts/", "urn:li:activity:")):
                post_url = canonicalize_url(abs_href)
            elif ("/in/" in abs_href or "/company/" in abs_href) and not account_url:
                account_url = canonicalize_url(abs_href)

        # Fallback: extract activity URN from data-urn / data-id attributes on LinkedIn feed cards
        if not post_url:
            for attr in ("data-urn", "data-id"):
                urn_val = node.get(attr) or ""
                if "urn:li:activity:" in urn_val:
                    urn_part = urn_val[urn_val.index("urn:li:activity:") :].split(",")[0].strip()
                    post_url = f"https://www.linkedin.com/feed/update/{urn_part}"
                    break

        if not post_url or post_url in seen_urls:
            continue

        # Posting account name
        actor_el = node.select_one(
            ".update-components-actor__name, .feed-shared-actor__name, .entity-result__title-text, a[href*='/in/'], a[href*='/company/']"
        )
        if actor_el:
            account_name = re.sub(r"\s+", " ", actor_el.get_text(" ", strip=True))[:200]

        # Caption text
        caption_el = node.select_one(
            ".feed-shared-update-v2__description, .update-components-text, .feed-shared-text, p"
        )
        caption = re.sub(r"\s+", " ", (caption_el.get_text(" ", strip=True) if caption_el else node.get_text(" ", strip=True)))

        # Video element or video link
        video_tag = node.find("video")
        video_url = None
        if video_tag:
            video_url = video_tag.get("src") or (video_tag.find("source").get("src") if video_tag.find("source") else None)
        if not video_url:
            for href in links:
                if "video" in href.lower() or "youtu" in href.lower():
                    video_url = href
                    break

        # Published time label
        time_el = node.select_one("time, .update-components-actor__sub-description, .feed-shared-actor__sub-description")
        published_label = re.sub(r"\s+", " ", time_el.get_text(" ", strip=True))[:80] if time_el else None

        # Comments text if visible inside container
        comment_els = node.select(".comments-comment-item__main-content, .comments-comments-list__comment-item")
        comments = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in comment_els if c.get_text(strip=True)]

        caption_lower = caption.lower()
        matched_keywords = [tok for tok in kw_tokens if tok in caption_lower]
        if "podcast" in caption_lower and "podcast" not in matched_keywords:
            matched_keywords.append("podcast")

        seen_urls.add(post_url)
        posts.append(
            {
                "post_url": post_url,
                "post_caption": caption[:4000],
                "posting_account": account_name or "LinkedIn Account",
                "posting_account_url": account_url,
                "video_url": video_url,
                "has_video_element": bool(video_tag or video_url),
                "published_label": published_label,
                "keywords_matched": matched_keywords,
                "external_urls": extract_urls_from_text(caption + " " + " ".join(comments)),
                "comments": comments,
            }
        )

    return posts


def _yt_text(node: Any) -> str:
    if isinstance(node, dict):
        if "simpleText" in node:
            return str(node.get("simpleText") or "").strip()
        if "runs" in node and isinstance(node["runs"], list):
            return "".join(str(x.get("text", "")) for x in node["runs"]).strip()
    return ""


def _extract_yt_results_from_data(data: Any, seen: set[str] | None = None) -> list[dict[str, Any]]:
    """Walk YouTube ytInitialData or InnerTube JSON payload for videoRenderer and channelRenderer items."""
    if not data:
        return []
    results: list[dict[str, Any]] = []
    seen_set = seen if seen is not None else set()

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "videoRenderer" in obj or "gridVideoRenderer" in obj:
                vr = obj.get("videoRenderer") or obj.get("gridVideoRenderer") or {}
                vid = vr.get("videoId")
                nav_url = vr.get("navigationEndpoint", {}).get("commandMetadata", {}).get("webCommandMetadata", {}).get("url", "")
                if nav_url and "/shorts/" in nav_url:
                    return
                title = _yt_text(vr.get("title"))
                ch_name = ""
                ch_url = ""
                channel_id = None
                owner_runs = (vr.get("ownerText") or vr.get("longBylineText") or vr.get("shortBylineText") or {}).get("runs", [])
                if owner_runs:
                    ch_name = str(owner_runs[0].get("text", "")).strip()
                    nav = owner_runs[0].get("navigationEndpoint", {})
                    browse = nav.get("browseEndpoint", {})
                    base_url = browse.get("canonicalBaseUrl", "")
                    channel_id = browse.get("browseId")
                    if base_url:
                        ch_url = f"https://www.youtube.com{base_url}"
                desc = ""
                if "detailedMetadataSnippets" in vr:
                    for snip in vr["detailedMetadataSnippets"]:
                        desc += _yt_text(snip.get("snippetText"))
                pub_time = _yt_text(vr.get("publishedTimeText")) or None
                dur_label = _yt_text(vr.get("lengthText")) or None
                view_label = _yt_text(vr.get("viewCountText")) or None
                pub_dt, pub_norm, age_days = parse_upload_date(pub_time)
                v_url = canonicalize_url(f"https://www.youtube.com/watch?v={vid}") if vid else None
                if v_url and v_url not in seen_set:
                    seen_set.add(v_url)
                    results.append({
                        "title": title,
                        "video_url": v_url,
                        "channel_name": ch_name or title,
                        "channel_url": canonicalize_url(ch_url) if ch_url else v_url,
                        "channel_id": channel_id,
                        "description": desc,
                        "published_time": pub_time or pub_norm,
                        "published_at": pub_dt,
                        "age_days": age_days,
                        "duration_label": dur_label,
                        "view_count": view_label,
                        "is_channel": False,
                    })
            elif "channelRenderer" in obj:
                cr = obj["channelRenderer"]
                title = _yt_text(cr.get("title"))
                nav = cr.get("navigationEndpoint", {})
                browse = nav.get("browseEndpoint", {})
                base_url = browse.get("canonicalBaseUrl", "")
                channel_id = cr.get("channelId") or browse.get("browseId")
                ch_url = canonicalize_url(f"https://www.youtube.com{base_url}") if base_url else ""
                sub_candidates = [
                    _yt_text(cr.get("subscriberCountText")),
                    _yt_text(cr.get("videoCountText")),
                ]
                sub_count = None
                for sc in sub_candidates:
                    sub_count = parse_subscriber_count(sc)
                    if sub_count:
                        break
                if ch_url and ch_url not in seen_set:
                    seen_set.add(ch_url)
                    desc_txt = _yt_text(cr.get("descriptionSnippet"))
                    results.append({
                        "title": f"{title} Podcast Channel",
                        "video_url": None,
                        "channel_name": title,
                        "channel_url": ch_url,
                        "channel_id": channel_id,
                        "description": desc_txt,
                        "subscriber_count": sub_count,
                        "is_channel": True,
                    })
            else:
                for v in obj.values():
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(data)
    return results


def parse_youtube_search_results_from_html(html: str) -> list[dict[str, Any]]:
    if not html:
        return []
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1. Parse embedded ytInitialData JSON if present (always present in raw HTTP and full page loads)
    pos = html.find("var ytInitialData = ")
    if pos == -1:
        pos = html.find('window["ytInitialData"] = ')
        if pos != -1:
            pos += len('window["ytInitialData"] = ')
    else:
        pos += len("var ytInitialData = ")

    if pos != -1:
        end_pos = html.find(";</script>", pos)
        if end_pos != -1:
            try:
                data = json.loads(html[pos:end_pos])
            except Exception:
                data = None
            if data:
                results.extend(_extract_yt_results_from_data(data, seen))

    if results:
        return results[:20]

    soup = BeautifulSoup(html, "lxml")

    # 2. Parse top channel cards (<ytd-channel-renderer>) from browser DOM
    channel_cards = soup.select("ytd-channel-renderer")
    for card in channel_cards:
        ch_link = card.select_one("a#main-link, a[href*='/@'], a[href*='/channel/'], a[href*='/c/']")
        if not ch_link:
            continue
        href = ch_link.get("href", "")
        ch_url = canonicalize_url(href if href.startswith("http") else f"https://www.youtube.com{href}")
        if not ch_url or ch_url in seen:
            continue
        name_el = card.select_one("yt-formatted-string#text") or card.select_one("#channel-title, h3")
        ch_name = re.sub(r"\s+", " ", name_el.get_text(" ", strip=True)) if name_el else None
        if ch_name:
            parts = ch_name.split()
            half = len(parts) // 2
            if len(parts) >= 2 and len(parts) % 2 == 0 and parts[:half] == parts[half:]:
                ch_name = " ".join(parts[:half])
        seen.add(ch_url)
        results.append(
            {
                "title": f"{ch_name or 'Podcast'} Channel",
                "video_url": ch_url,
                "channel_name": ch_name or "Podcast Channel",
                "channel_url": ch_url,
                "is_channel": True,
            }
        )

    # 3. Prefer real YouTube video cards (<ytd-video-renderer>)
    video_cards = soup.select("ytd-video-renderer")
    if video_cards:
        for card in video_cards:
            title_link = card.select_one("a#video-title") or card.select_one("a[href*='/watch?v=']")
            if not title_link:
                continue
            href = title_link.get("href", "")
            if "/watch?v=" not in href:
                continue
            full_url = canonicalize_url(href if href.startswith("http") else f"https://www.youtube.com{href}")
            if full_url and "&t=" in full_url:
                full_url = full_url.split("&t=")[0]
            if not full_url or full_url in seen:
                continue
            title = re.sub(r"\s+", " ", title_link.get("title") or title_link.get_text(" ", strip=True))
            if not title or len(title) < 4:
                continue
            ch_link = card.select_one(
                "ytd-channel-name a[href*='/@'], ytd-channel-name a[href*='/channel/'], ytd-channel-name a[href*='/c/'], a[href*='/@'], a[href*='/channel/'], a[href*='/c/']"
            )
            channel_name = None
            channel_url = None
            if ch_link:
                ch_href = ch_link.get("href", "")
                channel_url = canonicalize_url(ch_href if ch_href.startswith("http") else f"https://www.youtube.com{ch_href}")
                channel_name = re.sub(r"\s+", " ", ch_link.get_text(" ", strip=True)) or None
            seen.add(full_url)
            results.append(
                {
                    "title": title,
                    "video_url": full_url,
                    "channel_name": channel_name,
                    "channel_url": channel_url,
                }
            )
            if len(results) >= 20:
                break
        if results:
            return results

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/watch?v=" not in href or "&t=" in href:
            continue
        full_url = canonicalize_url(href if href.startswith("http") else f"https://www.youtube.com{href}")
        if not full_url or full_url in seen:
            continue
        title = re.sub(r"\s+", " ", a.get("title") or a.get_text(" ", strip=True))
        if not title or len(title) < 4:
            continue
        parent = a.find_parent(["ytd-video-renderer", "article", "div"])
        channel_name = None
        channel_url = None
        if parent:
            ch_link = parent.select_one("a[href*='/@'], a[href*='/channel/'], a[href*='/c/']")
            if ch_link:
                ch_href = ch_link.get("href", "")
                channel_url = canonicalize_url(ch_href if ch_href.startswith("http") else f"https://www.youtube.com{ch_href}")
                channel_name = re.sub(r"\s+", " ", ch_link.get_text(" ", strip=True))
        seen.add(full_url)
        results.append(
            {
                "title": title,
                "video_url": full_url,
                "channel_name": channel_name,
                "channel_url": channel_url,
            }
        )
        if len(results) >= 20:
            break
    return results


async def search_youtube_http(query: str, max_results: int = 16, sort_by: str = "relevance", gl: str = "US") -> list[dict[str, Any]]:
    """Fast, low-memory direct YouTube search via InnerTube JSON API and HTTP fallback.

    Works reliably across cloud datacenter IPs without headless Chromium.
    """
    cleaned_q = query.strip()
    if not cleaned_q:
        return []

    gl_code = (gl or "US").strip().upper()
    # 1. Try YouTube InnerTube JSON API directly (bypasses HTML consent interstitials)
    innertube_payload: dict[str, Any] = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240401.00.00",
                "hl": "en",
                "gl": gl_code,
            }
        },
        "query": cleaned_q,
    }
    if sort_by == "recent":
        innertube_payload["params"] = "CAI%3D"
    elif sort_by == "channel":
        innertube_payload["params"] = "EgIQAg%3D%3D"

    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            it_resp = await client.post(
                "https://www.youtube.com/youtubei/v1/search",
                json=innertube_payload,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    "Content-Type": "application/json",
                },
            )
            if it_resp.status_code == 200:
                parsed_it = _extract_yt_results_from_data(it_resp.json())
                if parsed_it:
                    return parsed_it[:max_results]
    except Exception as exc:
        logger.debug("YouTube InnerTube search notice for '%s': %s", cleaned_q, exc)

    # 2. Fallback to standard YouTube results HTML with EU/cloud consent cookies
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667; SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
    }
    encoded = "+".join(cleaned_q.split())
    sp_param = ""
    if sort_by == "recent":
        sp_param = "&sp=CAI%253D"
    elif sort_by == "channel":
        sp_param = "&sp=EgIQAg%253D%253D"
    url = f"https://www.youtube.com/results?search_query={encoded}{sp_param}&gl={gl_code}"
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                parsed = parse_youtube_search_results_from_html(resp.text)
                return parsed[:max_results]
    except Exception as exc:
        logger.debug("search_youtube_http notice for '%s': %s", cleaned_q, exc)
    return []


async def _fetch_podcast_rss_metadata(client: httpx.AsyncClient, feed_url: str) -> dict[str, Any]:
    """Fetch public podcast RSS XML feed to extract host, email, website, category, full episode history, and cadence."""
    meta: dict[str, Any] = {
        "emails": [],
        "owner_name": None,
        "website": None,
        "description": "",
        "social_urls": [],
        "podcast_category": None,
        "last_upload_at": None,
        "last_upload_label": None,
        "last_upload_age_days": None,
        "latest_episode_title": None,
        "first_episode_date": None,
        "podcast_launch_date": None,
        "latest_episode_date": None,
        "total_episodes": None,
        "publishing_frequency": None,
        "consistency_score": None,
        "launch_stage": None,
    }
    if not feed_url or not feed_url.startswith("http"):
        return meta
    try:
        chunks: list[str] = []
        total_len = 0
        async with client.stream("GET", feed_url, timeout=2.5) as resp:
            if resp.status_code != 200:
                return meta
            async for chunk in resp.aiter_text():
                chunks.append(chunk)
                total_len += len(chunk)
                if total_len >= 120000:
                    break
        xml_chunk = "".join(chunks)[:130000]
        truncated_feed = total_len >= 120000 and "</rss>" not in xml_chunk.lower()
        item_idx = xml_chunk.find("<item")
        channel_xml = xml_chunk[:item_idx] if item_idx != -1 else xml_chunk
        first_item_xml = ""
        if item_idx != -1:
            end_item_idx = xml_chunk.find("</item>", item_idx)
            first_item_xml = xml_chunk[item_idx : end_item_idx + 7] if end_item_idx != -1 else xml_chunk[item_idx : item_idx + 8000]

        m_email = re.search(r"<itunes:email>\s*<!\[CDATA\[(.*?)\]\]>\s*</itunes:email>|<itunes:email>(.*?)</itunes:email>", channel_xml, re.IGNORECASE | re.DOTALL)
        if m_email:
            raw_em = (m_email.group(1) or m_email.group(2) or "").strip()
            for em in extract_emails_from_text(raw_em):
                if em not in meta["emails"]:
                    meta["emails"].append(em)

        m_owner = re.search(r"<itunes:owner>.*?<itunes:name>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</itunes:name>", channel_xml, re.IGNORECASE | re.DOTALL)
        if m_owner:
            meta["owner_name"] = html_lib.unescape(m_owner.group(1).strip())

        m_cat = re.search(r'<itunes:category[^>]+text=["\']([^"\']+)["\']', channel_xml, re.IGNORECASE)
        if m_cat:
            meta["podcast_category"] = html_lib.unescape(m_cat.group(1).strip())

        m_link = re.search(r"<link>(?:<!\[CDATA\[)?(https?://[^<\]]+)(?:\]\]>)?</link>", channel_xml, re.IGNORECASE)
        if m_link:
            raw_link = html_lib.unescape(m_link.group(1).strip())
            if is_safe_company_website(raw_link):
                meta["website"] = canonicalize_url(raw_link)

        m_desc = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", channel_xml, re.IGNORECASE | re.DOTALL)
        desc_raw = html_lib.unescape(BeautifulSoup(m_desc.group(1), "lxml").get_text(" ", strip=True)) if m_desc else ""
        meta["description"] = desc_raw[:800]

        # Parse all episode <pubDate> entries across the feed
        item_blocks = re.findall(r"<item\b[^>]*>(.*?)</item>", xml_chunk, re.IGNORECASE | re.DOTALL)
        episode_dates: list[datetime] = []
        for blk in item_blocks:
            m_pub = re.search(r"<pubDate>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</pubDate>", blk, re.IGNORECASE | re.DOTALL)
            if m_pub:
                pub_dt, _, _ = parse_upload_date(html_lib.unescape(m_pub.group(1).strip()))
                if pub_dt:
                    episode_dates.append(pub_dt)

        if first_item_xml:
            m_pub = re.search(r"<pubDate>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</pubDate>", first_item_xml, re.IGNORECASE | re.DOTALL)
            if m_pub:
                pub_raw = html_lib.unescape(m_pub.group(1).strip())
                pub_dt, pub_lbl, pub_age = parse_upload_date(pub_raw)
                meta["last_upload_at"] = pub_dt
                meta["last_upload_label"] = pub_lbl or pub_raw[:40]
                meta["last_upload_age_days"] = pub_age
            m_ep_t = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", first_item_xml, re.IGNORECASE | re.DOTALL)
            if m_ep_t:
                meta["latest_episode_title"] = html_lib.unescape(re.sub(r"\s+", " ", m_ep_t.group(1)).strip())[:160]

        if episode_dates or item_blocks:
            pub_metrics = compute_publishing_metrics(
                episode_dates,
                reported_total=len(item_blocks),
                is_partial_window=truncated_feed,
            )
            meta.update(pub_metrics)

        scan_xml = channel_xml + "\n" + first_item_xml
        for em in extract_emails_from_text(scan_xml):
            if em not in meta["emails"]:
                meta["emails"].append(em)

        for u in extract_urls_from_text(scan_xml):
            lower_u = u.lower()
            if any(d in lower_u for d in ("youtube.com/@", "youtube.com/channel/", "youtube.com/c/", "youtube.com/watch", "linkedin.com/in/", "linkedin.com/company/")):
                if u not in meta["social_urls"]:
                    meta["social_urls"].append(u)
    except Exception as exc:
        logger.debug("RSS metadata fetch notice for '%s': %s", feed_url, exc)
    return meta


async def search_itunes_podcasts(
    query: str,
    max_results: int = 12,
    country: str = "US",
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Query Apple Podcasts / iTunes Search API and enrich with RSS feed owner/email/website metadata."""
    cleaned_q = re.sub(r"\b(latest|top|best|new|recent|2025|2026|in\s+us|in\s+usa|us\s+based|channel|channels|episodes?)\b", "", query, flags=re.IGNORECASE)
    cleaned_q = re.sub(r"\s+", " ", cleaned_q).strip() or "Real Estate Podcast"

    items: list[dict[str, Any]] = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json,text/javascript,*/*;q=0.9",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(
                "https://itunes.apple.com/search",
                params={
                    "term": cleaned_q,
                    "media": "podcast",
                    "entity": "podcast",
                    "country": country,
                    "limit": min(50, max_results + offset),
                },
            )
            if resp.status_code == 200:
                raw_results = resp.json().get("results", [])
                sliced = raw_results[offset : offset + max_results] if offset < len(raw_results) else raw_results[:max_results]
                if not sliced:
                    return []

                # Concurrently inspect RSS feeds for up to 5 shows to extract host, website, and business email quickly
                rss_tasks = [
                    _fetch_podcast_rss_metadata(client, r.get("feedUrl", ""))
                    for r in sliced[:5]
                ]
                rss_metas = await asyncio.gather(*rss_tasks, return_exceptions=True)

                for idx, r in enumerate(sliced):
                    pod_name = (r.get("collectionName") or r.get("trackName") or "").strip()
                    artist = (r.get("artistName") or "").strip()
                    apple_url = canonicalize_url(r.get("collectionViewUrl") or r.get("trackViewUrl"))
                    feed_url = r.get("feedUrl")
                    if not pod_name:
                        continue

                    rss_meta = rss_metas[idx] if idx < len(rss_metas) and isinstance(rss_metas[idx], dict) else {}
                    emails = rss_meta.get("emails") or []
                    website = rss_meta.get("website")
                    owner_name = rss_meta.get("owner_name")
                    desc = rss_meta.get("description") or ""
                    social_urls = rss_meta.get("social_urls") or []

                    last_up_dt = rss_meta.get("last_upload_at")
                    last_up_lbl = rss_meta.get("last_upload_label")
                    last_up_age = rss_meta.get("last_upload_age_days")
                    if last_up_age is None and r.get("releaseDate"):
                        last_up_dt, last_up_lbl, last_up_age = parse_upload_date(r.get("releaseDate"))

                    yt_ch = next((u for u in social_urls if "youtube.com" in u.lower() and "/watch" not in u.lower()), None)
                    yt_vid = next((u for u in social_urls if "youtube.com/watch" in u.lower() or "youtu.be/" in u.lower()), None)
                    li_url = next((u for u in social_urls if "linkedin.com/in/" in u.lower()), None)
                    ext_urls = [u for u in [website, apple_url, yt_ch, yt_vid, li_url, *social_urls] if u]

                    host_candidate = artist or owner_name
                    caption_parts = [f"{pod_name} Podcast"]
                    if host_candidate:
                        caption_parts.append(f"Hosted by {host_candidate}.")
                    if desc:
                        caption_parts.append(desc[:400])
                    if emails:
                        caption_parts.append(f"Contact: {', '.join(emails[:2])}")

                    ep_title = rss_meta.get("latest_episode_title") or f"{pod_name} — Official Show"
                    track_cnt = r.get("trackCount")
                    tot_episodes = rss_meta.get("total_episodes") or (int(track_cnt) if track_cnt else None)
                    pod_category = rss_meta.get("podcast_category") or r.get("primaryGenreName")
                    if not pod_category and isinstance(r.get("genres"), list):
                        non_gen = [g for g in r["genres"] if isinstance(g, str) and g.lower() != "podcasts"]
                        if non_gen:
                            pod_category = non_gen[0]
                    launch_stage = rss_meta.get("launch_stage")
                    if not launch_stage and tot_episodes is not None:
                        launch_stage = "Established" if tot_episodes >= 20 else ("Newly Launched" if tot_episodes <= 12 else "Active")

                    items.append({
                        "post_url": apple_url or website or feed_url,
                        "post_caption": " ".join(caption_parts),
                        "posting_account": host_candidate or pod_name,
                        "posting_account_url": li_url or website or apple_url,
                        "video_url": yt_vid,
                        "has_video_element": True,
                        "published_at": last_up_dt,
                        "published_label": last_up_lbl or "Apple Podcasts",
                        "last_upload_at": last_up_dt,
                        "last_upload_label": last_up_lbl,
                        "age_days": last_up_age,
                        "first_episode_date": rss_meta.get("first_episode_date"),
                        "podcast_launch_date": rss_meta.get("podcast_launch_date"),
                        "latest_episode_date": rss_meta.get("latest_episode_date"),
                        "total_episodes": tot_episodes,
                        "publishing_frequency": rss_meta.get("publishing_frequency"),
                        "consistency_score": rss_meta.get("consistency_score"),
                        "launch_stage": launch_stage,
                        "podcast_category": pod_category,
                        "keywords_matched": [cleaned_q, "podcast"],
                        "external_urls": list(dict.fromkeys(ext_urls)),
                        "comments": [],
                        "youtube_channel_url": yt_ch,
                        "podcast_name": pod_name,
                        "episode_title": ep_title,
                        "rss_host_name": host_candidate,
                        "rss_emails": emails,
                        "official_website": website,
                        "host_linkedin_url": li_url,
                        "linkedin_urls": [u for u in social_urls if "linkedin.com/" in u.lower()],
                        "is_podcast_source": True,
                    })
    except Exception as exc:
        logger.debug("search_itunes_podcasts notice for '%s': %s", cleaned_q, exc)
    return items


def parse_youtube_about_from_html(html: str, channel_url: str) -> dict[str, Any]:
    if not html:
        return {"channel_url": channel_url, "emails": [], "websites": [], "description": ""}
    soup = BeautifulSoup(html, "lxml")
    text = soup.get_text(" ", strip=True)

    # Also inspect embedded ytInitialData script text if present (often holds full channel description/links)
    script_texts: list[str] = []
    for script in soup.find_all("script"):
        s_txt = script.string or ""
        if "ytInitialData" in s_txt or "channelMetadataRenderer" in s_txt:
            script_texts.append(s_txt)
    combined_text = text + "\n" + "\n".join(script_texts)

    emails = extract_emails_from_text(combined_text)

    # Also check mailto: links and YouTube redirect links (/redirect?q=...)
    ignored_domains = (
        "youtube.com",
        "youtubekids.com",
        "youtube-nocookie.com",
        "studio.youtube.com",
        "youtu.be",
        "google.com",
        "gstatic.com",
        "ggpht.com",
        "googleapis.com",
        "instagram.com",
        "facebook.com",
        "fb.com",
        "tiktok.com",
        "twitter.com",
        "x.com",
        "threads.net",
        "pinterest.com",
        "reddit.com",
        "t.me",
        "whatsapp.com",
        "spotify.com",
        "apple.com",
        "podcasts.apple.com",
    )
    websites: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("mailto:"):
            addr = href.replace("mailto:", "").split("?")[0].strip().lower()
            if addr and addr not in emails:
                emails.append(addr)
        elif "/redirect?" in href:
            qs = parse_qs(urlparse(href).query)
            if "q" in qs and qs["q"]:
                target = canonicalize_url(qs["q"][0])
                host = urlparse(target or "").netloc.lower()
                if target and target not in websites and not any(d in host for d in ignored_domains):
                    websites.append(target)
        elif href.startswith("http"):
            c = canonicalize_url(href)
            host = urlparse(c or "").netloc.lower()
            if c and c not in websites and not any(d in host for d in ignored_domains):
                websites.append(c)

    # Unwrap YouTube SPA JSON redirect links inside ytInitialData (e.g. channelExternalLinkViewModel)
    from urllib.parse import unquote
    for redir_q in re.findall(r"(?:youtube\.com)?/redirect\?[^\"'\s\\]*?\bq=([^\"'\s&\\]+)", combined_text):
        raw_t = unquote(redir_q).strip()
        if raw_t.startswith("http"):
            c = canonicalize_url(raw_t)
            host = urlparse(c or "").netloc.lower()
            if c and c not in websites and not any(d in host for d in ignored_domains):
                websites.append(c)
    for json_u in extract_urls_from_text(combined_text):
        if "linkedin.com/" in json_u.lower():
            cu = canonicalize_url(json_u)
            if cu and cu not in websites:
                websites.append(cu)

    title_tag = soup.find("title")
    channel_name = title_tag.get_text(strip=True).replace(" - YouTube", "") if title_tag else ""
    if not channel_name or channel_name.lower() in ("youtube", "about"):
        m = re.search(r'"channelMetadataRenderer":\s*\{"title":\s*"([^"]+)"', combined_text)
        if m:
            channel_name = m.group(1)

    # Extract host candidate from channel description or about text if explicitly mentioned
    host_candidate = None
    m_host = re.search(r"(?:hosted by|host[,:\s]+|creator[,:\s]+)([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})", combined_text, re.IGNORECASE)
    if m_host:
        host_candidate = m_host.group(1).strip()

    # Extract subscriber count & channelId from ytInitialData script/text
    subscriber_count = None
    sub_patterns = [
        r'"subscriberCountText":\s*\{[^}]*?"simpleText":\s*"([^"]+)"',
        r'"label":\s*"(\d[\d,\.]*\s*[KMBkmb]?\s*subscribers?)"',
        r'"content":\s*"(\d[\d,\.]*\s*[KMBkmb]?\s*subscribers?)"',
        r'(\d[\d,\.]*\s*[KMBkmb]?\s*subscribers?)',
    ]
    for pat in sub_patterns:
        m_sub = re.search(pat, combined_text, re.IGNORECASE)
        if m_sub:
            parsed_sub = parse_subscriber_count(m_sub.group(1))
            if parsed_sub:
                subscriber_count = parsed_sub
                break

    channel_id = None
    m_cid = re.search(r'"(?:externalId|channelId|browseId)":\s*"(UC[A-Za-z0-9_-]{20,})"', combined_text)
    if m_cid:
        channel_id = m_cid.group(1)

    channel_country = None
    channel_country_code = None
    m_ctry = re.search(r'"country":\s*(?:\{\s*"simpleText":\s*"([^"]+)"|"([^"]+)")', combined_text)
    if m_ctry:
        channel_country = (m_ctry.group(1) or m_ctry.group(2) or "").strip()
        ctry_map = {
            "united states": "US",
            "usa": "US",
            "united kingdom": "GB",
            "uk": "GB",
            "great britain": "GB",
            "canada": "CA",
            "australia": "AU",
            "india": "IN",
            "united arab emirates": "AE",
            "germany": "DE",
            "france": "FR",
            "singapore": "SG",
        }
        channel_country_code = ctry_map.get(channel_country.lower())

    # Extract LinkedIn URLs from websites or combined script/anchor text
    linkedin_urls: list[str] = []
    for candidate_u in [*websites, *extract_urls_from_text(combined_text)]:
        cu = canonicalize_url(candidate_u)
        if cu and ("linkedin.com/in/" in cu.lower() or "linkedin.com/company/" in cu.lower() or "linkedin.com/showcase/" in cu.lower()):
            if cu not in linkedin_urls:
                linkedin_urls.append(cu)

    # Also extract recent videos, total video count, and podcast tab signals present in channel ytInitialData
    latest_video_url = None
    latest_episode_title = None
    last_upload_at = None
    last_upload_label = None
    last_upload_age_days = None
    episode_dates: list[datetime] = []
    episode_titles: list[str] = []
    episode_durations: list[str] = []
    has_podcasts_tab = bool(re.search(r'"tabRenderer":\s*\{[^}]*?"title":\s*"Podcasts"', combined_text))
    has_youtube_shorts = bool(
        re.search(r'"tabRenderer":\s*\{[^}]*?"title":\s*"Shorts"', combined_text)
        or "/shorts/" in combined_text
    )
    total_videos_hint: int | None = None
    m_vc = re.search(r'"(?:videoCountText|videosCountText)":\s*\{[^}]*?(?:"simpleText"|"content"):\s*"([\d,]+)\s+videos?"', combined_text, re.IGNORECASE)
    if not m_vc:
        m_vc = re.search(r'\b([\d,]+)\s+videos?\b', combined_text, re.IGNORECASE)
    if m_vc:
        try:
            total_videos_hint = int(m_vc.group(1).replace(",", ""))
        except ValueError:
            pass

    for s_txt in script_texts:
        pos = s_txt.find("ytInitialData")
        if pos != -1:
            eq_idx = s_txt.find("=", pos)
            if eq_idx != -1:
                try:
                    raw_json_str = s_txt[eq_idx + 1 :].strip().rstrip(";")
                    yt_data, _ = json.JSONDecoder().raw_decode(raw_json_str)
                    yt_vids = _extract_yt_results_from_data(yt_data)
                    for v in yt_vids:
                        if not v.get("is_channel") and v.get("video_url"):
                            if v.get("title"):
                                episode_titles.append(str(v["title"]))
                            if v.get("duration_label"):
                                episode_durations.append(str(v["duration_label"]))
                            if not latest_video_url:
                                latest_video_url = v.get("video_url")
                                latest_episode_title = v.get("title")
                                last_upload_at = v.get("published_at")
                                last_upload_label = v.get("published_time")
                                last_upload_age_days = v.get("age_days")
                            if isinstance(v.get("published_at"), datetime):
                                episode_dates.append(v["published_at"])
                except Exception:
                    pass
        if latest_video_url:
            break

    return {
        "channel_name": channel_name,
        "channel_url": canonicalize_url(channel_url) or channel_url,
        "channel_id": channel_id,
        "channel_country": channel_country,
        "channel_country_code": channel_country_code,
        "subscriber_count": subscriber_count,
        "latest_video_url": latest_video_url,
        "latest_episode_title": latest_episode_title,
        "last_upload_at": last_upload_at,
        "last_upload_label": last_upload_label,
        "last_upload_age_days": last_upload_age_days,
        "episode_dates": episode_dates,
        "episode_titles": episode_titles,
        "episode_durations": episode_durations,
        "has_youtube_shorts": "Yes" if has_youtube_shorts else "No",
        "video_format_types": classify_video_format_types(episode_titles, episode_durations, has_shorts=has_youtube_shorts),
        "total_videos_hint": total_videos_hint,
        "has_podcasts_tab": has_podcasts_tab,
        "emails": emails,
        "websites": [w for w in websites if "linkedin.com" not in w.lower()][:10],
        "linkedin_urls": linkedin_urls[:6],
        "description": text[:3000],
        "host_candidate": host_candidate,
    }


async def fetch_youtube_video_details(video_url: str | None) -> dict[str, Any]:
    """Fetch full YouTube Watch page description, host, emails, website, LinkedIn URLs, category, and exact publish date."""
    out: dict[str, Any] = {
        "description": "",
        "emails": [],
        "websites": [],
        "linkedin_urls": [],
        "host_candidate": None,
        "podcast_category": None,
        "published_at": None,
        "published_label": None,
        "subscriber_count": None,
    }
    if not video_url or ("youtube.com/watch" not in video_url.lower() and "youtu.be/" not in video_url.lower()):
        return out
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667; SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(video_url)
            if resp.status_code != 200:
                return out
            raw_html = resp.text

            m_desc = re.search(r'"shortDescription":\s*"((?:\\.|[^"\\])*)"', raw_html)
            desc_txt = ""
            if m_desc:
                try:
                    desc_txt = json.loads(f'"{m_desc.group(1)}"')
                except Exception:
                    desc_txt = m_desc.group(1).replace("\\n", "\n")
            out["description"] = desc_txt[:4000]

            m_cat = re.search(r'"category":\s*"([^"]+)"', raw_html)
            if m_cat:
                out["podcast_category"] = html_lib.unescape(m_cat.group(1).strip())

            m_pub = re.search(r'"(?:publishDate|uploadDate)":\s*"(\d{4}-\d{2}-\d{2}[^"]*)"', raw_html)
            if m_pub:
                p_dt, p_lbl, _ = parse_upload_date(m_pub.group(1))
                out["published_at"] = p_dt
                out["published_label"] = p_lbl

            m_sub = re.search(r'"subscriberCountText":\s*\{[^}]*?"simpleText":\s*"([^"]+)"', raw_html)
            if m_sub:
                out["subscriber_count"] = parse_subscriber_count(m_sub.group(1))

            scan_blob = desc_txt + "\n" + raw_html[:12000]
            out["emails"] = extract_emails_from_text(desc_txt)
            for u in extract_urls_from_text(desc_txt):
                cu = canonicalize_url(u)
                if not cu:
                    continue
                low = cu.lower()
                if "linkedin.com/in/" in low or "linkedin.com/company/" in low:
                    if cu not in out["linkedin_urls"]:
                        out["linkedin_urls"].append(cu)
                elif is_safe_company_website(cu) and cu not in out["websites"]:
                    out["websites"].append(cu)

            m_host = re.search(
                r"(?:hosted by|your host[,:\s]+|host[,:\s]+|creator[,:\s]+)([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})",
                desc_txt or scan_blob,
                re.IGNORECASE,
            )
            if m_host:
                out["host_candidate"] = m_host.group(1).strip()
    except Exception as exc:
        logger.debug("fetch_youtube_video_details notice for '%s': %s", video_url, exc)
    return out


async def fetch_youtube_channel_metrics(
    channel_url: str | None,
    video_url: str | None = None,
) -> dict[str, Any]:
    """Fetch subscriber count, multi-video cadence, launch estimate, latest video URL, emails, and LinkedIn links."""
    out: dict[str, Any] = {
        "subscriber_count": None,
        "last_upload_at": None,
        "last_upload_label": None,
        "last_upload_age_days": None,
        "latest_video_url": video_url,
        "latest_episode_title": None,
        "first_episode_date": None,
        "podcast_launch_date": None,
        "latest_episode_date": None,
        "total_episodes": None,
        "publishing_frequency": None,
        "consistency_score": None,
        "launch_stage": None,
        "podcast_category": None,
        "is_podcast_channel": False,
        "emails": [],
        "websites": [],
        "linkedin_urls": [],
        "host_candidate": None,
        "channel_id": None,
        "channel_country": None,
        "channel_country_code": None,
    }
    base_url = canonicalize_url(channel_url) if channel_url else None
    if not base_url or ("youtube.com" not in base_url.lower() and "youtu.be" not in base_url.lower()):
        return out
    if "/watch" in base_url.lower():
        return out

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667; SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
    }
    clean_base = base_url.split("?")[0].rstrip("/")
    collected_dates: list[datetime] = []
    ep_titles: list[str] = []
    ep_durations: list[str] = []
    has_shorts = False
    total_videos_hint: int | None = None

    try:
        async with httpx.AsyncClient(timeout=3.5, follow_redirects=True, headers=headers) as client:
            # 1. Fetch /videos first (gives subscriber count, latest video, and recent video dates)
            try:
                resp_v = await client.get(clean_base + "/videos")
                if resp_v.status_code == 200 and ("ytInitialData" in resp_v.text or "subscriberCount" in resp_v.text):
                    parsed = parse_youtube_about_from_html(resp_v.text, clean_base)
                    if parsed.get("subscriber_count"):
                        out["subscriber_count"] = parsed["subscriber_count"]
                    if parsed.get("channel_id"):
                        out["channel_id"] = parsed["channel_id"]
                    if parsed.get("channel_country"):
                        out["channel_country"] = parsed["channel_country"]
                    if parsed.get("channel_country_code"):
                        out["channel_country_code"] = parsed["channel_country_code"]
                    if parsed.get("latest_video_url") and not out["latest_video_url"]:
                        out["latest_video_url"] = parsed["latest_video_url"]
                    if parsed.get("latest_episode_title"):
                        out["latest_episode_title"] = parsed["latest_episode_title"]
                    if parsed.get("last_upload_at"):
                        out["last_upload_at"] = parsed["last_upload_at"]
                        out["last_upload_label"] = parsed.get("last_upload_label")
                        out["last_upload_age_days"] = parsed.get("last_upload_age_days")
                    if parsed.get("episode_dates"):
                        collected_dates.extend(parsed["episode_dates"])
                    if parsed.get("episode_titles"):
                        ep_titles.extend(parsed["episode_titles"])
                    if parsed.get("episode_durations"):
                        ep_durations.extend(parsed["episode_durations"])
                    if parsed.get("has_youtube_shorts") == "Yes":
                        has_shorts = True
                    if parsed.get("total_videos_hint"):
                        total_videos_hint = int(parsed["total_videos_hint"])
                    if parsed.get("has_podcasts_tab") or "podcast" in (parsed.get("channel_name") or "").lower():
                        out["is_podcast_channel"] = True
                    out["emails"] = list(dict.fromkeys(parsed.get("emails", [])))
                    out["websites"] = list(dict.fromkeys(parsed.get("websites", [])))
                    out["linkedin_urls"] = list(dict.fromkeys(parsed.get("linkedin_urls", [])))
                    if parsed.get("host_candidate"):
                        out["host_candidate"] = parsed["host_candidate"]
            except Exception:
                pass

            # 2. Fetch /about, feeds/videos.xml, & watch details CONCURRENTLY only for missing fields
            async def _fetch_about():
                if out["subscriber_count"] and out["channel_country_code"] and (out["emails"] or out["linkedin_urls"]):
                    return None
                try:
                    r = await client.get(clean_base + "/about")
                    if r.status_code == 200 and ("ytInitialData" in r.text or "subscriberCount" in r.text):
                        return parse_youtube_about_from_html(r.text, clean_base)
                except Exception:
                    return None
                return None

            async def _fetch_atom():
                if not out["channel_id"]:
                    return None
                try:
                    fr = await client.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={out['channel_id']}")
                    return fr.text if fr.status_code == 200 and "<entry>" in fr.text else None
                except Exception:
                    return None

            async def _fetch_watch():
                if not out["latest_video_url"] or (out["emails"] and out["linkedin_urls"] and out["websites"]):
                    return None
                return await fetch_youtube_video_details(out["latest_video_url"])

            about_res, atom_xml, v_details = await asyncio.gather(
                _fetch_about(), _fetch_atom(), _fetch_watch(), return_exceptions=True
            )

            if isinstance(about_res, dict):
                if about_res.get("subscriber_count") and not out["subscriber_count"]:
                    out["subscriber_count"] = about_res["subscriber_count"]
                if about_res.get("channel_id") and not out["channel_id"]:
                    out["channel_id"] = about_res["channel_id"]
                if about_res.get("channel_country") and not out["channel_country"]:
                    out["channel_country"] = about_res["channel_country"]
                if about_res.get("channel_country_code") and not out["channel_country_code"]:
                    out["channel_country_code"] = about_res["channel_country_code"]
                if about_res.get("total_videos_hint"):
                    total_videos_hint = max(total_videos_hint or 0, int(about_res["total_videos_hint"]))
                for em in about_res.get("emails", []):
                    if em not in out["emails"]:
                        out["emails"].append(em)
                for w in about_res.get("websites", []):
                    if w not in out["websites"]:
                        out["websites"].append(w)
                for lu in about_res.get("linkedin_urls", []):
                    if lu not in out["linkedin_urls"]:
                        out["linkedin_urls"].append(lu)
                if about_res.get("host_candidate") and not out["host_candidate"]:
                    out["host_candidate"] = about_res["host_candidate"]
                if about_res.get("has_youtube_shorts") == "Yes":
                    has_shorts = True

            if isinstance(atom_xml, str):
                entries = atom_xml.split("<entry>")[1:]
                for idx, entry in enumerate(entries[:15]):
                    m_pub = re.search(r"<published>(.*?)</published>", entry)
                    if m_pub:
                        pub_dt, pub_lbl, pub_age = parse_upload_date(m_pub.group(1).strip())
                        if pub_dt:
                            collected_dates.append(pub_dt)
                        if idx == 0 and not out["last_upload_at"]:
                            out["last_upload_at"] = pub_dt
                            out["last_upload_label"] = pub_lbl
                            out["last_upload_age_days"] = pub_age
                    if idx == 0:
                        m_vid_link = re.search(r'<link[^>]+href="(https://www\.youtube\.com/watch\?v=[^"]+)"', entry)
                        if m_vid_link and not out["latest_video_url"]:
                            out["latest_video_url"] = canonicalize_url(m_vid_link.group(1))
                        m_title = re.search(r"<title>(.*?)</title>", entry)
                        if m_title:
                            t_clean = html_lib.unescape(m_title.group(1).strip())
                            ep_titles.append(t_clean)
                            if idx == 0 and not out["latest_episode_title"]:
                                out["latest_episode_title"] = t_clean

            if isinstance(v_details, dict):
                for em in v_details.get("emails", []):
                    if em not in out["emails"]:
                        out["emails"].append(em)
                for w in v_details.get("websites", []):
                    if w not in out["websites"]:
                        out["websites"].append(w)
                for lu in v_details.get("linkedin_urls", []):
                    if lu not in out["linkedin_urls"]:
                        out["linkedin_urls"].append(lu)
                if v_details.get("host_candidate") and not out["host_candidate"]:
                    out["host_candidate"] = v_details["host_candidate"]
                if v_details.get("podcast_category") and not out["podcast_category"]:
                    out["podcast_category"] = v_details["podcast_category"]
                if v_details.get("subscriber_count") and not out["subscriber_count"]:
                    out["subscriber_count"] = v_details["subscriber_count"]

            if len(collected_dates) >= 3:
                out["is_podcast_channel"] = True

            if collected_dates or total_videos_hint or ep_titles:
                pub_metrics = compute_publishing_metrics(
                    collected_dates,
                    reported_total=total_videos_hint,
                    is_partial_window=bool(total_videos_hint and total_videos_hint > len(collected_dates)),
                )
                out.update(pub_metrics)
                out["has_youtube_shorts"] = "Yes" if has_shorts else "No"
                out["video_format_types"] = classify_video_format_types(
                    ep_titles,
                    ep_durations,
                    has_shorts=has_shorts,
                )
    except Exception as exc:
        logger.debug("fetch_youtube_channel_metrics notice for '%s': %s", channel_url, exc)
    return out


UNSAFE_WEBSITE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "google.com",
    "gstatic.com",
    "ggpht.com",
    "googleapis.com",
    "linkedin.com",
    "instagram.com",
    "facebook.com",
    "fb.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "threads.net",
    "pinterest.com",
    "reddit.com",
    "t.me",
    "whatsapp.com",
    "spotify.com",
    "apple.com",
    "podcasts.apple.com",
)


def is_safe_company_website(url: str | None) -> bool:
    """Return True only if url is an HTTP/HTTPS link and not a social/media platform with login walls."""
    if not url or not str(url).startswith("http"):
        return False
    host = urlparse(str(url)).netloc.lower()
    return not any(d in host for d in UNSAFE_WEBSITE_DOMAINS)


def parse_google_results_from_html(html: str) -> list[dict[str, str]]:
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/url?q="):
            qs = parse_qs(urlparse(href).query)
            href = qs.get("q", [""])[0]
        if not href.startswith("http") or "google.com" in urlparse(href).netloc:
            continue
        c = canonicalize_url(href)
        if not c or c in seen:
            continue
        h3 = a.find("h3")
        title = re.sub(r"\s+", " ", h3.get_text(" ", strip=True) if h3 else a.get_text(" ", strip=True))
        if not title or len(title) < 4:
            continue
        seen.add(c)
        results.append({"title": title, "url": c})
        if len(results) >= 10:
            break
    return results

