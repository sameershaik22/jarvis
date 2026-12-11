from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from app.config import get_settings
from app.services.browser_controller import BrowserController
from app.services.tavily_search import search_tavily
from app.services.page_extractor import (
    canonicalize_url,
    extract_emails_from_text,
    extract_phones_from_text,
    fetch_youtube_video_details,
    is_safe_company_website,
    parse_youtube_about_from_html,
)

logger = logging.getLogger(__name__)


@dataclass
class DiscoveredContact:
    email: str | None
    email_category: str  # host_direct_business | podcast_business | company_contact | channel_inquiry | unknown
    phone: str | None
    official_website: str | None
    contact_page: str | None
    source_type: str  # LinkedIn Profile | LinkedIn Post | LinkedIn Company | YouTube About | Official Website | Apollo
    source_url: str | None
    discovery_method: str
    verification_status: str  # Verified | Partially Verified | Unverified | Possible Match | Manual Review Required
    confidence_score: int
    notes: str
    discovered_host: str | None = None


def categorize_email(email: str, host_name: str | None, source_type: str) -> str:
    lower = email.lower()
    local_part = lower.split("@")[0]

    general_prefixes = ("info", "contact", "hello", "support", "media", "press", "admin", "office", "team")
    podcast_prefixes = ("podcast", "show", "booking", "bookings", "episode", "guest", "inquiries", "business")

    if source_type == "YouTube About":
        if any(p in local_part for p in podcast_prefixes):
            return "podcast_business"
        if any(local_part.startswith(p) for p in general_prefixes):
            return "channel_inquiry"
        # Check if host's name is actually in local part before classifying as host direct
        if host_name:
            tokens = [t.lower() for t in host_name.split() if len(t) > 2]
            if any(t in local_part for t in tokens):
                return "host_direct_business"
        return "channel_inquiry"

    if host_name:
        tokens = [t.lower() for t in host_name.split() if len(t) > 2]
        if any(t in local_part for t in tokens):
            return "host_direct_business"

    if any(p in local_part for p in podcast_prefixes):
        return "podcast_business"
    if any(local_part.startswith(p) for p in general_prefixes):
        return "company_contact"
    return "unknown"


async def _apollo_person_enrich(
    host_name: str,
    company_name: str | None,
    host_linkedin_url: str | None,
    official_website: str | None,
) -> dict[str, Any] | None:
    """Priority 3: Apollo API enrichment fallback (only if configured and verified match)."""
    settings = get_settings()
    if not settings.apollo_api_key or not settings.apollo_api_key.strip():
        return None

    parts = host_name.strip().split()
    if len(parts) < 2:
        return None
    first_name, last_name = parts[0], " ".join(parts[1:])
    domain = urlparse(official_website).netloc.replace("www.", "") if official_website else None

    payload: dict[str, Any] = {
        "first_name": first_name,
        "last_name": last_name,
        "reveal_personal_emails": False,
    }
    if company_name:
        payload["organization_name"] = company_name
    if domain:
        payload["domain"] = domain
    if host_linkedin_url:
        payload["linkedin_url"] = host_linkedin_url

    try:
        async with httpx.AsyncClient(timeout=4.5) as client:
            resp = await client.post(
                "https://api.apollo.io/api/v1/people/match",
                headers={
                    "Content-Type": "application/json",
                    "X-Api-Key": settings.apollo_api_key.strip(),
                },
                json=payload,
            )
            if resp.status_code != 200:
                logger.warning("Apollo API returned status %s", resp.status_code)
                return None
            data = resp.json()
            person = data.get("person")
            if not person:
                return None
            return {
                "email": person.get("email"),
                "email_status": person.get("email_status"),
                "name": person.get("name"),
                "title": person.get("title"),
                "linkedin_url": person.get("linkedin_url"),
                "organization": (person.get("organization") or {}).get("name"),
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Apollo API lookup failed: %s", exc)
        return None


async def discover_host_contacts(
    post_data: dict[str, Any],
    host_name: str | None,
    host_linkedin_url: str | None,
    company_name: str | None,
    official_website: str | None,
    youtube_channel_url: str | None,
    browser: BrowserController | None = None,
    allow_live_browser: bool = True,
) -> list[DiscoveredContact]:
    """Module 7: Host Contact Discovery following strict Priority 1 -> 2 -> 3."""
    discovered: list[DiscoveredContact] = []
    seen_emails: set[str] = set()
    resolved_contact_page: str | None = canonicalize_url(post_data.get("contact_page")) if post_data.get("contact_page") else None

    # Priority 1: LinkedIn post description, comments, and public links
    post_text = (post_data.get("post_caption") or "") + "\n" + "\n".join(post_data.get("comments") or [])
    post_emails = extract_emails_from_text(post_text)
    post_phones = extract_phones_from_text(post_text)
    for email in post_emails:
        seen_emails.add(email)
        cat = categorize_email(email, host_name, "LinkedIn Post")
        discovered.append(
            DiscoveredContact(
                email=email,
                email_category=cat,
                phone=post_phones[0] if post_phones else None,
                official_website=official_website,
                contact_page=resolved_contact_page,
                source_type="LinkedIn Post",
                source_url=post_data.get("post_url"),
                discovery_method="linkedin_post_caption_or_comments",
                verification_status="Partially Verified",
                confidence_score=72,
                notes="Extracted directly from LinkedIn post caption or comments.",
            )
        )

    # Check pre-extracted RSS / channel emails from post_data
    for email in post_data.get("rss_emails") or []:
        if email and email not in seen_emails:
            seen_emails.add(email)
            cat = categorize_email(email, host_name, "Podcast RSS")
            discovered.append(
                DiscoveredContact(
                    email=email,
                    email_category=cat,
                    phone=post_phones[0] if post_phones else None,
                    official_website=official_website or post_data.get("official_website"),
                    contact_page=None,
                    source_type="Podcast RSS",
                    source_url=post_data.get("post_url"),
                    discovery_method="podcast_rss_feed_metadata",
                    verification_status="Partially Verified",
                    confidence_score=80,
                    notes="Extracted from public podcast RSS feed / channel metadata.",
                    discovered_host=post_data.get("rss_host_name"),
                )
            )

    # Check host LinkedIn contact overlay / public profile text if browser active
    if allow_live_browser and browser is not None and host_linkedin_url and not discovered:
        contact_overlay = host_linkedin_url.rstrip("/") + "/overlay/contact-info/"
        res = await browser.open_url(contact_overlay, screenshot_label="li_contact_info")
        if res.success and (not res.gate or not res.gate.restricted):
            txt = await browser.read_visible_text(8000)
            for email in extract_emails_from_text(txt):
                if email not in seen_emails:
                    seen_emails.add(email)
                    cat = categorize_email(email, host_name, "LinkedIn Profile")
                    discovered.append(
                        DiscoveredContact(
                            email=email,
                            email_category=cat,
                            phone=(extract_phones_from_text(txt) or [None])[0],
                            official_website=official_website,
                            contact_page=None,
                            source_type="LinkedIn Profile",
                            source_url=host_linkedin_url,
                            discovery_method="linkedin_profile_contact_info",
                            verification_status="Verified",
                            confidence_score=88,
                            notes="Extracted from host LinkedIn profile contact info.",
                        )
                    )

    # Priority 2: Original YouTube channel About section (skip redundant HTTP call if batch metrics already checked it)
    skip_yt_http = (not allow_live_browser) and bool(post_data.get("_yt_metrics_checked"))
    if not discovered and youtube_channel_url and not skip_yt_http:
        yt_html = None
        if allow_live_browser and browser is not None and getattr(browser, "is_active", False):
            for yt_target in (youtube_channel_url.rstrip("/") + "/about", youtube_channel_url.rstrip("/")):
                yt_res = await browser.open_url(yt_target, screenshot_label="youtube_about")
                if yt_res.success and (not yt_res.gate or not yt_res.gate.restricted):
                    await browser.click("button:has-text('more'), yt-attributed-string button", timeout_ms=2000)
                    yt_html = await browser.get_html()
                    break
        elif get_settings().environment != "test":
            # Low-memory direct HTTP fetch (Zero-RAM Cloud Mode)
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667; SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
            }
            try:
                async with httpx.AsyncClient(timeout=4.0, follow_redirects=True, headers=headers) as client:
                    for yt_target in (youtube_channel_url.rstrip("/") + "/about", youtube_channel_url.rstrip("/")):
                        resp = await client.get(yt_target)
                        if resp.status_code == 200 and ("ytInitialData" in resp.text or "channelMetadataRenderer" in resp.text):
                            yt_html = resp.text
                            break
            except Exception as exc:
                logger.debug("YouTube channel HTTP about fetch notice: %s", exc)

        if yt_html:
            yt_about = parse_youtube_about_from_html(yt_html, youtube_channel_url)
            discovered_host = yt_about.get("host_candidate")
            if yt_about["websites"] and not official_website:
                official_website = yt_about["websites"][0]
            for email in yt_about["emails"]:
                if email not in seen_emails:
                    seen_emails.add(email)
                    cat = categorize_email(email, host_name or discovered_host, "YouTube About")
                    discovered.append(
                        DiscoveredContact(
                            email=email,
                            email_category=cat,
                            phone=None,
                            official_website=official_website,
                            contact_page=None,
                            source_type="YouTube About",
                            source_url=yt_about["channel_url"],
                            discovery_method="youtube_channel_about_section",
                            verification_status="Partially Verified",
                            confidence_score=78,
                            notes="Discovered in original podcast YouTube channel About section.",
                            discovered_host=discovered_host,
                        )
                    )

    # Priority 2b: Full YouTube episode Watch description (show notes often contain host direct/booking emails & websites)
    vid_url = post_data.get("video_url") or (
        post_data.get("post_url") if (post_data.get("post_url") and "watch?v=" in str(post_data.get("post_url"))) else None
    )
    if not discovered and vid_url and not skip_yt_http and get_settings().environment != "test":
        v_det = await fetch_youtube_video_details(vid_url)
        discovered_host = v_det.get("host_candidate")
        if v_det.get("websites") and not official_website:
            official_website = v_det["websites"][0]
        for email in v_det.get("emails") or []:
            if email not in seen_emails:
                seen_emails.add(email)
                cat = categorize_email(email, host_name or discovered_host, "YouTube About")
                discovered.append(
                    DiscoveredContact(
                        email=email,
                        email_category=cat,
                        phone=None,
                        official_website=official_website,
                        contact_page=None,
                        source_type="YouTube Episode",
                        source_url=vid_url,
                        discovery_method="youtube_watch_description",
                        verification_status="Partially Verified",
                        confidence_score=78,
                        notes="Discovered in full YouTube episode description show notes.",
                        discovered_host=discovered_host,
                    )
                )

    # Priority 2c: Fast Cross-Source Apple Podcasts / RSS Lookup by show name (extracts <itunes:email>, owner, website, LinkedIn)
    pod_name = post_data.get("podcast_name") or post_data.get("posting_account")
    if (
        not discovered
        and pod_name
        and not post_data.get("rss_emails")
        and get_settings().environment != "test"
    ):
        try:
            from app.services.page_extractor import search_itunes_podcasts
            clean_pod_q = re.sub(r"\s+(?:Podcast\s+Channel|Channel)$", "", str(pod_name), flags=re.IGNORECASE).strip()
            if clean_pod_q and len(clean_pod_q) >= 3:
                it_hits = await search_itunes_podcasts(clean_pod_q, max_results=2)
                for hit in it_hits:
                    hit_name = (hit.get("podcast_name") or "").lower()
                    if clean_pod_q.lower()[:10] not in hit_name and hit_name[:10] not in clean_pod_q.lower():
                        continue
                    if not official_website and hit.get("official_website") and is_safe_company_website(hit["official_website"]):
                        official_website = hit["official_website"]
                    if hit.get("linkedin_urls"):
                        post_data["linkedin_urls"] = list(dict.fromkeys([*(post_data.get("linkedin_urls") or []), *hit["linkedin_urls"]]))
                    if not post_data.get("rss_host_name") and hit.get("rss_host_name"):
                        post_data["rss_host_name"] = hit["rss_host_name"]
                    for email in hit.get("rss_emails") or []:
                        if email not in seen_emails:
                            seen_emails.add(email)
                            cat = categorize_email(email, host_name or hit.get("rss_host_name"), "Podcast RSS")
                            discovered.append(
                                DiscoveredContact(
                                    email=email,
                                    email_category=cat,
                                    phone=None,
                                    official_website=official_website,
                                    contact_page=None,
                                    source_type="Podcast RSS",
                                    source_url=hit.get("post_url") or post_data.get("post_url"),
                                    discovery_method="cross_source_itunes_rss_lookup",
                                    verification_status="Partially Verified",
                                    confidence_score=80,
                                    notes="Discovered from Apple Podcasts / public RSS <itunes:email> metadata.",
                                    discovered_host=hit.get("rss_host_name"),
                                )
                            )
                    if discovered:
                        break
        except Exception as rss_exc:
            logger.debug("Cross-source Apple RSS lookup notice: %s", rss_exc)

    # Check official company website /, /contact, /contact-us, /about
    if not official_website and post_data.get("official_website") and is_safe_company_website(post_data.get("official_website")):
        official_website = post_data["official_website"]

    if not discovered and official_website and is_safe_company_website(official_website) and get_settings().environment != "test":
        base_web = official_website.rstrip("/") + "/"
        candidate_pages = [
            u for u in (urljoin(base_web, "contact"), urljoin(base_web, "contact-us"), urljoin(base_web, "about"), official_website)
            if is_safe_company_website(u)
        ]
        page_texts: list[tuple[str, str]] = []
        if allow_live_browser and browser is not None and getattr(browser, "is_active", False):
            for candidate_url in candidate_pages:
                web_res = await browser.open_url(candidate_url, screenshot_label="official_site_contact")
                if web_res.success and (not web_res.gate or not web_res.gate.restricted):
                    txt = await browser.read_visible_text(10000)
                    if txt:
                        page_texts.append((candidate_url, txt))
                        if extract_emails_from_text(txt):
                            break
        elif candidate_pages:
            async def _fetch_site_text(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        from bs4 import BeautifulSoup
                        soup_w = BeautifulSoup(resp.text, "lxml")
                        mailto_emails: list[str] = []
                        found_li: list[str] = []
                        for a_tag in soup_w.find_all("a", href=True):
                            h_val = str(a_tag["href"]).strip()
                            if h_val.lower().startswith("mailto:"):
                                mailto_emails.append(h_val.split(":", 1)[1].split("?")[0].strip())
                            elif "linkedin.com/" in h_val.lower():
                                cu = canonicalize_url(h_val)
                                if cu and cu not in found_li:
                                    found_li.append(cu)
                        if found_li:
                            post_data["linkedin_urls"] = list(dict.fromkeys([*(post_data.get("linkedin_urls") or []), *found_li]))
                        txt = soup_w.get_text(" ", strip=True)
                        if mailto_emails:
                            txt = f"{' '.join(mailto_emails)} {txt}".strip()
                        return (url, txt) if txt else None
                except Exception:
                    return None
                return None

            async with httpx.AsyncClient(timeout=2.5, follow_redirects=True) as client:
                fetched = await asyncio.gather(*(_fetch_site_text(client, u) for u in candidate_pages), return_exceptions=True)
            for item in fetched:
                if isinstance(item, tuple):
                    page_texts.append(item)

        for candidate_url, txt in page_texts:
            if "contact" in candidate_url.lower() and not resolved_contact_page:
                resolved_contact_page = canonicalize_url(candidate_url)
            emails = extract_emails_from_text(txt)
            phones = extract_phones_from_text(txt)
            if emails and not discovered:
                for email in emails[:2]:
                    if email not in seen_emails:
                        seen_emails.add(email)
                        cat = categorize_email(email, host_name, "Official Website")
                        discovered.append(
                            DiscoveredContact(
                                email=email,
                                email_category=cat,
                                phone=phones[0] if phones else None,
                                official_website=official_website,
                                contact_page=resolved_contact_page or canonicalize_url(candidate_url),
                                source_type="Official Website",
                                source_url=canonicalize_url(candidate_url),
                                discovery_method="company_website_contact_page",
                                verification_status="Partially Verified",
                                confidence_score=74,
                                notes="Extracted from official host/company website.",
                            )
                        )
                break

        if resolved_contact_page:
            for d in discovered:
                if not d.contact_page:
                    d.contact_page = resolved_contact_page
                if not d.official_website:
                    d.official_website = official_website

    # Check Serper/Tavily public web search once for host/podcast contact or booking email (high-hit syntax)
    if not discovered and (host_name or pod_name):
        q_target = (
            f'"{host_name}" {company_name or pod_name or "podcast"} email OR "@"'
            if host_name
            else f'"{pod_name}" podcast email OR contact'
        )
        try:
            t_res = await search_tavily(q_target, max_results=3)
            for r in t_res:
                content = (r.get("content") or "") + " " + (r.get("title") or "")
                emails = extract_emails_from_text(content)
                for email in emails:
                    if email not in seen_emails:
                        seen_emails.add(email)
                        cat = categorize_email(email, host_name or pod_name, "Official Website" if host_name else "YouTube About")
                        discovered.append(
                            DiscoveredContact(
                                email=email,
                                email_category=cat,
                                phone=None,
                                official_website=official_website or r.get("url"),
                                contact_page=r.get("url"),
                                source_type="Official Website" if host_name else "YouTube About",
                                source_url=r.get("url"),
                                discovery_method="public_web_search_snippet" if host_name else "public_podcast_inquiry_search",
                                verification_status="Partially Verified",
                                confidence_score=72,
                                notes=f"Discovered via public web search: {r.get('url')}",
                            )
                        )
                if discovered:
                    break
        except Exception:
            pass

    # Priority 3: Apollo fallback ONLY if no email found above
    if not discovered and host_name:
        apollo_match = await _apollo_person_enrich(
            host_name=host_name,
            company_name=company_name,
            host_linkedin_url=host_linkedin_url,
            official_website=official_website,
        )
        if apollo_match and apollo_match.get("email"):
            matched_company = (apollo_match.get("organization") or "").lower()
            comp_ok = bool(not company_name or (company_name.lower() in matched_company or matched_company in company_name.lower()))
            li_ok = bool(
                not host_linkedin_url
                or not apollo_match.get("linkedin_url")
                or canonicalize_url(host_linkedin_url) == canonicalize_url(apollo_match.get("linkedin_url"))
            )
            status = "Partially Verified" if (comp_ok and li_ok) else "Manual Review Required"
            conf = 80 if (comp_ok and li_ok) else 50
            discovered.append(
                DiscoveredContact(
                    email=apollo_match["email"].lower(),
                    email_category="host_direct_business",
                    phone=None,
                    official_website=official_website,
                    contact_page=resolved_contact_page,
                    source_type="Apollo",
                    source_url=apollo_match.get("linkedin_url") or host_linkedin_url or "https://app.apollo.io",
                    discovery_method="apollo_people_match_fallback",
                    verification_status=status,
                    confidence_score=conf,
                    notes=f"Apollo enrichment match (company_match={comp_ok}, linkedin_match={li_ok}, apollo_status={apollo_match.get('email_status')}).",
                )
            )

    # Always record website/no-email record if nothing found so evidence isn't silently lost
    if not discovered:
        discovered.append(
            DiscoveredContact(
                email=None,
                email_category="unknown",
                phone=post_phones[0] if post_phones else None,
                official_website=official_website,
                contact_page=resolved_contact_page,
                source_type="LinkedIn Post",
                source_url=youtube_channel_url or host_linkedin_url or post_data.get("post_url"),
                discovery_method="multi_source_search_exhausted",
                verification_status="Unverified",
                confidence_score=25,
                notes="No public business email discovered across LinkedIn, YouTube About, official website, or Apollo.",
            )
        )

    return discovered

