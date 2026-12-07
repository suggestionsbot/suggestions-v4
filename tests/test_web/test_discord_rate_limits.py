from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx_oauth.exceptions import GetProfileError

from web.controllers import oauth_controller

GUILDS = [{"id": "1", "name": "Guild"}]


def discord_answer(status: int, body: object) -> Mock:
    response = Mock(status_code=status)
    response.json.return_value = body
    return response


def not_json(status: int) -> Mock:
    """As Cloudflare's own 429 page is."""
    response = Mock(status_code=status)
    response.json.side_effect = ValueError("not JSON")
    return response


def rate_limited(retry_after: float) -> Mock:
    return discord_answer(
        429, {"message": "You are being rate limited.", "retry_after": retry_after}
    )


@pytest.fixture
def sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Records waits instead of waiting (patching only this module's asyncio)."""
    waits = AsyncMock()
    monkeypatch.setattr(oauth_controller, "asyncio", SimpleNamespace(sleep=waits))
    return waits


@pytest.mark.usefixtures("redis_client")
async def test_a_brief_rate_limit_is_waited_out(
    patch_discord_get: AsyncMock, sleep: AsyncMock
) -> None:
    patch_discord_get.get.side_effect = [rate_limited(0.4), discord_answer(200, GUILDS)]
    guilds = await oauth_controller.DISCORD_OAUTH.get_user_guilds("token", user_id=1)
    assert guilds == GUILDS
    sleep.assert_awaited_once_with(0.4)


@pytest.mark.usefixtures("redis_client")
@pytest.mark.parametrize(
    ("answers", "waits"),
    [
        pytest.param(
            [rate_limited(0.4), rate_limited(0.4)], 1, id="still limited after one wait"
        ),
        pytest.param([rate_limited(60)], 0, id="too long to wait"),
        pytest.param([rate_limited(-1)], 0, id="nonsense wait"),
        pytest.param([not_json(429)], 0, id="not Discord's JSON"),
        pytest.param(
            [discord_answer(401, {"message": "401: Unauthorized"})], 0, id="not a limit"
        ),
    ],
)
async def test_other_refusals_are_raised(
    patch_discord_get: AsyncMock,
    sleep: AsyncMock,
    answers: list[Mock],
    waits: int,
) -> None:
    """The exception handler turns these into the "Discord didn't respond" page."""
    patch_discord_get.get.side_effect = answers
    with pytest.raises(GetProfileError):
        await oauth_controller.DISCORD_OAUTH.get_user_guilds("token", user_id=1)

    assert sleep.await_count == waits
    assert patch_discord_get.get.await_count == len(answers)
