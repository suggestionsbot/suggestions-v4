# ruff: noqa: ANN001, ARG001, PLR2004
"""Moving guilds' settings to a custom instance."""

import json
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from bot.constants import IS_CUSTOM_BOT
from shared.tables import GuildConfigs, PremiumGuildConfigs
from shared.utils import configs
from tests.conftest import BaseGiven
from web import constants
from web.guild_settings_export import (
    GuildSettings,
    GuildSettingsExport,
    PremiumSettings,
)
from web.tables import CustomInstances
from web.util.table_mixins import utc_now

Given = BaseGiven()
# Add new columns here only if a custom instance shouldn't be given them
NOT_EXPORTED = {
    "id",
    "guild_id",
    "created_at",
    "last_modified_at",
    "premium",
    "blocked_users_json",
}


@pytest.mark.parametrize(
    ("table", "model"),
    [(GuildConfigs, GuildSettings), (PremiumGuildConfigs, PremiumSettings)],
)
def test_no_setting_is_forgotten(table, model) -> None:
    columns = {column._meta.name for column in table._meta.columns}
    assert columns - NOT_EXPORTED == set(model.model_fields)


async def set_up_guild(guild_id: int) -> None:
    await configs.ensure_guild_config(guild_id)
    await GuildConfigs.update(
        {
            GuildConfigs.suggestions_channel_id: 601219766258106399,
            GuildConfigs.keep_logs: True,
            GuildConfigs.blocked_users: [5, 6],
            GuildConfigs.primary_language_raw: "fr",
        }
    ).where(GuildConfigs.guild_id == guild_id)
    await PremiumGuildConfigs.update(
        {
            PremiumGuildConfigs.suggestions_prefix: "<@&7> New!",
            PremiumGuildConfigs.cooldown_amount: 3,
            PremiumGuildConfigs.cooldown_period: "Week",
        }
    ).where(PremiumGuildConfigs.guild_id == guild_id)


async def test_settings_survive_the_move() -> None:
    await set_up_guild(1)
    await set_up_guild(3)
    # Guild 3 wasn't chosen. Guild 2 was chosen, but the bot was never set up in it
    exported = (await GuildSettingsExport.for_guilds([1, 2])).model_dump_json()
    assert [g["guild_id"] for g in json.loads(exported)["guilds"]] == [1]

    # Over on the custom instance, which already has its own settings
    await GuildConfigs.update(
        {GuildConfigs.keep_logs: False, GuildConfigs.blocked_users: []}
    ).where(GuildConfigs.guild_id == 1)
    await configs.ensure_guild_config(9)
    await GuildSettingsExport.model_validate_json(exported).load()

    assert (await GuildSettingsExport.for_guilds([1])).model_dump_json() == exported
    (untouched,) = (await GuildSettingsExport.for_guilds([9])).guilds
    assert untouched.settings.keep_logs is False
    assert untouched.premium.suggestions_prefix is None


async def test_loading_into_a_guild_it_hasnt_seen() -> None:
    await set_up_guild(1)
    exported = await GuildSettingsExport.for_guilds([1])
    exported.guilds[0].guild_id = 2
    await exported.load()
    (loaded,) = (await GuildSettingsExport.for_guilds([2])).guilds
    assert loaded == exported.guilds[0]


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("keep_logs", "false"),
        ("log_channel_id", "123"),
        ("log_channel_id", 2**63),
        ("blocked_users", [None]),
        ("primary_language_raw", None),
        ("is_admin", True),
    ],
)
async def test_bad_files_are_refused(column: str, value: object) -> None:
    await configs.ensure_guild_config(1)
    exported = json.loads((await GuildSettingsExport.for_guilds([1])).model_dump_json())
    exported["guilds"][0]["settings"][column] = value
    with pytest.raises(ValidationError):
        GuildSettingsExport.model_validate_json(json.dumps(exported))


@pytest.mark.parametrize(
    "raw", [b"", b"not json", b"[]", b'{"version": 2, "guilds": []}']
)
def test_other_files_are_refused(raw: bytes) -> None:
    with pytest.raises(ValidationError):
        GuildSettingsExport.model_validate_json(raw)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        # The bot lets people save a limit of none at all
        (PremiumGuildConfigs.cooldown_amount, 0),
        (GuildConfigs.primary_language_raw, "es-419"),
    ],
)
async def test_unusual_settings_can_be_exported(column, value: object) -> None:
    await configs.ensure_guild_config(1)
    table = column._meta.table
    await table.update({column: value}).where(table.guild_id == 1)
    exported = (await GuildSettingsExport.for_guilds([1])).model_dump_json()
    await GuildSettingsExport.model_validate_json(exported).load()
    assert exported == (await GuildSettingsExport.for_guilds([1])).model_dump_json()


async def test_exporting_nothing() -> None:
    await set_up_guild(1)
    assert (await GuildSettingsExport.for_guilds([])).guilds == []


IMPORT_URL = "/import_guild_settings"


async def upload(client, session: str, content: bytes | None) -> httpx.Response:
    token = client.cookies.get("csrf_token")
    if token is None:
        # Once per client, as tests share the limit of ten requests a second
        page = await client.get("/")
        token = page.cookies.get("csrf_token") or client.cookies["csrf_token"]

    return await client.post(
        IMPORT_URL,
        # Without a file, send a field so it's still a multipart form
        files={"export": ("export.json", content) if content else (None, "")},
        cookies={"id": session, "csrf_token": token},
        headers={"x-csrftoken": token},
        follow_redirects=False,
    )


@pytest.mark.skipif(
    constants.IS_PRODUCTION and not IS_CUSTOM_BOT,
    reason="The import page isn't on the main bot",
)
async def test_downloading_then_uploading(test_client, redis_client) -> None:
    given = Given.user("admin@suggestions.gg", admin=True)
    session = given.session_cookie
    await set_up_guild(1)
    instance = CustomInstances(
        user=given.object,
        subscription_id="sub",
        subscription_item_id="item",
        expires_at=utc_now() + timedelta(days=30),
        guild_ids_to_export=[1],
    )
    await instance.save()

    resp = await test_client.get(
        f"/stripe/custom_instances/admin/{instance.public_id}/guild_settings",
        cookies={"id": session},
    )
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    assert [guild["guild_id"] for guild in resp.json()["guilds"]] == [1]

    await GuildConfigs.update({GuildConfigs.keep_logs: False}).where(
        GuildConfigs.guild_id == 1
    )
    for content, message, is_loaded in (
        (None, "choose the exported file", False),
        (b"not an export", "Nothing was imported", False),
        (resp.content, "Imported settings for 1", True),
    ):
        assert (await upload(test_client, session, content)).status_code == 302
        page = await test_client.get(IMPORT_URL, cookies={"id": session})
        assert message in page.text
        loaded = (await GuildSettingsExport.for_guilds([1])).guilds[0]
        assert loaded.settings.keep_logs is is_loaded


@pytest.mark.skipif(
    constants.IS_PRODUCTION and not IS_CUSTOM_BOT,
    reason="The import page isn't on the main bot",
)
async def test_importing_needs_an_admin(test_client, redis_client) -> None:
    session = Given.user("member@suggestions.gg").session_cookie
    await set_up_guild(1)
    exported = (await GuildSettingsExport.for_guilds([1])).model_dump_json().encode()
    resp = await test_client.get(IMPORT_URL, cookies={"id": session})
    assert resp.status_code == 401
    assert (await upload(test_client, session, exported)).status_code == 401
