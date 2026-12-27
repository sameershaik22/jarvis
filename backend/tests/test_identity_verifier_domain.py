import pytest

from app.services.identity_verifier import verify_host_and_contact


def _verify(email: str | None, website: str | None):
    return verify_host_and_contact(
        host_name="Alex Example",
        host_linkedin_url="https://www.linkedin.com/in/alex-example",
        company_name="Example Co",
        official_website=website,
        youtube_channel_url="https://www.youtube.com/@example",
        email=email,
        email_category="host_direct_business",
        contact_source_type="Official Website",
        host_confidence=95,
    )


@pytest.mark.parametrize(
    ("email", "website"),
    [
        ("alex@example.com", "https://www.example.com/about"),
        ("alex@mail.example.com", "https://example.com"),
        ("alex@example.com", "example.com/contact"),
        ("alex@example.com.", "https://example.com/"),
    ],
)
def test_email_domain_matches_exact_site_or_valid_subdomain(email, website):
    result = _verify(email, website)

    assert result.contact_status == "Verified"
    assert "email domain matches official website" in result.notes


@pytest.mark.parametrize(
    ("email", "website"),
    [
        ("alex@notexample.com", "https://example.com"),
        ("alex@example.com.evil.test", "https://example.com"),
        ("alex@evil-example.com", "https://www.example.com"),
        ("alex@example.com", "https://example.com.evil.test"),
    ],
)
def test_email_domain_suffix_lookalikes_do_not_match(email, website):
    result = _verify(email, website)

    assert result.contact_status == "Unverified"
    assert "email domain matches official website" not in result.notes


@pytest.mark.parametrize(
    "email",
    [
        "alex@@example.com",
        "alex@",
        "@example.com",
        "alex@example.com/path",
        "alex@example.com:443",
    ],
)
def test_malformed_email_domain_is_not_verified(email):
    result = _verify(email, "https://example.com")

    assert result.contact_status == "Unverified"
    assert "email domain matches official website" not in result.notes


@pytest.mark.parametrize(
    "website",
    [
        None,
        "",
        "not a URL",
        "https://",
        "https://example.com:invalid",
    ],
)
def test_invalid_or_missing_website_never_confirms_email_domain(website):
    result = _verify("alex@example.com", website)

    assert result.contact_status == "Unverified"
    assert "email domain matches official website" not in result.notes


def test_generic_channel_inquiry_remains_unverified_even_when_domain_matches():
    result = verify_host_and_contact(
        host_name="Alex Example",
        host_linkedin_url="https://www.linkedin.com/in/alex-example",
        company_name="Example Co",
        official_website="https://example.com",
        youtube_channel_url="https://www.youtube.com/@example",
        email="contact@example.com",
        email_category="channel_inquiry",
        contact_source_type="Official Website",
        host_confidence=95,
    )

    assert result.identity_status == "Verified"
    assert result.contact_status == "Unverified"



@pytest.mark.parametrize(
    "website",
    [
        "ftp://example.com",
        "javascript://example.com",
        "https://attacker@example.com",
        "https://user:password@example.com",
    ],
)
def test_non_web_or_userinfo_website_urls_cannot_verify_email(website):
    result = _verify("alex@example.com", website)

    assert result.contact_status == "Unverified"
    assert "email domain matches official website" not in result.notes
