from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from tests.conftest import BaseGiven, BaseWhen
from web.controllers import AuthController, oauth_controller
from web.tables import OAuthEntry, Users

if TYPE_CHECKING:
    from httpx import Response
    from litestar import Litestar
    from litestar.testing import AsyncTestClient

DISCORD_ID = 1234
EMAIL = "member@suggestions.gg"


async def sign_in_with_unverified_email(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> Response:
    monkeypatch.setattr(
        oauth_controller.DISCORD_OAUTH,
        "get_access_token",
        AsyncMock(return_value={"access_token": "new", "refresh_token": "new"}),
    )
    when = BaseWhen().has_profile(DISCORD_ID, email="new@suggestions.gg")
    when.data["users/@me"]["verified"] = False
    when.patches_discord_get_requests(patch_discord_get)
    test_client.cookies.set("discord_state", "state")
    return await test_client.get(
        "/auth/oauth/discord/authorize?code=code&state=state", follow_redirects=False
    )


@pytest.mark.parametrize("has_unlinked_entry", [False, True])
async def test_without_an_account_they_are_told_to_verify_their_email(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    has_unlinked_entry: bool,
) -> None:
    if has_unlinked_entry:
        await OAuthEntry(
            provider="discord", oauth_id=DISCORD_ID, oauth_email=EMAIL
        ).save()

    response = await sign_in_with_unverified_email(
        test_client, patch_discord_get, monkeypatch
    )
    page = await test_client.get(response.headers["location"])
    assert "needs a verified email address" in page.text
    assert await Users.count() == 0


async def test_existing_user_signs_in_and_keeps_their_email(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    BaseGiven().user(EMAIL)
    await OAuthEntry.update({OAuthEntry.oauth_id: DISCORD_ID}, force=True)
    response = await sign_in_with_unverified_email(
        test_client, patch_discord_get, monkeypatch
    )
    assert AuthController.cookie_name in response.cookies
    assert await OAuthEntry.exists().where(OAuthEntry.oauth_email == EMAIL)
