from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup
import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


async def search_web_ddg(
    query: str,
    max_results: int = 6,
    include_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Resilient zero-dependency public search engine fallback when Tavily quota is reached."""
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
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=headers) as client:
            resp = await client.post("https://html.duckduckgo.com/html/", data={"q": effective_query})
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
) -> list[dict[str, Any]]:
    """Search Google / Web via Tavily Search API with automatic high-speed public web fallback."""
    settings = get_settings()
    cleaned_query = query.strip()

    if settings.environment != "test" and settings.tavily_api_key and settings.tavily_api_key.strip():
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
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post("https://api.tavily.com/search", json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    results = data.get("results", [])
                    if results:
                        logger.info("Tavily search for '%s' returned %d results", cleaned_query, len(results))
                        return results
                else:
                    logger.warning("Tavily search returned status %d (%s). Falling back to resilient web discovery.", resp.status_code, resp.text[:120])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Tavily search notice for query '%s': %s. Falling back to resilient web discovery.", cleaned_query, exc)

    # Automatic fallback: Resilient direct public web search (anti-bot-safe, zero quota limits)
    return await search_web_ddg(cleaned_query, max_results=max_results, include_domains=include_domains)

