from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from app.config import get_settings
from app.services.browser_controller import BrowserController
from app.services.tavily_search import search_tavily
from app.services.page_extractor import (
    build_google_search_url,
    canonicalize_url,
    classify_external_links,
    extract_urls_from_text,
    is_safe_company_website,
    parse_google_results_from_html,
)


@dataclass
class HostCompanyResearchResult:
    host_linkedin_url: str | None
    host_designation: str | None
    company_name: str | None
    company_linkedin_url: str | None
    official_website: str | None
    company_location: str | None
    relationship_status: str  # Verified | Possible Match | Unverified | Manual Review Required
    evidence_urls: list[str]
    notes: str


async def research_host_company(
    host_name: str | None,
    host_linkedin_url: str | None,
    initial_company_name: str | None,
    post_external_urls: list[str] | None = None,
    browser: BrowserController | None = None,
    allow_live_browser: bool = True,
    podcast_name: str | None = None,
    discovered_emails: list[str] | None = None,
) -> HostCompanyResearchResult:
    """Module 6: Verify ONLY the podcast host's profile and associated company.

    Does NOT prospect other employees or marketing decision-makers.
    """
    evidence_urls: list[str] = []
    designation: str | None = None
    company_name = initial_company_name
    company_linkedin_url: str | None = None
    official_website: str | None = None
    company_location: str | None = None
    notes_parts: list[str] = []

    classified = classify_external_links(post_external_urls or [])
    if classified["linkedin_companies"]:
        company_linkedin_url = classified["linkedin_companies"][0]
        evidence_urls.append(company_linkedin_url)
    if classified["websites"]:
        official_website = classified["websites"][0]
        evidence_urls.append(official_website)

    # Derive custom domain website directly from YouTube/RSS business emails (never freemail)
    _FREEMAIL_DOMAINS = {
        "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com",
        "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "mail.com",
    }
    if not official_website and discovered_emails:
        for em in discovered_emails:
            if "@" in str(em):
                dom = str(em).split("@", 1)[1].strip().lower()
                if dom and dom not in _FREEMAIL_DOMAINS and "." in dom:
                    candidate_web = f"https://{dom}"
                    if is_safe_company_website(candidate_web):
                        official_website = candidate_web
                        evidence_urls.append(official_website)
                        notes_parts.append(f"Derived official website from business email domain: {official_website}")
                        break

    resolved_host_linkedin = canonicalize_url(host_linkedin_url)

    # If website is known (from YouTube links or email domain) and company_name or LinkedIn is missing, fetch homepage metadata directly (0 tokens)
    if official_website and is_safe_company_website(official_website) and get_settings().environment != "test" and (
        not company_name or not company_linkedin_url or not resolved_host_linkedin
    ):
        try:
            async with httpx.AsyncClient(timeout=2.5, follow_redirects=True) as client:
                w_resp = await client.get(official_website)
                if w_resp.status_code == 200 and w_resp.text:
                    w_soup = BeautifulSoup(w_resp.text, "lxml")
                    for a_tag in w_soup.find_all("a", href=True):
                        cu = canonicalize_url(str(a_tag["href"]))
                        if not cu:
                            continue
                        low_u = cu.lower()
                        if "linkedin.com/company/" in low_u and not company_linkedin_url:
                            company_linkedin_url = cu
                            evidence_urls.append(cu)
                        elif "linkedin.com/in/" in low_u and not resolved_host_linkedin and host_name:
                            toks = [t.lower() for t in host_name.split() if len(t) > 2]
                            if any(t in low_u for t in toks):
                                resolved_host_linkedin = cu
                                evidence_urls.append(cu)
                    if not company_name:
                        og_site = w_soup.find("meta", attrs={"property": "og:site_name"})
                        app_name = w_soup.find("meta", attrs={"name": "application-name"})
                        raw_title = (
                            (og_site.get("content") if og_site else None)
                            or (app_name.get("content") if app_name else None)
                            or (w_soup.title.get_text(" ", strip=True) if w_soup.title else "")
                        )
                        if raw_title:
                            clean_co = re.split(r"\s*[|\-–—:]\s*", raw_title.strip())[0].strip()
                            if clean_co and 2 <= len(clean_co) <= 60 and "just a moment" not in clean_co.lower():
                                company_name = clean_co
                                notes_parts.append(f"Extracted company name '{company_name}' from official website.")
        except Exception:
            pass

    if resolved_host_linkedin:
        evidence_urls.append(resolved_host_linkedin)

    # Step 1 (Parallel Cloud Lookup): Search Host LinkedIn, Company LinkedIn, and Website concurrently
    async def _find_host_li():
        if not (host_name and not resolved_host_linkedin):
            return []
        ctx_hint = company_name or podcast_name or "podcast host"
        return await search_tavily(f'{host_name} {ctx_hint} site:linkedin.com/in', max_results=3)

    async def _find_comp_li():
        if not (company_name and not company_linkedin_url):
            return []
        return await search_tavily(f'"{company_name}" site:linkedin.com/company', max_results=2)

    async def _find_web():
        if not (company_name and not official_website):
            return []
        return await search_tavily(f'"{company_name}" official website', max_results=3)

    t_host_res, t_comp_res, t_web_res = await asyncio.gather(
        _find_host_li(), _find_comp_li(), _find_web(), return_exceptions=True
    )

    if isinstance(t_host_res, list):
        for r in t_host_res:
            u = r.get("url", "")
            if "linkedin.com/in/" in u:
                resolved_host_linkedin = canonicalize_url(u)
                if resolved_host_linkedin:
                    evidence_urls.append(resolved_host_linkedin)
                    notes_parts.append(f"Located host LinkedIn via search: {resolved_host_linkedin}")
                    title_txt = r.get("title") or ""
                    m_role = re.search(
                        r"[-–—|]\s*([^|–—]{3,80}?)\s+(?:at|@)\s+([^|–—]{2,60}?)(?:\s*[|–—]\s*LinkedIn|$)",
                        title_txt,
                        re.IGNORECASE,
                    )
                    if m_role:
                        if not designation:
                            designation = m_role.group(1).strip(" .,-")
                        if not company_name:
                            cand_c = m_role.group(2).strip(" .,-")
                            if cand_c and "linkedin" not in cand_c.lower():
                                company_name = cand_c
                    break

    if isinstance(t_comp_res, list):
        for r in t_comp_res:
            u = r.get("url", "")
            if "linkedin.com/company/" in u:
                company_linkedin_url = canonicalize_url(u)
                if company_linkedin_url:
                    evidence_urls.append(company_linkedin_url)
                    notes_parts.append(f"Located company LinkedIn: {company_linkedin_url}")
                    break

    if isinstance(t_web_res, list):
        for m in t_web_res:
            u = m.get("url", "")
            if is_safe_company_website(u):
                official_website = canonicalize_url(u) or u
                evidence_urls.append(official_website)
                notes_parts.append(f"Located company website via web search: {official_website}")
                break

    # If host LinkedIn just uncovered company_name for the first time, look up missing company LinkedIn / website in parallel
    if company_name and (
        (not company_linkedin_url and not isinstance(t_comp_res, list))
        or (not official_website and not isinstance(t_web_res, list))
    ):
        post_comp_res, post_web_res = await asyncio.gather(
            search_tavily(f'"{company_name}" site:linkedin.com/company', max_results=2) if not company_linkedin_url else asyncio.sleep(0, result=[]),
            search_tavily(f'"{company_name}" official website', max_results=3) if not official_website else asyncio.sleep(0, result=[]),
            return_exceptions=True,
        )
        if isinstance(post_comp_res, list):
            for r in post_comp_res:
                u = r.get("url", "")
                if "linkedin.com/company/" in u:
                    company_linkedin_url = canonicalize_url(u)
                    if company_linkedin_url:
                        evidence_urls.append(company_linkedin_url)
                        break
        if isinstance(post_web_res, list):
            for m in post_web_res:
                u = m.get("url", "")
                if is_safe_company_website(u):
                    official_website = canonicalize_url(u) or u
                    evidence_urls.append(official_website)
                    break

    if allow_live_browser and browser is not None and getattr(browser, "is_active", False) and host_name:
        if not resolved_host_linkedin:
            search_url = f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(host_name)}"
            res = await browser.open_url(search_url, screenshot_label="host_li_search")
            if res.success and (not res.gate or not res.gate.restricted):
                html = await browser.get_html()
                soup = BeautifulSoup(html, "lxml")
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    if "/in/" in href:
                        resolved_host_linkedin = canonicalize_url(
                            href if href.startswith("http") else f"https://www.linkedin.com{href}"
                        )
                        if resolved_host_linkedin:
                            evidence_urls.append(resolved_host_linkedin)
                            notes_parts.append(f"Located host LinkedIn via search: {resolved_host_linkedin}")
                            break

        # Step 2: Open host LinkedIn profile if accessible
        if resolved_host_linkedin:
            prof_res = await browser.open_url(resolved_host_linkedin, screenshot_label="host_profile")
            if prof_res.success and (not prof_res.gate or not prof_res.gate.restricted):
                prof_html = await browser.get_html()
                soup = BeautifulSoup(prof_html, "lxml")
                headline_el = soup.select_one(".text-body-medium, h2")
                if headline_el:
                    designation = re.sub(r"\s+", " ", headline_el.get_text(" ", strip=True))[:200]
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    if "/company/" in href and not company_linkedin_url:
                        company_linkedin_url = canonicalize_url(
                            href if href.startswith("http") else f"https://www.linkedin.com{href}"
                        )
                        if company_linkedin_url:
                            evidence_urls.append(company_linkedin_url)
                            if not company_name:
                                comp_txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                                if comp_txt:
                                    company_name = comp_txt[:150]
                notes_parts.append("Inspected host LinkedIn profile.")
            elif prof_res.gate and prof_res.gate.restricted:
                notes_parts.append(f"Host LinkedIn access gated: {prof_res.gate.reason}")

        # Step 3: Open company LinkedIn page if available & accessible
        if company_linkedin_url:
            comp_res = await browser.open_url(company_linkedin_url, screenshot_label="host_company_li")
            if comp_res.success and (not comp_res.gate or not comp_res.gate.restricted):
                comp_html = await browser.get_html()
                soup = BeautifulSoup(comp_html, "lxml")
                body_text = soup.get_text(" ", strip=True)
                if not company_name:
                    h1 = soup.find("h1")
                    if h1:
                        company_name = re.sub(r"\s+", " ", h1.get_text(" ", strip=True))[:150]
                for u in extract_urls_from_text(body_text):
                    if is_safe_company_website(u) and not official_website:
                        official_website = u
                        evidence_urls.append(u)
                        break
                loc_match = re.search(r"Headquarters\s+([A-Za-z0-9 ,.-]{3,80})", body_text)
                if loc_match:
                    company_location = loc_match.group(1).strip()
                notes_parts.append("Inspected host company LinkedIn page (Employees/About scope limited to host verification).")

    # Step 4 (Browser Google fallback if website still missing)
    if allow_live_browser and browser is not None and getattr(browser, "is_active", False) and company_name and not official_website:
        g_res = await browser.open_url(build_google_search_url(f'"{company_name}" official website'), screenshot_label="company_web_search")
        if g_res.success and (not g_res.gate or not g_res.gate.restricted):
            g_matches = parse_google_results_from_html(await browser.get_html())
            for m in g_matches:
                if is_safe_company_website(m.get("url")):
                    official_website = canonicalize_url(m["url"]) or m["url"]
                    evidence_urls.append(official_website)
                    notes_parts.append(f"Located company website via Google search: {official_website}")
                    break

    if resolved_host_linkedin and (company_linkedin_url or official_website) and company_name:
        rel_status = "Verified"
    elif company_name or resolved_host_linkedin:
        rel_status = "Possible Match"
    else:
        rel_status = "Unverified"

    return HostCompanyResearchResult(
        host_linkedin_url=resolved_host_linkedin,
        host_designation=designation,
        company_name=company_name,
        company_linkedin_url=company_linkedin_url,
        official_website=official_website,
        company_location=company_location,
        relationship_status=rel_status,
        evidence_urls=list(dict.fromkeys(evidence_urls)),
        notes=" ".join(notes_parts) if notes_parts else "Company research completed from available public metadata.",
    )

