"""Regression tests for evidence confidence and spreadsheet export safety."""

import pytest

from app.services.export_service import sanitize_spreadsheet_cell
from app.services.identity_verifier import verify_host_and_contact


@pytest.mark.parametrize(
    "value",
    [
        " =1+1",
        "\t=HYPERLINK(\"https://example.invalid\")",
        "\n@SUM(1,1)",
        "\u00a0+cmd|' /C calc'!A0",
    ],
)
def test_spreadsheet_formula_markers_after_whitespace_are_neutralized(value):
    assert sanitize_spreadsheet_cell(value) == "'" + value


def test_spreadsheet_sanitization_preserves_safe_text_and_numeric_values():
    assert sanitize_spreadsheet_cell("  ordinary research note") == "  ordinary research note"
    assert sanitize_spreadsheet_cell(-42) == -42
    assert sanitize_spreadsheet_cell(12.5) == 12.5
    assert sanitize_spreadsheet_cell(None) == ""


def _verified_identity_summary(**overrides):
    details = {
        "host_name": "Alex Example",
        "host_linkedin_url": "https://www.linkedin.com/in/alex-example",
        "company_name": "Example Co",
        "official_website": "https://example.com",
        "youtube_channel_url": "https://www.youtube.com/@example",
        "email": "alex@example.com",
        "email_category": "host_direct_business",
        "contact_source_type": "Official Website",
        "host_confidence": 95,
    }
    details.update(overrides)
    return verify_host_and_contact(**details)


def test_missing_email_never_becomes_a_verified_contact():
    result = _verified_identity_summary(email=None, email_category="unknown", contact_source_type=None)

    assert result.identity_status == "Verified"
    assert result.contact_status == "Unverified"


def test_generic_channel_inquiry_stays_unverified_even_on_matching_domain():
    result = _verified_identity_summary(
        email="info@example.com",
        email_category="channel_inquiry",
        contact_source_type="YouTube About",
    )

    assert result.identity_status == "Verified"
    assert result.contact_status == "Unverified"


def test_email_from_a_different_domain_is_not_verified_as_host_direct():
    result = _verified_identity_summary(
        email="alex@third-party.example",
        email_category="host_direct_business",
        contact_source_type="Official Website",
    )

    assert result.identity_status == "Verified"
    assert result.contact_status == "Unverified"
