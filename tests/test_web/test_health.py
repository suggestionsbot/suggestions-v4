from unittest.mock import AsyncMock, Mock

import pytest

from bot.constants import VERSION
from shared.saq.worker import SAQ_QUEUE
from shared.utils.redis import record_cluster_heartbeat
from web import endpoints

ERROR = OSError("secret-host")


@pytest.fixture
async def healthy(monkeypatch, redis_client) -> None:
    """Everything is up, with two clusters."""
    redis_client.ping = AsyncMock(return_value=True)
    monkeypatch.setattr(SAQ_QUEUE, "info", AsyncMock(return_value={"workers": {"a": {}}}))
    await record_cluster_heartbeat(1, 2)
    await record_cluster_heartbeat(2, 2)


async def test_everything_up(healthy, test_client) -> None:
    resp = await test_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "postgres": "ok",
        "redis": "ok",
        "saq": "ok",
        "bot": "ok",
        "version": VERSION,
    }


async def test_postgres_down(healthy, monkeypatch, test_client) -> None:
    monkeypatch.setattr(endpoints, "Users", Mock(raw=AsyncMock(side_effect=ERROR)))
    resp = await test_client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"
    assert resp.json()["postgres"] == "down"
    assert "secret-host" not in resp.text


async def test_saq_down(healthy, monkeypatch, test_client) -> None:
    monkeypatch.setattr(SAQ_QUEUE, "info", AsyncMock(return_value={"workers": {}}))
    resp = await test_client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["saq"] == "down"


async def test_one_cluster_down(healthy, redis_client, test_client) -> None:
    await redis_client.delete("bot:heartbeat:cluster:2")
    resp = await test_client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["bot"] == "down"


async def test_redis_down(healthy, monkeypatch, redis_client, test_client) -> None:
    for method in ("ping", "get"):
        monkeypatch.setattr(redis_client, method, AsyncMock(side_effect=ERROR))

    monkeypatch.setattr(SAQ_QUEUE, "info", AsyncMock(side_effect=ERROR))
    resp = await test_client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {
        "status": "degraded",
        "postgres": "ok",
        "redis": "down",
        "saq": "unknown",
        "bot": "unknown",
        "version": VERSION,
    }


async def test_the_oldest_version_is_given(healthy, redis_client, test_client) -> None:
    """The bot hasn't been updated yet, though the dashboard has."""
    await redis_client.set("bot:heartbeat:cluster:2", "4.0")
    resp = await test_client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["version"] == "4.0"
