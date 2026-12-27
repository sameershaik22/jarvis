from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass
class VerificationSummary:
    identity_status: str  # Verified | Partially Verified | Unverified | Possible Match | Manual Review Required
    contact_status: str  # Verified | Partially Verified | Unverified | Possible Match | Manual Review Required
    confidence_score: int
    manual_review_required: bool
    notes: str


def _normalize_domain(value: str | None, *, is_url: bool = False) -> str | None:
    """Return a normalized DNS hostname, or None when the input is unusable."""
    if not value or not isinstance(value, str):
        return None

    candidate = value.strip()
    if not candidate:
        return None

    if is_url:
        # urlparse treats a bare domain as a path; accept both URL and bare-domain inputs.
        has_explicit_scheme = "://" in candidate
        parsed = urlparse(candidate if has_explicit_scheme else f"//{candidate}")
        try:
            # Only ordinary web URLs are valid evidence for an official website.
            if has_explicit_scheme and parsed.scheme.lower() not in {"http", "https"}:
                return None
            # Reject user-info URLs such as https://attacker@trusted.example.
            if parsed.username is not None or parsed.password is not None:
                return None
            candidate = parsed.hostname or ""
            _ = parsed.port  # Force validation of an explicitly supplied port.
        except ValueError:
            return None
    else:
        # Email domains must not contain URL paths, ports, or user-info.
        if any(char in candidate for char in "/:@?#"):
            return None

    domain = candidate.strip().rstrip(".").lower()
    if domain.startswith("www."):
        domain = domain[4:]

    if not domain or "." not in domain:
        return None
    if any(not label or len(label) > 63 for label in domain.split(".")):
        return None
    if any(not (label[0].isalnum() and label[-1].isalnum()) for label in domain.split(".")):
        return None
    if any(not all(char.isalnum() or char == "-" for char in label) for label in domain.split(".")):
        return None

    return domain


def _email_domain_matches_site(email: str | None, official_website: str | None) -> bool:
    if not email or email.count("@") != 1 or any(char.isspace() for char in email):
        return False

    local_part, raw_domain = email.rsplit("@", 1)
    if not local_part:
        return False

    email_domain = _normalize_domain(raw_domain)
    site_domain = _normalize_domain(official_website, is_url=True)
    if not email_domain or not site_domain:
        return False

    # Require a DNS label boundary. A deceptive suffix such as "notexample.com"
    # must not match "example.com".
    return email_domain == site_domain or email_domain.endswith(f".{site_domain}")


def verify_host_and_contact(
    host_name: str | None,
    host_linkedin_url: str | None,
    company_name: str | None,
    official_website: str | None,
    youtube_channel_url: str | None,
    email: str | None,
    email_category: str,
    contact_source_type: str | None,
    host_confidence: int = 0,
) -> VerificationSummary:
    """Module 8: Cross-source identity and contact verification."""
    signals = 0
    reasons: list[str] = []

    if host_name:
        signals += 1
        reasons.append("host name identified")
    if host_linkedin_url:
        signals += 1
        reasons.append("host LinkedIn URL verified")
    if company_name:
        signals += 1
        reasons.append("company associated")
    if official_website:
        signals += 1
        reasons.append("official website recorded")
    if youtube_channel_url:
        signals += 1
        reasons.append("original YouTube channel linked")

    # Determine identity status
    if signals >= 4 and host_confidence >= 75:
        identity_status = "Verified"
    elif signals >= 3 and host_name:
        identity_status = "Partially Verified"
    elif host_name and signals >= 1:
        identity_status = "Possible Match"
    else:
        identity_status = "Manual Review Required"

    # Cross-check email domain against official website if both exist.
    domain_matches_site = _email_domain_matches_site(email, official_website)
    if domain_matches_site:
        reasons.append("email domain matches official website")

    if not email:
        contact_status = "Unverified"
    elif email_category == "channel_inquiry":
        # Never classify generic channel inquiry emails as verified personal business emails.
        contact_status = "Unverified"
    elif domain_matches_site and identity_status == "Verified" and email_category == "host_direct_business":
        contact_status = "Verified"
    elif domain_matches_site and email_category in ("host_direct_business", "podcast_business"):
        contact_status = "Partially Verified"
    elif contact_source_type == "LinkedIn Profile" and email_category == "host_direct_business":
        contact_status = "Verified"
    elif contact_source_type in ("YouTube About", "Official Website") and email:
        contact_status = "Partially Verified" if domain_matches_site else "Unverified"
    elif contact_source_type == "Apollo":
        contact_status = "Partially Verified" if identity_status in ("Verified", "Partially Verified") else "Manual Review Required"
    else:
        contact_status = "Unverified"

    confidence = min(100, max(host_confidence, signals * 18 + (15 if domain_matches_site else 0)))
    manual_review = identity_status in ("Manual Review Required", "Possible Match") or contact_status == "Manual Review Required"

    return VerificationSummary(
        identity_status=identity_status,
        contact_status=contact_status,
        confidence_score=confidence,
        manual_review_required=manual_review,
        notes="; ".join(reasons) if reasons else "Insufficient verification signals.",
    )
