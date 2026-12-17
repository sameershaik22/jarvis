"""Health endpoint contract tests."""

import pytest


@pytest.mark.asyncio
async def test_health_endpoint_returns_status_and_database_health(async_client):
    response = await async_client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert "database" in payload
