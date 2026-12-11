from __future__ import annotations

import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup
import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# Short in-memory cooldown timestamps to avoid hammering rate-limited/quota-exhausted endpoints
_tavily_cooldown_until: float = 0.0
_serper_cooldown_until: float = 0.0
_exa_cooldown_until: float = 0.0
_firecrawl_cooldown_until: float = 0.0
_ddg_cooldown_until: float = 0.0


async def _search_serper(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    recent_days: int | None = None,
) -> list[dict[str, Any]]:
    """Drop-in Google Search via Serper.dev (2,500 free queries, no credit card)."""
    global _serper_cooldown_until
    settings = get_settings()
    if (
        time.monotonic() < _serper_cooldown_until
        or not settings.serper_api_key
        or not settings.serper_api_key.strip()
    ):
        return []

    effective_q = query.strip()
    if include_domains:
        domains_str = " OR ".join(f"site:{d.strip()}" for d in include_domains if d.strip())
        if domains_str and "site:" not in effective_q.lower():
            effective_q = f"{domains_str} {effective_q}"

    payload: dict[str, Any] = {"q": effective_q, "num": min(10, max(1, max_results))}
    if recent_days is not None and recent_days > 0:
        if recent_days <= 7:
            payload["tbs"] = "qdr:w"
        elif recent_days <= 35:
            payload["tbs"] = "qdr:m"
        else:
            payload["tbs"] = "qdr:y"

    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.post(
                "https://google.serper.dev/search",
                headers={
                    "X-API-KEY": settings.serper_api_key.strip(),
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code == 200:
                organic = resp.json().get("organic", [])
                results = [
                    {
                        "title": item.get("title", ""),
                        "url": item.get("link", ""),
                        "content": item.get("snippet", ""),
                        "published_date": item.get("date"),
                    }
                    for item in organic[:max_results]
                    if item.get("link")
                ]
                if results:
                    logger.info("Serper search for '%s' returned %d results", effective_q, len(results))
                return results
            if resp.status_code in (401, 402, 403, 429):
                _serper_cooldown_until = time.monotonic() + 300.0
            logger.warning("Serper search returned status %d (%s)", resp.status_code, resp.text[:120])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Serper search notice for '%s': %s", effective_q, exc)
    return []


async def _search_exa(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    recent_days: int | None = None,
) -> list[dict[str, Any]]:
    """Drop-in semantic web search via Exa.ai ($10/mo free credits, no credit card)."""
    global _exa_cooldown_until
    settings = get_settings()
    if (
        time.monotonic() < _exa_cooldown_until
        or not settings.exa_api_key
        or not settings.exa_api_key.strip()
    ):
        return []

    payload: dict[str, Any] = {
        "query": query.strip(),
        "numResults": min(10, max(1, max_results)),
        "type": "auto",
        "contents": {"text": {"maxCharacters": 800}},
    }
    if include_domains:
        payload["includeDomains"] = include_domains
    if exclude_domains:
        payload["excludeDomains"] = exclude_domains
    if recent_days is not None and recent_days > 0:
        start_dt = datetime.now(timezone.utc) - timedelta(days=recent_days)
        payload["startPublishedDate"] = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        async with httpx.AsyncClient(timeout=7.0) as client:
            resp = await client.post(
                "https://api.exa.ai/search",
                headers={
                    "x-api-key": settings.exa_api_key.strip(),
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code == 200:
                items = resp.json().get("results", [])
                results = [
                    {
                        "title": item.get("title") or "",
                        "url": item.get("url") or "",
                        "content": item.get("text") or "",
                    }
                    for item in items[:max_results]
                    if item.get("url")
                ]
                if results:
                    logger.info("Exa search for '%s' returned %d results", query, len(results))
                return results
            if resp.status_code in (401, 402, 403, 429):
                _exa_cooldown_until = time.monotonic() + 300.0
            logger.warning("Exa search returned status %d (%s)", resp.status_code, resp.text[:120])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Exa search notice for '%s': %s", query, exc)
    return []


async def _search_firecrawl(
    query: str,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """Drop-in web search via Firecrawl (1,000 free credits/mo, no credit card)."""
    global _firecrawl_cooldown_until
    settings = get_settings()
    if (
        time.monotonic() < _firecrawl_cooldown_until
        or not settings.firecrawl_api_key
        or not settings.firecrawl_api_key.strip()
    ):
        return []

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                "https://api.firecrawl.dev/v1/search",
                headers={
                    "Authorization": f"Bearer {settings.firecrawl_api_key.strip()}",
                    "Content-Type": "application/json",
                },
                json={"query": query.strip(), "limit": min(10, max(1, max_results))},
            )
            if resp.status_code == 200:
                items = resp.json().get("data", [])
                results = [
                    {
                        "title": item.get("title") or "",
                        "url": item.get("url") or "",
                        "content": item.get("description") or item.get("markdown", "")[:600],
                    }
                    for item in items[:max_results]
                    if item.get("url")
                ]
                if results:
                    logger.info("Firecrawl search for '%s' returned %d results", query, len(results))
                return results
            if resp.status_code in (401, 402, 403, 429):
                _firecrawl_cooldown_until = time.monotonic() + 300.0
            logger.warning("Firecrawl search returned status %d (%s)", resp.status_code, resp.text[:120])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Firecrawl search notice for '%s': %s", query, exc)
    return []


async def search_web_ddg(
    query: str,
    max_results: int = 6,
    include_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Resilient zero-dependency public search engine fallback when Tavily quota is reached."""
    global _ddg_cooldown_until
    if time.monotonic() < _ddg_cooldown_until:
        return []

    effective_query = query.strip()
    if include_domains:
        domains_str = " OR ".join(f"site:{d.strip()}" for d in include_domains if d.strip())
        if domains_str and "site:" not in effective_query.lower():
            effective_query = f"{domains_str} {effective_query}"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    results: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers=headers) as client:
            resp = await client.post("https://html.duckduckgo.com/html/", data={"q": effective_query})
            if resp.status_code in (202, 403, 429):
                # Back off cleanly if cloud IP is rate-limited or gated
                _ddg_cooldown_until = time.monotonic() + 180.0
                logger.info("DDG search gated/rate-limited (%d); backing off for 180s.", resp.status_code)
                return []
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "lxml")
                for r in soup.select(".result"):
                    title_el = r.select_one(".result__title a")
                    snippet_el = r.select_one(".result__snippet")
                    if title_el:
                        raw_href = title_el.get("href", "")
                        real_url = raw_href
                        if "uddg=" in raw_href:
                            m = re.search(r"uddg=([^&]+)", raw_href)
                            if m:
                                real_url = urllib.parse.unquote(m.group(1))
                        if not real_url.startswith("http"):
                            continue
                        results.append({
                            "title": title_el.get_text(strip=True),
                            "url": real_url,
                            "content": snippet_el.get_text(strip=True) if snippet_el else "",
                        })
                        if len(results) >= max_results:
                            break
                if results:
                    logger.info("Public search fallback for '%s' returned %d results", effective_query, len(results))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Public search fallback notice for '%s': %s", effective_query, exc)
    return results


async def search_tavily(
    query: str,
    max_results: int = 5,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    recent_days: int | None = None,
) -> list[dict[str, Any]]:
    """Search Google / Web via Tavily Search API with automatic high-speed public web fallback."""
    global _tavily_cooldown_until
    settings = get_settings()
    cleaned_query = query.strip()

    if settings.environment == "test":
        return []

    has_live_serp_provider = False

    # 1. Try Serper.dev FIRST when configured (fast Google SERP, avoids Tavily quota timeouts)
    if (
        time.monotonic() >= _serper_cooldown_until
        and settings.serper_api_key
        and settings.serper_api_key.strip()
    ):
        res = await _search_serper(cleaned_query, max_results=max_results, include_domains=include_domains, recent_days=recent_days)
        if res:
            return res
        # If Serper didn't enter cooldown (returned 200 OK with empty results), avoid slow DDG scraping
        if time.monotonic() >= _serper_cooldown_until:
            has_live_serp_provider = True

    # 2. Try Tavily API if configured and not cooled down
    if (
        time.monotonic() >= _tavily_cooldown_until
        and settings.tavily_api_key
        and settings.tavily_api_key.strip()
    ):
        payload: dict[str, Any] = {
            "api_key": settings.tavily_api_key.strip(),
            "query": cleaned_query,
            "search_depth": "basic",
            "max_results": max_results,
        }
        if include_domains:
            payload["include_domains"] = include_domains
        if exclude_domains:
            payload["exclude_domains"] = exclude_domains

        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.post("https://api.tavily.com/search", json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    results = data.get("results", [])
                    has_live_serp_provider = True
                    if results:
                        logger.info("Tavily search for '%s' returned %d results", cleaned_query, len(results))
                        return results
                else:
                    if resp.status_code in (401, 403, 429, 432):
                        _tavily_cooldown_until = time.monotonic() + 3600.0
                    logger.warning("Tavily search returned status %d (%s). Falling back to resilient web discovery.", resp.status_code, resp.text[:120])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Tavily search notice for query '%s': %s. Falling back to resilient web discovery.", cleaned_query, exc)

    if has_live_serp_provider:
        return []

    # 3. Try Exa.ai ($10/mo free credits, no credit card)
    res = await _search_exa(cleaned_query, max_results=max_results, include_domains=include_domains, exclude_domains=exclude_domains, recent_days=recent_days)
    if res:
        return res

    # 3. Try Firecrawl (1,000 free credits/mo, no credit card)
    res = await _search_firecrawl(cleaned_query, max_results=max_results)
    if res:
        return res

    # 4. Zero-key free fallback: Public web search (DDG)
    ddg_res = await search_web_ddg(cleaned_query, max_results=max_results, include_domains=include_domains)
    if ddg_res:
        return ddg_res

    # 5. Zero-key cloud-safe fallback: YouTube InnerTube / Apple Podcasts RSS
    lower_q = cleaned_query.lower()
    if "youtube.com" in lower_q or "youtube channel" in lower_q:
        try:
            from app.services.page_extractor import search_youtube_http
            yt_q = re.sub(r"site:\S+", "", cleaned_query).strip()
            yt_items = await search_youtube_http(yt_q, max_results=max_results)
            return [
                {
                    "title": item.get("channel_name") or item.get("title") or "",
                    "url": item.get("channel_url") or item.get("video_url") or "",
                    "content": f"{item.get('title', '')} {item.get('description', '')}".strip(),
                }
                for item in yt_items
                if (item.get("channel_url") or item.get("video_url"))
            ]
        except Exception:
            pass
    elif "linkedin.com" not in lower_q and ("podcast" in lower_q or "host" in lower_q):
        try:
            from app.services.page_extractor import search_itunes_podcasts
            clean_it_q = re.sub(r'site:\S+|["\']|\b(contact|email|inquiries|host|channel|founder|interviews|episodes)\b', "", cleaned_query, flags=re.IGNORECASE)
            clean_it_q = re.sub(r"\s+", " ", clean_it_q).strip()
            if clean_it_q:
                it_items = await search_itunes_podcasts(clean_it_q, max_results=max_results)
                return [
                    {
                        "title": f"{it.get('podcast_name', '')} - Hosted by {it.get('rss_host_name', '')}".strip(" -"),
                        "url": it.get("official_website") or it.get("post_url") or "",
                        "content": it.get("post_caption") or "",
                    }
                    for it in it_items
                    if (it.get("official_website") or it.get("post_url"))
                ]
        except Exception:
            pass

    return []

