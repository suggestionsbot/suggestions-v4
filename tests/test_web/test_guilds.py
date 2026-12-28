import datetime
import logging
from collections.abc import Mapping
import typing as t
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import hikari
import redis.asyncio as aioredis
import httpx
import pytest
from litestar import Litestar
from litestar.testing import AsyncTestClient

from bot import constants as bot_constants
from shared.tables import GuildConfigs
from shared.utils import configs
from tests.conftest import BaseGiven, BaseWhen
from tests.test_web.browser_forms import FormData, browser_forms, replace
from tests.test_web.test_guild_settings import form_for
from web import constants, guild_home
from web.controllers import guilds_controller
from web.controllers.guilds_controller import POPUPS

Given = BaseGiven()


@pytest.fixture(autouse=True)
def discord_channels(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The guild home asks Discord for channels; answer without the network."""
    fetch = AsyncMock(return_value={})
    monkeypatch.setattr(guild_home, "guild_channels", fetch)
    return fetch


@pytest.fixture(autouse=True)
def info_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Capture INFO and up, so tests can check what each action logged."""
    caplog.set_level(logging.INFO)
    return caplog


def save_outcomes(caplog: pytest.LogCaptureFixture) -> list[str]:
    """How each settings save ended, from its log line."""
    return [
        r.__dict__["settings.outcome"]
        for r in caplog.records
        if "settings.outcome" in r.__dict__
    ]


def logged(caplog: pytest.LogCaptureFixture, text: str, level: int) -> bool:
    return any(text in r.getMessage() and r.levelno == level for r in caplog.records)


@pytest.fixture(autouse=True)
def discord_roles(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The prefix role pickers list the guild's roles."""
    fetch = AsyncMock(return_value={111: guild_home.Role(111, "Mods")})
    monkeypatch.setattr(guild_home, "guild_roles", fetch)
    return fetch


class Then:
    data: dict[str, t.Any] = {}

    async def make_get_request(self, route: str) -> httpx.Response:
        resp = await self.data["test_client"].get(
            route,
            cookies={
                "id": self.data["session_cookie"],
            },
            follow_redirects=False,
        )
        return resp


@pytest.mark.parametrize(
    "route,expected_status,dashboard_admin,message",
    [
        ("/guilds", 200, False, "Expected all users to be able to view their guilds"),
        (
            "/guilds/12345/generate_invite",
            403,
            False,
            "Didnt expect users in the guild to be able to invite the bot",
        ),
        (
            "/guilds/12345",
            403,
            False,
            "Expected non guild members to be barred from guild viewing",
        ),
        (
            "/guilds/12345",
            200,
            True,
            "Expected dashboard admins to be able to view guild",
        ),
    ],
)
async def test_guild_access_as_non_guild_member(
    test_client: AsyncTestClient[Litestar],
    patch_saq,
    patch_discord_get,
    route: str,
    expected_status: int,
    dashboard_admin: bool,
    message: str,
    redis_client: aioredis.Redis,
):
    """Tests if non guild members can access items"""
    session_cookie = Given.user(
        "test@suggestions.gg", admin=dashboard_admin
    ).session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(12345, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile()
    when.user_discord_oauth.contains_guild(123)

    then = Then()
    then.data["test_client"] = test_client
    then.data["session_cookie"] = session_cookie
    resp = await then.make_get_request(route)
    assert resp.status_code == expected_status, message


@pytest.mark.parametrize(
    "route,expected_status,dashboard_admin,message",
    [
        ("/guilds", 200, False, "Expected all users to be able to view their guilds"),
        (
            "/guilds/12345/generate_invite",
            302,
            False,
            "Expected all users to be able to view their guilds to make invites",
        ),
        (
            "/guilds/12345",
            200,
            False,
            "Expected all users to be able to view their guild",
        ),
        (
            "/guilds/12345",
            200,
            True,
            "Expected dashboard admins to be able to view guild",
        ),
    ],
)
async def test_guild_access_as_guild_member(
    test_client: AsyncTestClient[Litestar],
    patch_saq,
    patch_discord_get,
    route: str,
    expected_status: int,
    dashboard_admin: bool,
    message: str,
    redis_client: aioredis.Redis,
):
    """Tests if non guild members can access items"""
    session_cookie = Given.user(
        "test@suggestions.gg", admin=dashboard_admin
    ).session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(12345, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile()
    when.user_discord_oauth.contains_guild(12345)

    then = Then()
    then.data["test_client"] = test_client
    then.data["session_cookie"] = session_cookie
    resp = await then.make_get_request(route)
    assert resp.status_code == expected_status, message


@pytest.mark.parametrize(
    "route,expected_status,dashboard_admin,message",
    [
        ("/guilds", 200, False, "Expected all users to be able to view their guilds"),
        (
            "/guilds/12345/generate_invite",
            302,
            False,
            "Expected all users to be able to view their guilds to make invites",
        ),
        (
            "/guilds/12345",
            200,
            False,
            "Expected all users to be able to view their guild",
        ),
        (
            "/guilds/12345",
            200,
            True,
            "Expected dashboard admins to be able to view guild",
        ),
    ],
)
async def test_guild_access_as_admin_guild_member(
    test_client: AsyncTestClient[Litestar],
    patch_saq,
    patch_discord_get,
    route: str,
    expected_status: int,
    dashboard_admin: bool,
    message: str,
    redis_client: aioredis.Redis,
):
    """Tests if non guild members can access items"""
    session_cookie = Given.user(
        "test@suggestions.gg", admin=dashboard_admin
    ).session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(12345, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile()
    when.user_discord_oauth.contains_guild(
        12345, permissions=int(hikari.Permissions.all_permissions())
    )

    then = Then()
    then.data["test_client"] = test_client
    then.data["session_cookie"] = session_cookie
    resp = await then.make_get_request(route)
    assert resp.status_code == expected_status, message


# --- Guild home and settings popups -------------------------------------------

GUILD_ID = 12345
MEMBER_PERMISSIONS = 1095564657024577  # neither Manage Server nor Administrator
MANAGER_PERMISSIONS = int(hikari.Permissions.MANAGE_GUILD)


def signed_in(
    redis_client: aioredis.Redis,
    patch_discord_get: AsyncMock,
    *,
    permissions: int,
    email: str,
) -> str:
    session_cookie = Given.user(email).session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(GUILD_ID, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile()
    when.user_discord_oauth.contains_guild(GUILD_ID, permissions=permissions)
    return session_cookie


async def post_settings(
    test_client: AsyncTestClient[Litestar],
    session_cookie: str,
    section: str,
    form: Mapping[str, str],
) -> httpx.Response:
    csrf = test_client.cookies.get("csrf_token")
    if csrf is None:  # one page load per client gets a token; reuse it after
        resp = await test_client.get("/")
        csrf = resp.cookies.get("csrf_token") or test_client.cookies["csrf_token"]

    return await test_client.post(
        f"/guilds/{GUILD_ID}/settings/{section}",
        data=form,
        cookies={"id": session_cookie, "csrf_token": csrf},
        headers={"x-csrftoken": csrf},
        follow_redirects=False,
    )


async def settings_form(section: str, **edits: object) -> FormData:
    """The real popup as the page renders it (version included), plus edits."""
    config = await configs.ensure_guild_config(GUILD_ID)
    return form_for(section, config, edits)


@pytest.mark.usefixtures("patch_saq")
async def test_member_sees_how_to_suggest_not_the_queue(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    discord_channels: AsyncMock,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MEMBER_PERMISSIONS,
        email="member@suggestions.gg",
    )
    resp = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    assert resp.status_code == 200  # noqa: PLR2004
    assert "<code>/suggest</code>" in resp.text
    assert "Waiting for you" not in resp.text
    assert 'id="settings-suggestions"' not in resp.text
    discord_channels.assert_not_awaited()


@pytest.mark.usefixtures("patch_saq")
async def test_manager_sees_queue_and_settings(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    resp = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    assert resp.status_code == 200  # noqa: PLR2004
    assert "Waiting for you" in resp.text
    for section in POPUPS:
        assert f'id="settings-{section}"' in resp.text


@pytest.mark.usefixtures("patch_saq")
async def test_discord_refusing_the_guild_list_shows_a_page_not_an_error(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
) -> None:
    """The membership guards need the user's guilds: Discord rate limits that."""
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    answer_otherwise = patch_discord_get.get

    async def rate_limited(url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("/users/@me/guilds"):
            return httpx.Response(429, json={"retry_after": 60})

        return await answer_otherwise(url, **kwargs)

    patch_discord_get.get = rate_limited
    resp = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    assert resp.status_code == 503  # noqa: PLR2004
    assert "Discord didn't respond" in resp.text


async def test_favicon_points_at_the_static_icon(
    test_client: AsyncTestClient[Litestar],
) -> None:
    resp = await test_client.get("/favicon.ico", follow_redirects=False)
    assert resp.status_code == 301  # noqa: PLR2004
    assert resp.headers["location"] == "/static/favicon.ico"
    assert (await test_client.get("/favicon.ico")).status_code == 200  # noqa: PLR2004


@pytest.mark.usefixtures("patch_saq")
async def test_guild_home_survives_discord_not_answering(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    discord_channels: AsyncMock,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    discord_channels.side_effect = aiohttp.ClientConnectionError()
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    resp = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    assert resp.status_code == 200  # noqa: PLR2004
    for section in POPUPS:
        assert f'id="settings-{section}"' in resp.text  # settings still open
    assert logged(info_logs, "Couldn't fetch channels and roles", logging.WARNING)


@pytest.mark.usefixtures("patch_saq")
async def test_check_again_refreshes_and_is_logged(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    discord_channels: AsyncMock,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    await test_client.get(f"/guilds/{GUILD_ID}?refresh=true", cookies={"id": cookie})
    assert discord_channels.await_args is not None
    assert discord_channels.await_args.kwargs == {"refresh": True}
    assert logged(info_logs, f"re-checked guild {GUILD_ID}", logging.INFO)


@pytest.mark.usefixtures("patch_saq")
async def test_saving_needs_manage_server(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MEMBER_PERMISSIONS,
        email="member@suggestions.gg",
    )
    form = await settings_form("suggestions", threads_for_suggestions=None)
    resp = await post_settings(test_client, cookie, "suggestions", form)
    assert resp.status_code == 403  # noqa: PLR2004
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.threads_for_suggestions is True
    assert logged(info_logs, "no Manage Server", logging.INFO)
    assert save_outcomes(info_logs) == []  # turned away before the save ran


@pytest.mark.usefixtures("patch_saq")
async def test_manager_saves_settings_and_it_is_logged(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("suggestions", threads_for_suggestions=None)
    resp = await post_settings(test_client, cookie, "suggestions", form)

    assert resp.status_code == 303  # noqa: PLR2004
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.threads_for_suggestions is False
    (record,) = [
        r for r in caplog.records if "changed suggestions settings" in r.getMessage()
    ]
    assert "threads_for_suggestions" in record.getMessage()
    assert record.__dict__["guild.id"] == GUILD_ID
    assert record.__dict__["settings.changes"] == "threads_for_suggestions=False"
    assert save_outcomes(caplog) == ["saved"]


@pytest.mark.usefixtures("patch_saq")
async def test_stale_form_is_refused(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("suggestions", threads_for_suggestions=None)
    loaded_at = datetime.datetime.fromisoformat(str(form.get("version")))
    replace(form, "version", (loaded_at - datetime.timedelta(seconds=1)).isoformat())

    resp = await post_settings(test_client, cookie, "suggestions", form)
    assert resp.status_code == 303  # noqa: PLR2004
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.threads_for_suggestions is True
    assert save_outcomes(info_logs) == ["stale"]


@pytest.mark.usefixtures("patch_saq")
@pytest.mark.parametrize("guild_id", ["-1", "%2B1", "1_0", "%D9%A1%D9%A2"])
@pytest.mark.parametrize(
    "page",
    [
        "/guilds/{}",
        "/guilds/{}/generate_invite",
        "/guilds/{}/suggestions/abc",
        "/guilds/{}/queued-suggestions/abc",
    ],
)
async def test_guild_ids_that_are_not_plain_digits_are_not_found(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    page: str,
    guild_id: str,
) -> None:
    """The {guild_id:int} routes match these (int() reads "١٢" as 12): refuse them."""
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    resp = await test_client.get(
        page.format(guild_id), cookies={"id": cookie}, follow_redirects=False
    )
    assert resp.status_code == 404  # noqa: PLR2004


@pytest.mark.usefixtures("patch_saq")
async def test_unknown_section_is_not_found(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
) -> None:
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    resp = await post_settings(test_client, cookie, "nope", {})
    assert resp.status_code == 404  # noqa: PLR2004


@pytest.mark.usefixtures("patch_saq")
async def test_premium_settings_need_premium(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=False))
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("premium", cooldown_amount="3")
    await post_settings(test_client, cookie, "premium", form)
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.cooldown_amount is None
    assert save_outcomes(info_logs) == ["premium_locked"]


@pytest.mark.usefixtures("patch_saq")
async def test_vote_emojis_are_checked_and_stored_like_the_bot_does(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    validate = AsyncMock(return_value=hikari.UnicodeEmoji.parse("👍"))
    monkeypatch.setattr(guilds_controller.emojis, "validate_emoji", validate)

    class Acquire:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        guilds_controller.constants,
        "DISCORD_REST_CLIENT",
        SimpleNamespace(acquire=lambda *_: Acquire()),
    )
    config = await configs.ensure_guild_config(GUILD_ID)
    config.suggestions_channel_id = 1
    await config.save()

    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("premium", up_vote_emoji=":thumbsup:")
    resp = await post_settings(test_client, cookie, "premium", form)

    assert resp.status_code == 303  # noqa: PLR2004
    assert validate.await_args is not None
    assert validate.await_args.args[1:] == (1, ":thumbsup:")
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.up_vote_emoji == "👍"


@pytest.mark.usefixtures("patch_saq")
async def test_vote_emojis_when_discord_is_down(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    validate = AsyncMock(side_effect=aiohttp.ClientConnectionError())
    monkeypatch.setattr(guilds_controller.emojis, "validate_emoji", validate)

    class Acquire:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        guilds_controller.constants,
        "DISCORD_REST_CLIENT",
        SimpleNamespace(acquire=lambda *_: Acquire()),
    )
    config = await configs.ensure_guild_config(GUILD_ID)
    config.suggestions_channel_id = 1
    await config.save()
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("premium", up_vote_emoji=":thumbsup:")
    await post_settings(test_client, cookie, "premium", form)

    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.up_vote_emoji is None
    (refusal,) = [r for r in info_logs.records if "settings.error" in r.__dict__]
    assert (
        refusal.__dict__["settings.error"]
        == "Discord didn't respond. Try again in a minute."
    )
    assert logged(info_logs, "Couldn't check vote emojis", logging.WARNING)


@pytest.mark.usefixtures("patch_saq")
async def test_every_popup_saves_back_unchanged_from_the_real_page(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    discord_channels: AsyncMock,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    """Open the page, submit each popup untouched: nothing may change."""
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    discord_channels.return_value = {
        1: guild_home.Channel(1, "suggestions", guild_home.POSTING),
        2: guild_home.Channel(2, "logs", guild_home.POSTING),
    }
    config = await configs.ensure_guild_config(GUILD_ID)
    config.suggestions_channel_id = 1
    config.log_channel_id = 999  # deleted since
    config.primary_language_raw = "xx-old"
    await config.save()
    config.premium.suggestions_prefix = "New <idea> & more!\n\n<@&111> <@&999>"
    config.premium.queued_suggestions_prefix = "Line one\nLine two"
    config.premium.cooldown_amount = 5000
    await config.premium.save()

    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    page = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    forms = browser_forms(page.text)
    for section in POPUPS:
        (form,) = [f for action, f in forms.items() if action.endswith(f"/{section}")]
        replace(form, "_csrf_token")  # post_settings sends the CSRF header itself
        await post_settings(test_client, cookie, section, form)
    assert save_outcomes(info_logs) == ["unchanged"] * len(POPUPS)


@pytest.mark.usefixtures("patch_saq")
@pytest.mark.parametrize(
    ("first", "then", "reset"),
    [
        (
            "3",
            "5",
            False,
        ),  # changing the cooldown keeps members' progress, as the bot does
        ("3", "", True),  # removing it resets them, as the bot does
    ],
)
async def test_cooldowns_reset_only_when_removed(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    then: str,
    reset: bool,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    await post_settings(
        test_client,
        cookie,
        "premium",
        await settings_form("premium", cooldown_amount=first),
    )
    key = f"premium:custom_cooldown:{GUILD_ID}"
    await redis_client.set(key, b"members' cooldown state")

    await post_settings(
        test_client,
        cookie,
        "premium",
        await settings_form("premium", cooldown_amount=then),
    )
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.cooldown_amount == (int(then) if then else None)
    assert (await redis_client.get(key) is None) is reset
    assert logged(info_logs, "Reset members' Suggestion cooldowns", logging.INFO) is reset


@pytest.mark.usefixtures("patch_saq")
async def test_premium_saves_while_discord_is_down(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    discord_roles: AsyncMock,
    info_logs: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    discord_roles.side_effect = aiohttp.ClientConnectionError()
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form("premium", cooldown_amount="4")
    await post_settings(test_client, cookie, "premium", form)
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.cooldown_amount == 4  # noqa: PLR2004
    assert save_outcomes(info_logs) == ["saved"]
    assert logged(info_logs, "Couldn't fetch channels or roles", logging.WARNING)


@pytest.mark.usefixtures("patch_saq")
async def test_prefix_roles_are_picked_like_channels(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GuildConfigs, "premium_is_enabled", AsyncMock(return_value=True))
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    form = await settings_form(
        "premium", suggestions_prefix="New idea!", suggestions_prefix_roles=["111"]
    )
    resp = await post_settings(test_client, cookie, "premium", form)
    assert resp.status_code == 303  # noqa: PLR2004
    config = await configs.ensure_guild_config(GUILD_ID)
    assert config.premium.suggestions_prefix == "New idea!\n\n<@&111>"  # the bot's format

    resp = await test_client.get(f"/guilds/{GUILD_ID}", cookies={"id": cookie})
    (premium,) = [
        f for a, f in browser_forms(resp.text).items() if a.endswith("/premium")
    ]
    assert premium.getall("suggestions_prefix_roles") == ["111"]  # Mods, ticked
    assert premium.get("suggestions_prefix") == "New idea!"
    assert 'class="role-select' in resp.text  # the list box, not a <select multiple>


@pytest.mark.usefixtures("patch_saq")
async def test_guilds_page_shows_all_or_only_shared_guilds(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
) -> None:
    """ "Shared Guilds" only lists the user's guilds that the bot is in too."""
    without_bot = 67890
    cookie = Given.user("member@suggestions.gg").session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(GUILD_ID, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile()
    when.user_discord_oauth.contains_guild(GUILD_ID, permissions=MEMBER_PERMISSIONS)
    when.user_discord_oauth.contains_guild(without_bot, permissions=MEMBER_PERMISSIONS)

    every = await test_client.get("/guilds", cookies={"id": cookie})
    assert every.status_code == 200  # noqa: PLR2004
    assert f'href="/guilds/{GUILD_ID}"' in every.text
    assert f'href="/guilds/{without_bot}"' in every.text
    assert 'href="?guilds=all" aria-current="true">All Guilds' in every.text

    shared = await test_client.get("/guilds?guilds=shared", cookies={"id": cookie})
    assert shared.status_code == 200  # noqa: PLR2004
    assert f'href="/guilds/{GUILD_ID}"' in shared.text
    assert f'href="/guilds/{without_bot}"' not in shared.text
    assert 'href="?guilds=shared" aria-current="true">Shared Guilds' in shared.text

    unknown = await test_client.get("/guilds?guilds=everything", cookies={"id": cookie})
    assert unknown.status_code == 400  # noqa: PLR2004


@pytest.mark.usefixtures("patch_saq")
@pytest.mark.parametrize("is_custom_bot", [True, False])
async def test_invite_is_for_the_bot_this_dashboard_belongs_to(
    test_client: AsyncTestClient[Litestar],
    patch_discord_get: AsyncMock,
    redis_client: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_custom_bot: bool,
) -> None:
    monkeypatch.setattr(guilds_controller, "IS_CUSTOM_BOT", is_custom_bot)
    monkeypatch.setattr(guilds_controller.DISCORD_OAUTH, "client_id", "4242")
    cookie = signed_in(
        redis_client,
        patch_discord_get,
        permissions=MANAGER_PERMISSIONS,
        email="manager@suggestions.gg",
    )
    resp = await test_client.get(
        f"/guilds/{GUILD_ID}/generate_invite",
        cookies={"id": cookie},
        follow_redirects=False,
    )
    assert resp.status_code == 302  # noqa: PLR2004
    invite = httpx.URL(resp.headers["location"])
    assert invite.host == "discord.com"
    assert invite.params["client_id"] == (
        "4242" if is_custom_bot else str(constants.BOT_USER_ID)
    )
    assert invite.params["guild_id"] == str(GUILD_ID)
    assert invite.params["scope"] == "bot applications.commands"


@pytest.mark.usefixtures("patch_saq")
@pytest.mark.parametrize("is_custom_bot", [True, False])
async def test_home_page_only_invites_the_main_bot_on_its_own_dashboard(
    test_client: AsyncTestClient[Litestar],
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_custom_bot: bool,
) -> None:
    monkeypatch.setattr(bot_constants, "IS_CUSTOM_BOT", is_custom_bot)
    resp = await test_client.get("/")
    assert resp.status_code == 200  # noqa: PLR2004
    assert ("Invite" in resp.text) is not is_custom_bot
