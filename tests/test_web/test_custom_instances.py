# ruff: noqa: ANN001, ANN003, ARG001, PLR2004, S105
"""Configuring, deploying and taking down custom instances."""

import asyncio
import base64
import inspect
import re
from collections.abc import Callable, Mapping
from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import hikari
import httpx
import pytest
import stripe
from httpx_oauth.exceptions import GetProfileError
from nacl.public import PrivateKey, SealedBox
from redis.exceptions import RedisError

from bot.constants import VERSION
from shared.saq.custom_instances import check_custom_instance_health
from shared.utils import ntfy
from shared.utils.ntfy import notify_ethan_of_something as send_real_notification
from shared.utils.versions import parse_version
from tests.conftest import BaseGiven
from web import constants, custom_instances
from web.custom_instances import (
    FAILURES_BEFORE_ALERT,
    InstanceHealth,
    InvalidValueError,
    check_and_alert,
    fetch_health,
    get_cached_health,
    is_reserved_subdomain,
    validate_subdomain,
)
from web.controllers.oauth_controller import DISCORD_OAUTH
from web.tables import CustomInstances, InstanceStatus, OAuthEntry, Users
from web.util import payments
from web.util.table_mixins import utc_now

Given = BaseGiven()
PRIVATE_KEY = PrivateKey.generate()
BASE_URL = "/stripe/custom_instances"
BOT_TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GabcDE." + "a" * 38
CLIENT_SECRET = "s3cret-" + "b" * 25
CLIENT_ID = "123456789012345678"
# Discord gives a bot the same ID as its application
BOT_ID = int(CLIENT_ID)
ALL_OK = dict.fromkeys(("postgres", "redis", "saq", "bot"), "ok")
VALID_FORM = {
    "dashboard_subdomain": "my-community",
    "bot_token": BOT_TOKEN,
    "oauth_client_id": CLIENT_ID,
    "oauth_client_secret": CLIENT_SECRET,
}


@pytest.fixture(autouse=True)
def configured(monkeypatch, redis_client, discord_rest) -> None:
    """Encryption is set up, and Discord knows every token as the same bot."""
    monkeypatch.setattr(
        constants, "CUSTOM_INSTANCE_PUBLIC_KEY", bytes(PRIVATE_KEY.public_key).hex()
    )
    discord_rest.fetch_my_user.return_value = Mock(
        id=hikari.Snowflake(BOT_ID), username="Community Bot"
    )
    discord_rest.create_dm_channel.return_value = Mock(id=hikari.Snowflake(777))
    set_problems(monkeypatch, [])


@pytest.fixture(autouse=True)
def users_guilds(monkeypatch) -> AsyncMock:
    """Everyone manages guilds 1 and 2, and is only a member of 3."""
    guilds = AsyncMock(
        return_value=[
            {"id": "1", "name": "First", "owner": True, "permissions": "0"},
            {"id": "2", "name": "No bot here", "owner": True, "permissions": "0"},
            {"id": "3", "name": "Just a member", "owner": False, "permissions": "0"},
        ]
    )
    monkeypatch.setattr(DISCORD_OAUTH, "get_user_guilds", guilds)
    monkeypatch.setattr(DISCORD_OAUTH, "guilds_with_bot", AsyncMock(return_value={1, 3}))
    return guilds


@pytest.fixture
def notify(monkeypatch) -> AsyncMock:
    notify = AsyncMock()
    monkeypatch.setattr(ntfy, "notify_ethan_of_something", notify)
    return notify


def set_problems(
    monkeypatch, problems: list[str], *, version: str | None = VERSION
) -> AsyncMock:
    fetch = AsyncMock(return_value=InstanceHealth(problems, version=version))
    monkeypatch.setattr(custom_instances, "fetch_health", fetch)
    return fetch


async def get_health(instance: CustomInstances) -> InstanceHealth | None:
    return (await get_cached_health([instance]))[instance.id]


async def make_instance(user: Users, **columns) -> CustomInstances:
    values = {
        "subscription_id": "sub",
        "subscription_item_id": "item",
        "expires_at": utc_now() + timedelta(days=30),
        **columns,
    }
    instance = CustomInstances(user=user, **values)
    await instance.save()
    return instance


async def make_submitted(user: Users, **columns) -> CustomInstances:
    values = {
        "bot_token": "encrypted-token",
        "oauth_client_id": "encrypted-id",
        "oauth_client_secret": "encrypted-secret",
        "bot_name": "Community Bot",
        "bot_id": BOT_ID,
        "submitted_at": utc_now(),
        "has_been_submitted": True,
        "has_saved_subdomain": True,
        **columns,
    }
    return await make_instance(user, **values)


async def make_running(user: Users, **columns) -> CustomInstances:
    values = {
        "deployed_at": utc_now(),
        "dashboard_subdomain": "my-community",
        "deployed_subdomain": "my-community",
        **columns,
    }
    return await make_submitted(user, **values)


async def reload(instance: CustomInstances) -> CustomInstances:
    row = await CustomInstances.objects().get(CustomInstances.id == instance.id)
    assert row is not None
    return row


async def open_page(client, session: str, path: str = "") -> httpx.Response:
    return await client.get(
        BASE_URL + path, cookies={"id": session}, follow_redirects=False
    )


async def send_form(
    client, session: str, path: str, form: Mapping[str, str] | None = None
) -> httpx.Response:
    token = client.cookies.get("csrf_token")
    if token is None:
        page = await client.get("/")
        token = page.cookies.get("csrf_token") or client.cookies["csrf_token"]

    return await client.post(
        BASE_URL + path,
        data=dict(form or {}),
        cookies={"id": session, "csrf_token": token},
        headers={"x-csrftoken": token},
        follow_redirects=False,
    )


async def snapshot(instance: CustomInstances) -> dict:
    (row,) = await CustomInstances.select().where(CustomInstances.id == instance.id)
    return row


def decrypt(value: str | None) -> str:
    assert value is not None
    return SealedBox(PRIVATE_KEY).decrypt(base64.b64decode(value)).decode()


@pytest.mark.parametrize(
    "subdomain",
    [
        "www",
        "docs",
        "dashboard",
        "cdn",
        "d0cs",
        "do-cs",
        "docs2",
        "dashb0ard",
        "dash-board",
        "dashbord",
        "dashbaord",
        "dashboards",
        "dashboard-1",
        "adrnin",
        "suggestlons",
        "support",
        "suggestions-login",
        "admin-dashboard",
        "suggestionsbot",
        "sugestionsbot",
        "officialsuggestions",
        "mydashboard",
        "my-dashboard",
        "discordbot",
        "checkout",
        "ns1",
    ],
)
def test_reserved_subdomains(subdomain: str) -> None:
    assert is_reserved_subdomain(subdomain)


@pytest.mark.parametrize(
    "subdomain",
    [
        "my-community",
        "acme",
        "acme-suggestions",
        "helm",
        "filling",
        "staying",
        "dashxxard",
        "dashdraob",
        "discard",
        "my-bot-farm",
        "suggestions-r-us",
        "x1y2z-a3b4c",
    ],
)
def test_allowed_subdomains(subdomain: str) -> None:
    assert validate_subdomain(subdomain) == subdomain


@pytest.mark.parametrize(
    "subdomain", ["ab", "a" * 33, "-abc", "abc-", "a--b", "a.b", "a b", "ünder", "a/b"]
)
def test_malformed_subdomains(subdomain: str) -> None:
    with pytest.raises(InvalidValueError):
        validate_subdomain(subdomain)


async def test_the_default_address() -> None:
    owner = Given.user("owner@suggestions.gg").object
    first, second = await make_instance(owner), await make_instance(owner)
    for instance in (first, second):
        assert re.fullmatch(r"[a-z0-9]{5}-dashboard", instance.dashboard_subdomain)
        assert validate_subdomain(instance.dashboard_subdomain)

    assert first.dashboard_subdomain != second.dashboard_subdomain


@pytest.mark.parametrize(
    ("columns", "path", "form"),
    [
        ({"submitted_at": None}, "", {"dashboard_subdomain": "somewhere-new"}),
        ({"submitted_at": None}, "/guilds", {"guilds": "1"}),
        ({"submitted_at": None}, "/submit", {}),
        ({}, "admin/deployed", {}),
        ({}, "admin/reopen", {}),
        ({"deployed_subdomain": "old", "expires_at": utc_now()}, "admin/taken_down", {}),
        ({"ended_at": utc_now()}, "admin/remove", {}),
    ],
)
async def test_actions_only_touch_their_own_instance(
    test_client, columns: dict, path: str, form: dict[str, str]
) -> None:
    given = Given.user("owner@suggestions.gg", admin=True)
    columns = {"submitted_at": utc_now(), **columns}
    target = await make_submitted(given.object, **columns)
    # The same in every way, so only its ID can keep it safe
    bystander = await make_submitted(given.object, **columns)
    before, others_before = await snapshot(target), await snapshot(bystander)

    path = (
        f"/admin/{target.public_id}/{path.removeprefix('admin/')}"
        if path.startswith("admin/")
        else f"/{target.public_id}{path}"
    )
    await send_form(test_client, given.session_cookie, path, form)

    rows = await CustomInstances.select().where(CustomInstances.id == target.id)
    assert rows != [before], "The action did nothing"
    assert await snapshot(bystander) == others_before


async def test_saving_everything(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    resp = await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert resp.status_code == 302

    saved = await reload(instance)
    assert saved.dashboard_subdomain == "my-community"
    assert decrypt(saved.bot_token) == BOT_TOKEN
    assert decrypt(saved.oauth_client_id) == CLIENT_ID
    assert decrypt(saved.oauth_client_secret) == CLIENT_SECRET
    assert (saved.bot_id, saved.bot_name) == (BOT_ID, "Community Bot")
    # Saving isn't submitting
    assert saved.status is InstanceStatus.NEEDS_CONFIGURATION


async def test_the_client_id_has_to_be_the_bots_own(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)
    path = f"/{instance.public_id}"
    form = {**VALID_FORM, "oauth_client_id": str(BOT_ID + 1)}
    resp = await send_form(test_client, given.session_cookie, path, form)
    assert "for a different application to your bot" in resp.text
    assert (await reload(instance)).missing_fields == ["oauth_client_id"]

    # Only checked against a token sent with it
    form = {"oauth_client_id": str(BOT_ID + 1)}
    await send_form(test_client, given.session_cookie, path, form)
    assert (await reload(instance)).missing_fields == []


async def test_valid_values_are_kept_when_another_is_wrong(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    resp = await send_form(
        test_client,
        given.session_cookie,
        f"/{instance.public_id}",
        {**VALID_FORM, "dashboard_subdomain": "d0cs", "oauth_client_id": "nope"},
    )
    assert resp.status_code == 400
    assert "That address is reserved" in resp.text
    assert "Everything else has been saved" in resp.text
    # Kept so they can fix it, rather than starting over
    assert 'value="d0cs"' in resp.text
    assert BOT_TOKEN not in resp.text
    assert CLIENT_SECRET not in resp.text

    saved = await reload(instance)
    assert saved.missing_fields == ["oauth_client_id"]
    assert saved.dashboard_subdomain == instance.dashboard_subdomain


async def test_blank_fields_keep_the_saved_value(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(given.object, submitted_at=None)

    await send_form(
        test_client,
        given.session_cookie,
        f"/{instance.public_id}",
        {"dashboard_subdomain": "my-community", "bot_token": "", "oauth_client_id": " "},
    )
    saved = await reload(instance)
    assert saved.dashboard_subdomain == "my-community"
    assert saved.bot_token == "encrypted-token"
    assert saved.oauth_client_id == "encrypted-id"


async def test_saving_says_what_happened(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    session = given.session_cookie
    instance = await make_instance(given.object)
    path = f"/{instance.public_id}"

    for form, message in (
        ({"dashboard_subdomain": instance.dashboard_subdomain}, "Address saved"),
        ({"dashboard_subdomain": instance.dashboard_subdomain}, "nothing new to save"),
        ({"dashboard_subdomain": "somewhere-new"}, "Address saved"),
        ({"oauth_client_id": CLIENT_ID}, "saved those details"),
    ):
        await send_form(test_client, session, path, form)
        resp = await open_page(test_client, session, path)
        assert message in resp.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bot_token", "not-a-token"),
        ("oauth_client_id", "12345"),
        ("oauth_client_secret", CLIENT_ID),
        ("oauth_client_secret", "too-short"),
    ],
)
async def test_mistaken_pastes_are_refused(
    test_client, discord_rest, field: str, value: str
) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)
    resp = await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", {field: value}
    )
    assert resp.status_code == 400
    assert field in (await reload(instance)).missing_fields
    discord_rest.fetch_my_user.assert_not_awaited()


async def test_a_bot_can_be_used_again_when_its_free(test_client) -> None:
    other = Given.user("other@suggestions.gg").object
    await make_submitted(other, bot_id=BOT_ID, ended_at=utc_now())
    await make_submitted(other, bot_id=444)
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    # The second time is the owner replacing their own token
    for _ in range(2):
        resp = await send_form(
            test_client,
            given.session_cookie,
            f"/{instance.public_id}",
            {"bot_token": BOT_TOKEN},
        )
        assert resp.status_code == 302

    assert (await reload(instance)).bot_id == BOT_ID


async def test_a_token_discord_refuses(test_client, discord_rest) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)
    discord_rest.fetch_my_user.side_effect = hikari.UnauthorizedError(
        url="", headers={}, raw_body=b"", message="test"
    )

    resp = await send_form(
        test_client,
        given.session_cookie,
        f"/{instance.public_id}",
        {"bot_token": BOT_TOKEN},
    )
    assert resp.status_code == 400
    assert (await reload(instance)).bot_token is None


async def test_taken_values_are_refused(test_client) -> None:
    other = Given.user("other@suggestions.gg").object
    await make_submitted(other, dashboard_subdomain="my-community")
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    resp = await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert resp.status_code == 400
    assert "already taken" in resp.text
    assert "already used by another custom instance" in resp.text


async def test_submitting_from_another_tab_wins(test_client, discord_rest) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(given.object, submitted_at=None)

    async def submit_meanwhile() -> Mock:
        await CustomInstances.update({CustomInstances.submitted_at: utc_now()}).where(
            CustomInstances.id == instance.id
        )
        return Mock(id=hikari.Snowflake(BOT_ID), username="Another Bot")

    discord_rest.fetch_my_user.side_effect = submit_meanwhile
    resp = await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert resp.status_code == 302
    saved = await reload(instance)
    assert saved.status is InstanceStatus.SETTING_UP
    assert saved.bot_token == "encrypted-token"


async def test_unpaid_instances_cant_be_configured(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object, expires_at=utc_now())

    resp = await open_page(test_client, given.session_cookie)
    assert "only just" in resp.text
    lapsed = await make_submitted(given.object, submitted_at=None, expires_at=utc_now())
    resp = await open_page(test_client, given.session_cookie, f"/{lapsed.public_id}")
    assert "only just" not in resp.text
    await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert (await reload(instance)).bot_token is None


async def test_the_redirect_waits_for_the_address(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    session = given.session_cookie
    instance = await make_submitted(
        given.object, submitted_at=None, has_saved_subdomain=False
    )
    path = f"/{instance.public_id}"

    resp = await open_page(test_client, session, path)
    assert "/auth/oauth/discord/authorize" not in resp.text
    assert "Once you have saved your dashboard address" in resp.text
    await send_form(test_client, session, f"{path}/submit")
    assert (await reload(instance)).submitted_at is None

    # Keeping the one we made up still counts as choosing it
    form = {"dashboard_subdomain": instance.dashboard_subdomain}
    await send_form(test_client, session, path, form)
    resp = await open_page(test_client, session, path)
    assert instance.oauth_callback_url in resp.text
    assert "Once you have saved your dashboard address" not in resp.text
    await send_form(test_client, session, f"{path}/submit")
    assert (await reload(instance)).status is InstanceStatus.SETTING_UP


async def test_the_redirect_help_can_be_opened(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    configuring = await make_submitted(given.object, submitted_at=None, bot_id=1)
    running = await make_running(given.object)
    unpaid = await make_instance(given.object, expires_at=utc_now())
    for instance in (configuring, running, unpaid):
        resp = await open_page(
            test_client, given.session_cookie, f"/{instance.public_id}"
        )
        assert 'href="#redirect-help"' in resp.text
        assert 'id="redirect-help"' in resp.text
        assert "Come talk to us" in resp.text


async def test_the_list_shows_when_it_renews(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    expires_at = utc_now() + timedelta(days=30)
    await make_instance(given.object, expires_at=expires_at)

    resp = await open_page(test_client, given.session_cookie)
    # What we store has five days of grace on top
    assert (expires_at - timedelta(days=5)).strftime("%d/%m/%Y") in resp.text
    assert "Expires" not in resp.text


async def test_choosing_guilds_only_allows_managed_ones(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    resp = await open_page(test_client, given.session_cookie, f"/{instance.public_id}")
    assert "First" in resp.text
    assert "No bot here" not in resp.text
    assert "Just a member" not in resp.text

    path = f"/{instance.public_id}/guilds"
    for chosen, expected in (("3", []), ("1", [1]), ("999", [])):
        await send_form(test_client, given.session_cookie, path, {"guilds": chosen})
        assert (await reload(instance)).guild_ids_to_export == expected


@pytest.mark.parametrize("path", ["", "/guilds", "/submit"])
@pytest.mark.parametrize(
    "columns",
    [
        {"deployed_at": None, "deployed_subdomain": None},
        {},
        {"expires_at": utc_now()},
        {"submitted_at": None, "expires_at": utc_now()},
        {"ended_at": utc_now()},
        {"submitted_at": None, "ended_at": utc_now()},
    ],
    ids=["setting-up", "live", "expired", "reopened-expired", "ended", "reopened-ended"],
)
async def test_direct_requests_cant_change_a_locked_instance(
    test_client, columns: dict, path: str
) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_running(given.object, **columns)
    before = await snapshot(instance)
    form = {**VALID_FORM, "dashboard_subdomain": "somewhere-new", "guilds": "1"}
    url = f"/{instance.public_id}{path}"
    await send_form(test_client, given.session_cookie, url, form)
    assert await snapshot(instance) == before


async def test_only_the_fields_on_the_form_can_be_saved(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    other = Given.user("other@suggestions.gg").object
    instance = await make_instance(given.object)
    before = await snapshot(instance)
    from_the_form = {*VALID_FORM, "has_saved_subdomain"}
    from_discord = {"bot_id", "bot_name"}
    extras = {name: "2099-01-01" for name in before if name not in from_the_form}
    extras |= {"user": str(other.id), "bot_id": "1", "guild_ids_to_export": "3"}

    for path in ("", "/guilds"):
        url = f"/{instance.public_id}{path}"
        form = {**extras, **VALID_FORM}
        await send_form(test_client, given.session_cookie, url, form)

    after = await snapshot(instance)
    changed = {name for name in before if after[name] != before[name]}
    # Set by us whenever anything is saved
    changed.discard("last_modified_at")
    assert changed == from_the_form | from_discord
    assert after["bot_id"] == BOT_ID


async def test_configuring_works_while_discord_is_down(test_client, users_guilds) -> None:
    users_guilds.side_effect = GetProfileError(response=None)
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object, guild_ids_to_export=[1])

    resp = await open_page(test_client, given.session_cookie, f"/{instance.public_id}")
    assert resp.status_code == 200
    assert "Discord didn't respond" in resp.text

    path = f"/{instance.public_id}/guilds"
    await send_form(test_client, given.session_cookie, path)
    assert (await reload(instance)).guild_ids_to_export == [1]


@pytest.mark.parametrize(
    ("columns", "can_invite"),
    [
        ({}, True),
        # The new details may be for another bot, which isn't running yet
        ({"deployed_at": None}, False),
        ({"submitted_at": None}, False),
        ({"expires_at": utc_now()}, False),
        ({"ended_at": utc_now()}, False),
    ],
)
async def test_live_instances_have_an_invite_for_their_own_bot(
    test_client, columns: dict, *, can_invite: bool
) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_running(given.object, **columns)
    assert httpx.URL(instance.invite_url).params["client_id"] == CLIENT_ID
    for path in ("", f"/{instance.public_id}"):
        resp = await open_page(test_client, given.session_cookie, path)
        assert ("Invite bot" in resp.text) is can_invite
        assert (f"client_id={BOT_ID}" in resp.text) is can_invite


@pytest.mark.parametrize("submitted_at", [None, utc_now()])
async def test_pages_explain_how_to_keep_the_bot_private(
    test_client, submitted_at
) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_running(given.object, submitted_at=submitted_at)
    resp = await open_page(test_client, given.session_cookie, f"/{instance.public_id}")
    assert resp.text.count("Public Bot") == 1
    assert resp.text.count("Install Link") == 1


async def test_submitting_needs_everything(test_client, notify) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(
        given.object, submitted_at=None, oauth_client_secret=None
    )
    await send_form(test_client, given.session_cookie, f"/{instance.public_id}/submit")
    assert (await reload(instance)).submitted_at is None
    notify.assert_not_awaited()


async def test_submitting_locks_and_notifies_once(test_client, notify) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(given.object, submitted_at=None)

    for _ in range(2):
        await send_form(
            test_client, given.session_cookie, f"/{instance.public_id}/submit"
        )

    assert (await reload(instance)).status is InstanceStatus.SETTING_UP
    notify.assert_awaited_once()

    await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert (await reload(instance)).bot_token == "encrypted-token"


async def test_other_peoples_instances_are_hidden(test_client) -> None:
    other = Given.user("other@suggestions.gg").object
    instance = await make_submitted(other, submitted_at=None)
    session = Given.user("owner@suggestions.gg").session_cookie

    resp = await open_page(test_client, session, f"/{instance.public_id}")
    assert resp.status_code == 404
    for path in ("", "/submit", "/guilds"):
        resp = await send_form(
            test_client,
            session,
            f"/{instance.public_id}{path}",
            {**VALID_FORM, "guilds": "1"},
        )
        assert resp.status_code == 404

    saved = await reload(instance)
    assert saved.submitted_at is None
    assert saved.guild_ids_to_export == []
    assert saved.bot_token == "encrypted-token"


async def test_the_list_only_shows_your_own(test_client) -> None:
    other = Given.user("other@suggestions.gg").object
    await make_running(other, bot_name="Somebody Else's")
    given = Given.user("owner@suggestions.gg")
    await make_running(
        given.object, bot_name="Mine", dashboard_subdomain="a", deployed_subdomain="a"
    )
    resp = await open_page(test_client, given.session_cookie)
    assert "Mine" in resp.text
    assert "Somebody Else" not in resp.text


async def test_the_list_puts_what_needs_you_first(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    await make_submitted(given.object, bot_name="Older and submitted")
    await make_submitted(given.object, bot_name="Newer", submitted_at=None)
    resp = await open_page(test_client, given.session_cookie)
    assert resp.text.index("Newer") < resp.text.index("Older and submitted")


@pytest.mark.parametrize("columns", [{"expires_at": utc_now()}, {"ended_at": utc_now()}])
async def test_unpaid_instances_have_no_dashboard_button(
    test_client, columns: dict
) -> None:
    given = Given.user("owner@suggestions.gg")
    await make_running(given.object, **columns)
    resp = await open_page(test_client, given.session_cookie)
    assert "Open dashboard" not in resp.text


async def test_the_list_shows_what_needs_configuring(test_client, monkeypatch) -> None:
    set_problems(monkeypatch, [])
    given = Given.user("owner@suggestions.gg")
    await make_running(given.object)
    await make_instance(given.object)

    resp = await open_page(test_client, given.session_cookie)
    assert resp.status_code == 200
    assert "1 instance needs configuration" in resp.text
    assert "Live" in resp.text
    assert ">my-community.suggestions.bot</a>" in resp.text


async def test_admin_routes_need_an_admin(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(given.object)
    session = given.session_cookie

    export = f"/admin/{instance.public_id}/guild_settings"
    for path in ("/admin", export):
        assert (await open_page(test_client, session, path)).status_code == 401

    for action in ("deployed", "reopen", "taken_down", "remove"):
        resp = await send_form(
            test_client, session, f"/admin/{instance.public_id}/{action}"
        )
        assert resp.status_code == 401


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("community", True),
        (CLIENT_ID, True),
        ("find-me", True),
        ("OWNER@", True),
        ("someone else", False),
        ("%", False),
        ("9" * 40, False),
    ],
)
async def test_admin_search(test_client, query: str, *, expected: bool) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_submitted(owner, dashboard_subdomain="find-me-here")
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    resp = await test_client.get(
        f"{BASE_URL}/admin", params={"q": query}, cookies={"id": session}
    )
    assert resp.status_code == 200
    assert ("find-me-here.suggestions.bot" in resp.text) is expected


async def test_unpaid_instances_arent_waiting_to_deploy(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_submitted(owner, expires_at=utc_now())
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    resp = await open_page(test_client, session, "/admin")
    assert "Nothing to deploy, update or take down" in resp.text
    assert "Community Bot" in resp.text


async def test_deploying_waits_for_health(test_client, monkeypatch, discord_rest) -> None:
    instance = await make_submitted(Given.user("owner@suggestions.gg").object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    path = f"/admin/{instance.public_id}/deployed"

    set_problems(monkeypatch, ["bot"])
    await send_form(test_client, session, path)
    assert (await reload(instance)).status is InstanceStatus.SETTING_UP
    discord_rest.create_message.assert_not_awaited()

    set_problems(monkeypatch, [])
    await send_form(test_client, session, path)
    assert (await reload(instance)).status is InstanceStatus.LIVE
    assert (await reload(instance)).deployed_subdomain == instance.dashboard_subdomain
    discord_rest.create_message.assert_awaited_once()
    message = discord_rest.create_message.await_args.args[1]
    assert instance.dashboard_url in message
    assert instance.invite_url in message


async def test_admin_search_by_discord_id(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_submitted(owner, bot_name="Wanted", bot_id=1)
    other = Given.user("other@suggestions.gg").object
    await make_submitted(other, bot_name="Unrelated", bot_id=2)
    entry = await OAuthEntry.objects().get(OAuthEntry.user == owner)
    assert entry is not None
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    resp = await test_client.get(
        f"{BASE_URL}/admin", params={"q": str(entry.oauth_id)}, cookies={"id": session}
    )
    assert "Wanted" in resp.text
    assert "Unrelated" not in resp.text


async def test_admin_shows_health_before_deploying(test_client, monkeypatch) -> None:
    owner = Given.user("owner@suggestions.gg").object
    # Resubmitted with a new address, while the old copy still runs
    await make_running(owner, deployed_at=None, dashboard_subdomain="somewhere-new")
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    fetch = set_problems(monkeypatch, ["saq"])
    resp = await open_page(test_client, session, "/admin")
    fetch.assert_awaited_once_with("https://somewhere-new.suggestions.bot")
    assert "saq down" in resp.text
    assert "bot ok" in resp.text

    # Asks again every time, so there's no waiting on a cache while deploying
    fetch.return_value = InstanceHealth(unreachable_reason="got HTTP 502")
    resp = await open_page(test_client, session, "/admin")
    assert "reach /health, got HTTP 502" in resp.text
    assert "bot ok" not in resp.text


async def test_running_instances_only_show_what_the_job_found(
    test_client, monkeypatch
) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_running(given.object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    fetch = set_problems(monkeypatch, ["saq"])

    resp = await open_page(test_client, session, "/admin")
    assert "Health not checked yet" in resp.text
    fetch.assert_not_awaited()

    await check_and_alert(instance)
    resp = await open_page(test_client, session, "/admin")
    assert "saq down" in resp.text
    fetch.assert_awaited_once_with("https://my-community.suggestions.bot")


@pytest.mark.parametrize(
    ("version", "outdated"),
    [("4.0", True), (None, True), (VERSION, False), ("999.10", False)],
)
async def test_outdated_instances_wait_to_be_updated(
    test_client, monkeypatch, version: str | None, *, outdated: bool
) -> None:
    given = Given.user("owner@suggestions.gg")
    owner = given.session_cookie
    instance = await make_running(given.object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    set_problems(monkeypatch, [], version=version)
    await check_and_alert(instance)

    resp = await open_page(test_client, session, "/admin")
    assert resp.text.count("Community Bot") == 1
    assert ("needs updating to" in resp.text) is outdated
    assert ("Nothing to deploy, update or take down" in resp.text) is not outdated

    resp = await open_page(test_client, owner, f"/{instance.public_id}")
    assert (version or "Not known yet") in resp.text
    assert "needs updating" not in resp.text


@pytest.mark.parametrize(("home_status", "is_old"), [(200, True), (404, False)])
async def test_no_health_route_means_old_if_the_home_page_works(
    monkeypatch, home_status: int, *, is_old: bool
) -> None:
    pages = [httpx.Response(404, text="Not found"), httpx.Response(home_status)]
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=pages))
    health = await fetch_health("https://a.example")
    assert health.predates_health is is_old
    assert health.is_outdated is is_old
    assert health.is_offline is not is_old


async def test_old_versions_need_updating_rather_than_being_down(
    test_client, monkeypatch, notify
) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    fetch = set_problems(monkeypatch, [])
    fetch.return_value = InstanceHealth(predates_health=True)
    for _ in range(FAILURES_BEFORE_ALERT):
        await check_and_alert(instance)

    notify.assert_not_awaited()
    resp = await open_page(test_client, session, "/admin")
    assert "unknown version, needs updating to" in resp.text
    # We don't know how any part of it is doing, so shouldn't claim to
    assert "postgres ok" not in resp.text


async def test_old_versions_cant_be_marked_as_deployed(test_client, monkeypatch) -> None:
    instance = await make_submitted(Given.user("owner@suggestions.gg").object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    fetch = set_problems(monkeypatch, [])
    fetch.return_value = InstanceHealth(predates_health=True)
    await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")
    assert (await reload(instance)).status is InstanceStatus.SETTING_UP


async def test_health_still_shows_after_reopening_twice(test_client, monkeypatch) -> None:
    """Submitting in between clears deployed_at, but the old copy is still up."""
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner, submitted_at=None, deployed_at=None)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    set_problems(monkeypatch, ["bot"], version="4.0")
    await check_and_alert(instance)

    resp = await open_page(test_client, session, "/admin")
    assert "bot down" in resp.text
    assert "4.0, needs updating to" in resp.text


async def test_a_down_instance_isnt_called_outdated(monkeypatch) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner)
    fetch = set_problems(monkeypatch, [])
    fetch.return_value = InstanceHealth(unreachable_reason="ConnectError")
    await check_and_alert(instance)
    health = await get_health(instance)
    assert health is not None
    assert not health.is_outdated


@pytest.mark.parametrize("version", ["<b>4.8</b>", "", None, 4, "4." * 40])
async def test_odd_versions_are_ignored(monkeypatch, version: object) -> None:
    resp = httpx.Response(200, json={**ALL_OK, "version": version})
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=resp))
    health = await fetch_health("https://a.example")
    assert health.problems == []
    assert health.version in {None, "4"}


def test_versions_compare_as_numbers() -> None:
    assert parse_version("4.10") > parse_version("4.9") > parse_version("4")


async def test_deploying_twice_only_tells_the_owner_once(
    test_client, discord_rest
) -> None:
    instance = await make_submitted(Given.user("owner@suggestions.gg").object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    for _ in range(2):
        await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")

    discord_rest.create_message.assert_awaited_once()


@pytest.mark.parametrize(
    "changed",
    [
        {"submitted_at": None},
        {"submitted_at": utc_now() + timedelta(hours=1)},
        {"ended_at": utc_now()},
    ],
)
async def test_deploying_notices_changes_made_while_checking(
    test_client, monkeypatch, discord_rest, changed: dict
) -> None:
    """Reopened, maybe resubmitted with other details, or the subscription ended."""
    instance = await make_submitted(Given.user("owner@suggestions.gg").object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    async def change_meanwhile(_: str) -> InstanceHealth:
        await CustomInstances.update(
            {getattr(CustomInstances, name): value for name, value in changed.items()}
        ).where(CustomInstances.id == instance.id)
        return InstanceHealth(version=VERSION)

    monkeypatch.setattr(custom_instances, "fetch_health", change_meanwhile)
    await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")
    assert (await reload(instance)).deployed_at is None
    discord_rest.create_message.assert_not_awaited()


async def test_deploying_without_a_discord_account_to_tell(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_submitted(owner)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    await OAuthEntry.delete().where(OAuthEntry.user == owner)

    await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")
    assert (await reload(instance)).status is InstanceStatus.LIVE
    resp = await open_page(test_client, session, "/admin")
    assert "couldn&#39;t DM the owner" in resp.text


async def test_ended_instances_cant_be_reopened_or_taken_down(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner, ended_at=utc_now(), expires_at=utc_now())
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    before = await snapshot(instance)
    for action in ("reopen", "taken_down"):
        await send_form(test_client, session, f"/admin/{instance.public_id}/{action}")
        assert await snapshot(instance) == before


async def test_deploying_survives_closed_dms(
    test_client, monkeypatch, discord_rest
) -> None:
    instance = await make_submitted(Given.user("owner@suggestions.gg").object)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    set_problems(monkeypatch, [])
    discord_rest.create_message.side_effect = hikari.ForbiddenError(
        url="", headers={}, raw_body=b"", message="test"
    )

    await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")
    assert (await reload(instance)).status is InstanceStatus.LIVE


async def test_reopening_lets_the_owner_edit(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    await send_form(test_client, session, f"/admin/{instance.public_id}/reopen")
    reopened = await reload(instance)
    assert reopened.status is InstanceStatus.NEEDS_CONFIGURATION
    assert reopened.missing_fields == []


async def test_a_running_instance_survives_two_reopens_and_a_cancel(
    test_client, notify
) -> None:
    given = Given.user("owner@suggestions.gg")
    session = given.session_cookie
    instance = await make_running(given.object)
    admin = Given.user("admin@suggestions.gg", admin=True).session_cookie

    await send_form(test_client, admin, f"/admin/{instance.public_id}/reopen")
    await send_form(test_client, session, f"/{instance.public_id}/submit")
    await send_form(test_client, admin, f"/admin/{instance.public_id}/reopen")
    notify.reset_mock()

    await payments.handle_customer_subscription_deleted(
        {"data": {"object": {"id": "sub"}}}
    )
    ended = await reload(instance)
    assert ended.status is InstanceStatus.ENDED
    assert ended.deployed_subdomain == "my-community"
    notify.assert_awaited_once()


async def test_the_ended_message_says_where_it_is_running(notify) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_running(owner, dashboard_subdomain="new", deployed_subdomain="old")
    await payments.handle_customer_subscription_deleted(
        {"data": {"object": {"id": "sub"}}}
    )
    message = notify.await_args.kwargs["message"]
    assert "old" in message
    assert "new" not in message


async def test_an_address_is_taken_while_something_runs_there(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    session = given.session_cookie
    moving = await make_running(given.object, submitted_at=None)
    form = {"dashboard_subdomain": "somewhere-new"}
    await send_form(test_client, session, f"/{moving.public_id}", form)
    assert (await reload(moving)).dashboard_subdomain == "somewhere-new"

    other = Given.user("other@suggestions.gg")
    wanting = await make_instance(other.object)
    form = {"dashboard_subdomain": "my-community"}
    resp = await send_form(
        test_client, other.session_cookie, f"/{wanting.public_id}", form
    )
    assert "already taken" in resp.text

    # The owner can still change their mind
    await send_form(test_client, session, f"/{moving.public_id}", form)
    assert (await reload(moving)).dashboard_subdomain == "my-community"


async def test_unpaid_but_running_instances_wait_to_be_taken_down(
    test_client, monkeypatch
) -> None:
    set_problems(monkeypatch, [])
    owner = Given.user("owner@suggestions.gg").object
    unpaid = await make_running(owner, expires_at=utc_now())
    paid = await make_running(
        owner, dashboard_subdomain="paid", deployed_subdomain="paid"
    )
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    resp = await open_page(test_client, session, "/admin")
    assert "Mark taken down" in resp.text
    assert "Nothing to deploy, update or take down" not in resp.text

    for instance in (unpaid, paid):
        await send_form(test_client, session, f"/admin/{instance.public_id}/taken_down")

    assert (await reload(unpaid)).running_url is None
    assert (await reload(paid)).status is InstanceStatus.LIVE


async def test_pages_survive_redis_being_down(
    test_client, monkeypatch, redis_client
) -> None:
    set_problems(monkeypatch, [])
    given = Given.user("owner@suggestions.gg")
    await make_running(given.object)
    for method in ("mget", "set"):
        monkeypatch.setattr(redis_client, method, AsyncMock(side_effect=RedisError))

    resp = await open_page(test_client, given.session_cookie)
    assert resp.status_code == 200
    assert "Live" in resp.text


@pytest.mark.parametrize("key", [None, "", "not hex", "abcd"])
async def test_a_bad_key_doesnt_lose_the_address(
    test_client, monkeypatch, key: str | None
) -> None:
    monkeypatch.setattr(constants, "CUSTOM_INSTANCE_PUBLIC_KEY", key)
    given = Given.user("owner@suggestions.gg")
    instance = await make_instance(given.object)

    resp = await send_form(
        test_client, given.session_cookie, f"/{instance.public_id}", VALID_FORM
    )
    assert "try again later" in resp.text
    saved = await reload(instance)
    assert saved.dashboard_subdomain == "my-community"
    assert saved.bot_token is None


@pytest.mark.parametrize("key", [None, "", "not hex", "abcd"])
def test_the_dashboard_needs_a_working_key(monkeypatch, key: str | None) -> None:
    custom_instances.ensure_public_key_is_set()

    monkeypatch.setattr(constants, "CUSTOM_INSTANCE_PUBLIC_KEY", key)
    with pytest.raises(RuntimeError):
        custom_instances.ensure_public_key_is_set()

    # Custom instances don't have the key, and must still start
    monkeypatch.setattr(custom_instances, "IS_CUSTOM_BOT", True)
    custom_instances.ensure_public_key_is_set()


async def test_unknown_ids_are_not_found(test_client) -> None:
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    resp = await open_page(test_client, session, f"/{uuid4()}")
    assert resp.status_code == 404
    resp = await send_form(test_client, session, f"/admin/{uuid4()}/deployed")
    assert resp.status_code == 404


async def test_the_numeric_id_isnt_shown_or_usable(test_client) -> None:
    given = Given.user("owner@suggestions.gg")
    # An ID that can't turn up in the page by chance
    instance = await make_instance(given.object, id=987654321)

    for path in ("", f"/{instance.public_id}"):
        resp = await open_page(test_client, given.session_cookie, path)
        assert resp.status_code == 200
        assert "987654321" not in resp.text

    resp = await open_page(test_client, given.session_cookie, "/987654321")
    assert resp.status_code == 404


async def test_notifications_link_to_the_instance(test_client, notify) -> None:
    given = Given.user("owner@suggestions.gg")
    instance = await make_submitted(given.object, submitted_at=None)
    await make_submitted(given.object, bot_name="Another Bot")
    path = f"/{instance.public_id}/submit"
    await send_form(test_client, given.session_cookie, path)
    url = notify.await_args.kwargs["buttons"]["Manage"]
    assert url.endswith(f"/stripe/custom_instances/admin?q={instance.public_id}")

    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    resp = await test_client.get(
        f"{BASE_URL}/admin",
        params={"q": str(instance.public_id)},
        cookies={"id": session},
    )
    assert "Community Bot" in resp.text
    assert "Another Bot" not in resp.text


async def test_only_ended_instances_can_be_removed(test_client) -> None:
    owner = Given.user("owner@suggestions.gg").object
    running = await make_submitted(owner, deployed_at=utc_now())
    ended = await make_submitted(owner, deployed_at=utc_now(), ended_at=utc_now())
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie

    for instance in (running, ended):
        await send_form(test_client, session, f"/admin/{instance.public_id}/remove")

    left = await CustomInstances.select(CustomInstances.id)
    assert [row["id"] for row in left] == [running.id]


async def test_ending_a_subscription_keeps_what_needs_taking_down(notify) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_instance(owner)
    submitted = await make_submitted(owner)
    # Reopened before it was marked as deployed, though setup may have begun
    reopened = await make_submitted(owner, submitted_at=None)
    other = await make_submitted(owner, subscription_id="other")

    event = {"data": {"object": {"id": "sub"}}}
    await payments.handle_customer_subscription_deleted(event)
    await payments.handle_customer_subscription_deleted(event)

    left = await CustomInstances.select(CustomInstances.id)
    assert {row["id"] for row in left} == {submitted.id, reopened.id, other.id}
    assert (await reload(submitted)).status is InstanceStatus.ENDED
    assert (await reload(reopened)).status is InstanceStatus.ENDED
    assert (await reload(other)).status is InstanceStatus.SETTING_UP
    notify.assert_awaited_once()


def make_subscription(*items: tuple[str, int], status: str = "active") -> dict:
    """A Stripe subscription holding (item id, quantity) pairs."""
    return {
        "id": "sub",
        "status": status,
        "customer": "customer",
        "items": {
            "data": [
                {
                    "id": item_id,
                    "quantity": quantity,
                    "price": {"id": constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY},
                    "current_period_start": utc_now().timestamp() - 86400,
                    "current_period_end": utc_now().timestamp() + 86400,
                }
                for item_id, quantity in items
            ]
        },
    }


@pytest.fixture
def stripe_has(monkeypatch) -> Callable[..., dict]:
    """Set what Stripe says the subscription is now. Returns an event saying so."""
    monkeypatch.setattr(
        stripe.Customer,
        "retrieve_async",
        AsyncMock(return_value={"email": "owner@suggestions.gg", "name": "Owner"}),
    )

    def set_subscription(*items: tuple[str, int], status: str = "active") -> dict:
        subscription = make_subscription(*items, status=status)
        monkeypatch.setattr(
            stripe.Subscription, "retrieve_async", AsyncMock(return_value=subscription)
        )
        return {"data": {"object": subscription}}

    return set_subscription


async def test_lowering_the_quantity_lists_it_for_taking_down(notify, stripe_has) -> None:
    owner = Given.user("owner@suggestions.gg").object
    for _ in range(2):
        await make_submitted(owner, deployed_at=utc_now())

    # Stripe can send more updates, which mustn't end the remaining one
    event = stripe_has(("item", 1))
    for _ in range(2):
        await payments.handle_customer_subscription_updated(event)

    instances = await CustomInstances.objects()
    assert {i.status for i in instances} == {InstanceStatus.LIVE, InstanceStatus.ENDED}
    notify.assert_awaited_once()


async def test_only_what_stripe_says_now_counts(notify, stripe_has) -> None:
    """A retried event can say one, when they have since gone back up to two."""
    owner = Given.user("owner@suggestions.gg").object
    for _ in range(2):
        await make_submitted(owner, deployed_at=utc_now())

    late_event = stripe_has(("item", 1))
    stripe_has(("item", 2))
    await payments.handle_customer_subscription_updated(late_event)

    instances = await CustomInstances.objects()
    assert [i.status for i in instances] == [InstanceStatus.LIVE, InstanceStatus.LIVE]
    notify.assert_not_awaited()


@pytest.mark.parametrize("status", ["canceled", "incomplete_expired"])
async def test_late_events_dont_revive_an_ended_subscription(
    stripe_has, status: str
) -> None:
    owner = Given.user("owner@suggestions.gg").object
    ended = await make_submitted(owner, ended_at=utc_now())
    late_event = stripe_has(("item", 1))
    stripe_has(("item", 1), status=status)

    await payments.handle_customer_subscription_updated(late_event)
    (left,) = await CustomInstances.objects()
    assert left.id == ended.id

    # Or the checkout page being reloaded, once there's nothing left at all
    await CustomInstances.delete().where(CustomInstances.id == ended.id)
    await payments.handle_customer_subscription_created(
        subscription_id="sub", customer_id="customer"
    )
    assert await CustomInstances.count() == 0


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("active", InstanceStatus.NEEDS_CONFIGURATION),
        ("unpaid", InstanceStatus.EXPIRED),
    ],
)
async def test_extra_instances_need_paying_for(
    stripe_has, status: str, expected: InstanceStatus
) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_instance(owner)
    await payments.handle_customer_subscription_updated(
        stripe_has(("item", 2), status=status)
    )
    instances = await CustomInstances.objects()
    assert [i.status for i in instances] == [expected, expected]


async def test_one_purchase_makes_one_instance(stripe_has) -> None:
    """The checkout callback and Stripe's webhooks all arrive at once."""
    Given.user("owner@suggestions.gg")
    event = stripe_has(("item", 1))
    created = {"subscription_id": "sub", "customer_id": "customer"}
    await asyncio.gather(
        payments.handle_customer_subscription_created(**created),
        payments.handle_customer_subscription_updated(event),
        payments.handle_customer_subscription_created(**created),
    )
    assert await CustomInstances.count() == 1


async def test_other_purchases_dont_get_in_the_way(stripe_has) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_instance(owner, subscription_id="other")
    await make_instance(owner, subscription_item_id="other")
    stripe_has(("item", 1))
    await payments.handle_customer_subscription_created(
        subscription_id="sub", customer_id="customer"
    )
    assert await CustomInstances.count() == 3


async def test_paying_again_after_being_taken_down(notify, stripe_has) -> None:
    owner = Given.user("owner@suggestions.gg").object
    lapsed = await make_submitted(owner, expires_at=utc_now())
    event = stripe_has(("item", 1))
    for _ in range(2):
        await payments.handle_customer_subscription_updated(event)

    assert (await reload(lapsed)).status is InstanceStatus.SETTING_UP
    notify.assert_awaited_once()
    assert lapsed.dashboard_subdomain in notify.await_args.kwargs["message"]


async def test_renewing_leaves_ended_instances_alone() -> None:
    owner = Given.user("owner@suggestions.gg").object
    ended = await make_submitted(owner, ended_at=utc_now())
    current = await make_submitted(owner)
    renewed_until = utc_now() + timedelta(days=90)

    updated = await payments.update_custom_instance_expiry_from_subscription(
        "sub", renewed_until
    )
    assert updated == 1
    assert (await reload(current)).expires_at == renewed_until
    assert (await reload(ended)).expires_at == ended.expires_at


@pytest.mark.parametrize("quantity", [0, 1, 2, 3])
async def test_stripe_events_only_touch_their_own_subscription(
    stripe_has, quantity: int
) -> None:
    """Zero is the whole subscription being cancelled."""
    owner = Given.user("owner@suggestions.gg").object
    others = [
        await make_instance(owner, **ids, **columns)
        for ids in ({"subscription_id": "other"}, {"subscription_item_id": "other"})
        for columns in (
            {},
            {"submitted_at": utc_now(), "has_been_submitted": True},
            {
                "submitted_at": utc_now(),
                "has_been_submitted": True,
                "expires_at": utc_now(),
            },
        )
    ]
    if quantity == 0:
        others = [i for i in others if i.subscription_id == "other"]

    for _ in range(2):
        await make_submitted(owner)

    before = [await snapshot(instance) for instance in others]
    if quantity == 0:
        await payments.handle_customer_subscription_deleted(stripe_has())

    else:
        await payments.handle_customer_subscription_updated(
            stripe_has(("item", quantity), ("other", 3))
        )

    after = [await snapshot(instance) for instance in others]
    for old, new in zip(before, after, strict=True):
        if old["subscription_id"] == "sub":
            # Renewed together, as they're paid for together
            old["expires_at"] = new["expires_at"]
            old["last_modified_at"] = new["last_modified_at"]

        assert old == new

    current = (
        await CustomInstances.count()
        .where(CustomInstances.subscription_id == "sub")
        .where(CustomInstances.subscription_item_id == "item")
        .where(CustomInstances.ended_at.is_null())
    )
    assert current == quantity


async def test_removing_one_item_leaves_the_others(stripe_has) -> None:
    owner = Given.user("owner@suggestions.gg").object
    kept = await make_submitted(owner)
    removed = await make_submitted(owner, subscription_item_id="removed")
    elsewhere = await make_submitted(
        owner, subscription_id="other", subscription_item_id="removed"
    )
    await payments.handle_customer_subscription_updated(stripe_has(("item", 1)))
    assert (await reload(kept)).ended_at is None
    assert (await reload(removed)).status is InstanceStatus.ENDED
    assert (await reload(elsewhere)).ended_at is None


async def test_removing_the_item_lists_it_for_taking_down(notify, stripe_has) -> None:
    owner = Given.user("owner@suggestions.gg").object
    await make_instance(owner)
    submitted = await make_submitted(owner)

    for _ in range(2):
        await payments.handle_customer_subscription_updated(stripe_has())

    (left,) = await CustomInstances.objects()
    assert left.id == submitted.id
    assert left.status is InstanceStatus.ENDED
    notify.assert_awaited_once()


async def test_the_job_checks_what_is_running_and_paid_for(monkeypatch) -> None:
    owner = Given.user("owner@suggestions.gg").object
    for name, columns in {
        "live": {},
        "reopened": {"submitted_at": None},
        "unpaid": {"expires_at": utc_now()},
        "ended": {"ended_at": utc_now()},
        "not-running": {"deployed_subdomain": None},
    }.items():
        await make_running(
            owner, **{"dashboard_subdomain": name, "deployed_subdomain": name, **columns}
        )

    fetch = set_problems(monkeypatch, [])
    await inspect.unwrap(check_custom_instance_health)({})
    assert {call.args[0] for call in fetch.await_args_list} == {
        "https://live.suggestions.bot",
        "https://reopened.suggestions.bot",
    }


async def test_recovering_starts_the_count_again(monkeypatch, notify) -> None:
    instance = await make_running(Given.user("owner@suggestions.gg").object)
    for problems in (["bot"], ["bot"], [], ["bot"], ["bot"]):
        set_problems(monkeypatch, problems)
        await check_and_alert(instance)

    notify.assert_not_awaited()


async def test_deploying_starts_the_count_again(test_client, monkeypatch, notify) -> None:
    """Failures from the copy before it say nothing about the new one."""
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner, deployed_at=None)
    session = Given.user("admin@suggestions.gg", admin=True).session_cookie
    set_problems(monkeypatch, ["bot"])
    for _ in range(FAILURES_BEFORE_ALERT - 1):
        await check_and_alert(instance)

    set_problems(monkeypatch, [])
    await send_form(test_client, session, f"/admin/{instance.public_id}/deployed")
    set_problems(monkeypatch, ["bot"])
    await check_and_alert(instance)
    notify.assert_not_awaited()


async def test_alerts_once_after_repeated_failures(monkeypatch, notify) -> None:
    owner = Given.user("owner@suggestions.gg").object
    instance = await make_running(owner)
    set_problems(monkeypatch, ["saq"])

    for _ in range(FAILURES_BEFORE_ALERT - 1):
        await check_and_alert(instance)

    notify.assert_not_awaited()
    health = await get_health(instance)
    assert health is not None
    assert not health.is_ongoing

    for _ in range(3):
        await check_and_alert(instance)

    notify.assert_awaited_once()
    buttons = notify.await_args.kwargs["buttons"]
    assert buttons["Open dashboard"] == "https://my-community.suggestions.bot"
    health = await get_health(instance)
    assert health is not None
    assert health.is_ongoing
    # People can still use the bot and dashboard without SAQ
    assert not health.is_offline

    set_problems(monkeypatch, [])
    await check_and_alert(instance)
    health = await get_health(instance)
    assert health is not None
    assert health.problems == []


@pytest.mark.parametrize(
    ("response", "problems", "reason"),
    [
        (httpx.Response(200, json=ALL_OK), [], None),
        # /health gives a 503 when any part is down
        (httpx.Response(503, json={**ALL_OK, "bot": "down"}), ["bot"], None),
        (httpx.Response(503, json={**ALL_OK, "saq": "unknown"}), ["saq"], None),
        (httpx.Response(200, text="Parked"), [], "got HTTP 200 from something else"),
        (httpx.Response(502, text="Bad"), [], "got HTTP 502 from something else"),
        (httpx.Response(530, json=["odd"]), [], "got HTTP 530 from something else"),
        (httpx.ConnectTimeout("slow"), [], "it didn't answer in time"),
        (httpx.ConnectError("dns"), [], "ConnectError"),
    ],
)
async def test_reading_an_instances_health(
    monkeypatch,
    response: httpx.Response | Exception,
    problems: list[str],
    reason: str | None,
) -> None:
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=[response]))
    health = await fetch_health("https://a.example")
    assert (health.problems, health.unreachable_reason) == (problems, reason)
    assert health.is_healthy is (not problems and reason is None)


async def test_buttons_are_sent_to_ntfy(monkeypatch) -> None:
    post = AsyncMock(return_value=httpx.Response(200))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await send_real_notification(
        title="Title", message="Message", buttons={"Manage": "https://a.example"}
    )
    assert post.await_args is not None
    assert post.await_args.kwargs["json"]["actions"] == [
        {"action": "view", "label": "Manage", "url": "https://a.example"}
    ]
