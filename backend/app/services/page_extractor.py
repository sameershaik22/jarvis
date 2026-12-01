from __future__ import annotations

import asyncio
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


def build_linkedin_video_search_url(keyword: str = "Real Estate Podcast") -> str:
    encoded = quote_plus(keyword.strip() or "Real Estate Podcast")
    return (
        f"https://www.linkedin.com/search/results/content/"
        f"?keywords={encoded}&origin=FACETED_SEARCH&sortBy=%22date_posted%22&contentType=%22videos%22"
    )


def build_youtube_search_url(query: str, sort_by: str = "relevance") -> str:
    sp_param = ""
    if sort_by == "recent":
        sp_param = "&sp=CAI%253D"
    elif sort_by == "channel":
        sp_param = "&sp=EgIQAg%253D%253D"
    return f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}{sp_param}"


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


def _extract_yt_results_from_data(data: Any, seen: set[str] | None = None) -> list[dict[str, Any]]:
    """Walk YouTube ytInitialData or InnerTube JSON payload for videoRenderer and channelRenderer items."""
    if not data:
        return []
    results: list[dict[str, Any]] = []
    seen_set = seen if seen is not None else set()

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "videoRenderer" in obj:
                vr = obj["videoRenderer"]
                vid = vr.get("videoId")
                title = ""
                if "title" in vr and "runs" in vr["title"]:
                    title = "".join(x.get("text", "") for x in vr["title"]["runs"])
                ch_name = ""
                ch_url = ""
                if "ownerText" in vr and "runs" in vr["ownerText"]:
                    ch_name = vr["ownerText"]["runs"][0].get("text", "")
                    nav = vr["ownerText"]["runs"][0].get("navigationEndpoint", {})
                    base_url = nav.get("browseEndpoint", {}).get("canonicalBaseUrl", "")
                    if base_url:
                        ch_url = f"https://www.youtube.com{base_url}"
                desc = ""
                if "detailedMetadataSnippets" in vr:
                    for snip in vr["detailedMetadataSnippets"]:
                        desc += "".join(x.get("text", "") for x in snip.get("snippetText", {}).get("runs", []))
                v_url = canonicalize_url(f"https://www.youtube.com/watch?v={vid}") if vid else None
                if v_url and v_url not in seen_set:
                    seen_set.add(v_url)
                    results.append({
                        "title": title,
                        "video_url": v_url,
                        "channel_name": ch_name or title,
                        "channel_url": canonicalize_url(ch_url) if ch_url else v_url,
                        "description": desc,
                        "is_channel": False,
                    })
            elif "channelRenderer" in obj:
                cr = obj["channelRenderer"]
                title = cr.get("title", {}).get("simpleText", "")
                nav = cr.get("navigationEndpoint", {})
                base_url = nav.get("browseEndpoint", {}).get("canonicalBaseUrl", "")
                ch_url = canonicalize_url(f"https://www.youtube.com{base_url}") if base_url else ""
                if ch_url and ch_url not in seen_set:
                    seen_set.add(ch_url)
                    desc_runs = cr.get("descriptionSnippet", {}).get("runs", [])
                    desc_txt = "".join(r.get("text", "") for r in desc_runs) if desc_runs else ""
                    results.append({
                        "title": f"{title} Podcast Channel",
                        "video_url": ch_url,
                        "channel_name": title,
                        "channel_url": ch_url,
                        "description": desc_txt,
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


async def search_youtube_http(query: str, max_results: int = 16, sort_by: str = "relevance") -> list[dict[str, Any]]:
    """Fast, low-memory direct YouTube search via InnerTube JSON API and HTTP fallback.

    Works reliably across cloud datacenter IPs without headless Chromium.
    """
    cleaned_q = query.strip()
    if not cleaned_q:
        return []

    # 1. Try YouTube InnerTube JSON API directly (bypasses HTML consent interstitials)
    innertube_payload: dict[str, Any] = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240401.00.00",
                "hl": "en",
                "gl": "US",
            }
        },
        "query": cleaned_q,
    }
    if sort_by == "recent":
        innertube_payload["params"] = "CAI%3D"
    elif sort_by == "channel":
        innertube_payload["params"] = "EgIQAg%3D%3D"

    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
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
    url = f"https://www.youtube.com/results?search_query={encoded}{sp_param}"
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                parsed = parse_youtube_search_results_from_html(resp.text)
                return parsed[:max_results]
    except Exception as exc:
        logger.debug("search_youtube_http notice for '%s': %s", cleaned_q, exc)
    return []


async def _fetch_podcast_rss_metadata(client: httpx.AsyncClient, feed_url: str) -> dict[str, Any]:
    """Fetch public podcast RSS XML feed to extract verified host/owner name, email, website, and social links."""
    meta: dict[str, Any] = {"emails": [], "owner_name": None, "website": None, "description": "", "social_urls": []}
    if not feed_url or not feed_url.startswith("http"):
        return meta
    try:
        chunks: list[str] = []
        total_len = 0
        async with client.stream("GET", feed_url, timeout=3.5) as resp:
            if resp.status_code != 200:
                return meta
            async for chunk in resp.aiter_text():
                chunks.append(chunk)
                total_len += len(chunk)
                if total_len >= 36000 or "<item" in chunk:
                    break
        xml_chunk = "".join(chunks)[:40000]
        item_idx = xml_chunk.find("<item")
        channel_xml = xml_chunk[:item_idx] if item_idx != -1 else xml_chunk

        m_email = re.search(r"<itunes:email>\s*<!\[CDATA\[(.*?)\]\]>\s*</itunes:email>|<itunes:email>(.*?)</itunes:email>", channel_xml, re.IGNORECASE | re.DOTALL)
        if m_email:
            raw_em = (m_email.group(1) or m_email.group(2) or "").strip()
            for em in extract_emails_from_text(raw_em):
                if em not in meta["emails"]:
                    meta["emails"].append(em)

        m_owner = re.search(r"<itunes:owner>.*?<itunes:name>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</itunes:name>", channel_xml, re.IGNORECASE | re.DOTALL)
        if m_owner:
            meta["owner_name"] = html_lib.unescape(m_owner.group(1).strip())

        m_link = re.search(r"<link>(?:<!\[CDATA\[)?(https?://[^<\]]+)(?:\]\]>)?</link>", channel_xml, re.IGNORECASE)
        if m_link:
            raw_link = html_lib.unescape(m_link.group(1).strip())
            if is_safe_company_website(raw_link):
                meta["website"] = canonicalize_url(raw_link)

        m_desc = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", channel_xml, re.IGNORECASE | re.DOTALL)
        desc_raw = html_lib.unescape(BeautifulSoup(m_desc.group(1), "lxml").get_text(" ", strip=True)) if m_desc else ""
        meta["description"] = desc_raw[:800]

        for em in extract_emails_from_text(channel_xml):
            if em not in meta["emails"]:
                meta["emails"].append(em)

        for u in extract_urls_from_text(channel_xml):
            lower_u = u.lower()
            if any(d in lower_u for d in ("youtube.com/@", "youtube.com/channel/", "youtube.com/c/", "linkedin.com/in/", "linkedin.com/company/")):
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
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=headers) as client:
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

                # Concurrently inspect RSS feeds for up to 8 shows to extract host, website, and business email
                rss_tasks = [
                    _fetch_podcast_rss_metadata(client, r.get("feedUrl", ""))
                    for r in sliced[:8]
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

                    yt_ch = next((u for u in social_urls if "youtube.com" in u.lower()), None)
                    li_url = next((u for u in social_urls if "linkedin.com/in/" in u.lower()), None)
                    ext_urls = [u for u in [website, apple_url, yt_ch, li_url, *social_urls] if u]

                    host_candidate = artist or owner_name
                    caption_parts = [f"{pod_name} Podcast"]
                    if host_candidate:
                        caption_parts.append(f"Hosted by {host_candidate}.")
                    if desc:
                        caption_parts.append(desc[:400])
                    if emails:
                        caption_parts.append(f"Contact: {', '.join(emails[:2])}")

                    items.append({
                        "post_url": apple_url or website or feed_url,
                        "post_caption": " ".join(caption_parts),
                        "posting_account": host_candidate or pod_name,
                        "posting_account_url": li_url or website or apple_url,
                        "video_url": yt_ch,
                        "has_video_element": True,
                        "published_label": "Apple Podcasts",
                        "keywords_matched": [cleaned_q, "podcast"],
                        "external_urls": list(dict.fromkeys(ext_urls)),
                        "comments": [],
                        "youtube_channel_url": yt_ch,
                        "podcast_name": pod_name,
                        "episode_title": f"{pod_name} — Official Show",
                        "rss_host_name": host_candidate,
                        "rss_emails": emails,
                        "official_website": website,
                        "host_linkedin_url": li_url,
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

    return {
        "channel_name": channel_name,
        "channel_url": canonicalize_url(channel_url) or channel_url,
        "emails": emails,
        "websites": websites[:10],
        "description": text[:3000],
        "host_candidate": host_candidate,
    }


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

