"""Unit tests for web/guild_home.py: channel checks and what the home page shows."""

from __future__ import annotations

import asyncio
import datetime
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import hikari
import pytest

from tests.test_web.test_guild_settings import make_config
from web import guild_home
from web.controllers.guilds_controller import POPUPS, PREMIUM_POPUP
from web.guild_home import Channel

if TYPE_CHECKING:
    import redis.asyncio as aioredis

P = hikari.Permissions
GUILD = hikari.Snowflake(100)
BOT = hikari.Snowflake(5)
EVERYTHING_NEEDED = guild_home.POSTING | guild_home.THREADS | guild_home.LOCK_THREADS


def stand_in[T](kind: type[T], **attributes: object) -> T:  # noqa: ARG001
    """A ``kind`` holding only the attributes the code under test reads.

    hikari's channels, roles and members take a dozen version-specific
    arguments to build; these tests need two or three of them.
    """
    return cast("T", SimpleNamespace(**attributes))


def overwrite(allow: P = P.NONE, deny: P = P.NONE) -> hikari.PermissionOverwrite:
    return stand_in(hikari.PermissionOverwrite, allow=allow, deny=deny)


def channel(
    overwrites: dict[hikari.Snowflake, hikari.PermissionOverwrite] | None = None,
) -> hikari.PermissibleGuildChannel:
    return stand_in(
        hikari.PermissibleGuildChannel,
        guild_id=GUILD,
        permission_overwrites=overwrites or {},
    )


def role(permissions: P) -> hikari.Role:
    return stand_in(hikari.Role, permissions=permissions)


ROLES: dict[hikari.Snowflake, hikari.Role] = {
    GUILD: role(P.VIEW_CHANNEL | P.SEND_MESSAGES),  # @everyone
    hikari.Snowflake(7): role(P.EMBED_LINKS),
    hikari.Snowflake(8): role(P.NONE),
}
# hikari adds the @everyone role (the guild's id) to every member's role_ids.
ME = stand_in(
    hikari.Member, id=BOT, role_ids=[hikari.Snowflake(7), hikari.Snowflake(8), GUILD]
)


class TestPermissions:
    def test_roles_add_up(self) -> None:
        perms = guild_home.get_permissions_in(channel(), ROLES, ME)
        assert perms == P.VIEW_CHANNEL | P.SEND_MESSAGES | P.EMBED_LINKS

    def test_everyone_overwrite_denies(self) -> None:
        perms = guild_home.get_permissions_in(
            channel({GUILD: overwrite(deny=P.SEND_MESSAGES)}), ROLES, ME
        )
        assert not perms & P.SEND_MESSAGES

    def test_a_role_allow_beats_another_roles_deny(self) -> None:
        overwrites = {
            hikari.Snowflake(7): overwrite(deny=P.EMBED_LINKS),
            hikari.Snowflake(8): overwrite(allow=P.EMBED_LINKS),
        }
        assert (
            guild_home.get_permissions_in(channel(overwrites), ROLES, ME) & P.EMBED_LINKS
        )

    def test_a_role_deny_beats_an_everyone_allow(self) -> None:
        """@everyone's overwrite is applied first, on its own, not with the roles'."""
        overwrites = {
            GUILD: overwrite(allow=P.SEND_MESSAGES),
            hikari.Snowflake(7): overwrite(deny=P.SEND_MESSAGES),
        }
        assert (
            not guild_home.get_permissions_in(channel(overwrites), ROLES, ME)
            & P.SEND_MESSAGES
        )

    def test_member_overwrite_comes_last(self) -> None:
        overwrites = {
            GUILD: overwrite(deny=P.VIEW_CHANNEL),
            BOT: overwrite(allow=P.VIEW_CHANNEL),
        }
        assert (
            guild_home.get_permissions_in(channel(overwrites), ROLES, ME) & P.VIEW_CHANNEL
        )

    def test_administrator_overrides_everything(self) -> None:
        roles = {
            **ROLES,
            hikari.Snowflake(7): role(P.ADMINISTRATOR),
        }
        perms = guild_home.get_permissions_in(
            channel({GUILD: overwrite(deny=P.SEND_MESSAGES)}), roles, ME
        )
        assert perms == P.all_permissions()


@pytest.fixture
def no_recent_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guild_home, "recent_errors", AsyncMock(return_value=(0, None)))


def all_good_channels() -> dict[int, Channel]:
    return {
        1: Channel(1, "suggestions", EVERYTHING_NEEDED),
        2: Channel(2, "logs", EVERYTHING_NEEDED),
    }


@pytest.mark.usefixtures("no_recent_errors")
class TestAttentionItems:
    async def test_nothing_when_all_is_well(self) -> None:
        assert await guild_home.attention_items(make_config(), all_good_channels()) == []

    async def test_setup_gaps_open_the_popup_that_fixes_them(self) -> None:
        config = make_config(
            suggestions_channel_id=None,
            log_channel_id=None,
            uses_suggestion_queue=True,
            virtual_suggestions_queue=False,
        )
        items = await guild_home.attention_items(config, all_good_channels())
        assert [(i.title, i.section) for i in items] == [
            ("No suggestions channel", "suggestions"),
            ("No log channel", "resolved"),
            ("No queue channel", "queue"),
        ]
        assert all(i.is_setup for i in items)

    async def test_missing_permissions_are_named(self) -> None:
        channels = all_good_channels()
        channels[1] = Channel(1, "suggestions", EVERYTHING_NEEDED & ~P.MANAGE_THREADS)
        (item,) = await guild_home.attention_items(make_config(), channels)
        assert item.title == "The bot can't use #suggestions properly"
        assert item.detail == "It's missing Manage Threads."

    async def test_manage_threads_only_needed_when_archiving(self) -> None:
        channels = all_good_channels()
        channels[1] = Channel(1, "suggestions", EVERYTHING_NEEDED & ~P.MANAGE_THREADS)
        config = make_config(auto_archive_threads=False)
        assert await guild_home.attention_items(config, channels) == []

    async def test_deleted_channel(self) -> None:
        (item,) = await guild_home.attention_items(
            make_config(log_channel_id=999), all_good_channels()
        )
        assert item.title == "The log channel is missing"
        assert item.section == "resolved"  # the popup with the log channel

    async def test_rejected_queue_log_only_checked_while_the_queue_is_on(self) -> None:
        config = make_config(queued_suggestion_log_channel_id=999)  # queue off
        assert await guild_home.attention_items(config, all_good_channels()) == []
        config = make_config(
            queued_suggestion_log_channel_id=999, uses_suggestion_queue=True
        )
        (item,) = await guild_home.attention_items(config, all_good_channels())
        assert item.title == "The rejected queue log channel is missing"

    async def test_channel_checks_skipped_when_discord_did_not_answer(self) -> None:
        assert (
            await guild_home.attention_items(make_config(log_channel_id=999), None) == []
        )

    async def test_recent_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        latest = SimpleNamespace(
            id="abc123",
            command_name="suggest",
            created_at=datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2),
        )
        monkeypatch.setattr(
            guild_home, "recent_errors", AsyncMock(return_value=(2, latest))
        )
        (item,) = await guild_home.attention_items(make_config(), all_good_channels())
        assert item.title == "2 failed commands in the last 7 days"
        assert "/suggest, 2 hours ago" in item.detail
        assert "abc123" in item.detail


class TestSummaries:
    def test_set_up_guild(self) -> None:
        summaries = guild_home.get_settings_summaries(make_config(), all_good_channels())
        assert summaries == {
            "suggestions": "#suggestions · threads on",
            "resolved": "Moved to #logs",
            "queue": "Off",
            "messages": "English, UK · DMs on",
        }
        assert set(summaries) == set(POPUPS) - {PREMIUM_POPUP}

    def test_summaries_follow_the_settings(self) -> None:
        config = make_config(
            threads_for_suggestions=False,
            keep_logs=True,
            allow_anonymous_moderators=True,
            uses_suggestion_queue=True,
            virtual_suggestions_queue=False,
            queued_suggestion_channel_id=1,
        )
        summaries = guild_home.get_settings_summaries(config, all_good_channels())
        assert summaries["suggestions"] == "#suggestions · no threads"
        assert summaries["resolved"] == (
            "Kept in the suggestions channel · anonymous moderators"
        )
        assert summaries["queue"] == "On, in #suggestions"

    def test_channel_names_say_why_they_are_missing(self) -> None:
        config = make_config(log_channel_id=999)
        assert guild_home.get_settings_summaries(config, all_good_channels())[
            "resolved"
        ] == ("Moved to a missing channel")
        assert guild_home.get_settings_summaries(config, None)["resolved"] == (
            "Moved to a saved channel"
        )

    def test_unset_channels_are_not_called_missing(self) -> None:
        config = make_config(
            log_channel_id=None,
            uses_suggestion_queue=True,
            virtual_suggestions_queue=False,
            queued_suggestion_channel_id=None,
        )
        for channels in (all_good_channels(), None):  # None: Discord didn't answer
            summaries = guild_home.get_settings_summaries(config, channels)
            assert summaries["resolved"] == "No log channel chosen"
            assert summaries["queue"] == "On, but no queue channel chosen"
        assert guild_home.channel_name(None, None) == "no channel"

    def test_queue_hint(self) -> None:
        channels = all_good_channels()
        assert "/queue view" in guild_home.queue_hint(make_config(), channels)
        config = make_config(
            virtual_suggestions_queue=False, queued_suggestion_channel_id=2
        )
        assert guild_home.queue_hint(config, channels) == "Review them in #logs."


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (datetime.timedelta(seconds=5), "under a minute"),
        (datetime.timedelta(minutes=1), "1 minute"),
        (datetime.timedelta(hours=5), "5 hours"),
        (datetime.timedelta(days=34), "34 days"),
    ],
)
def test_age(ago: datetime.timedelta, expected: str) -> None:
    assert guild_home.age(datetime.datetime.now(datetime.UTC) - ago) == expected


class FakeRest:
    """Stands in for hikari's REST client; signatures mirror hikari's."""

    def __init__(self) -> None:
        self.calls = 0
        self.my_user_calls = 0
        self.stall = 0.0  # seconds, like Discord holding a rate-limited request

    async def fetch_guild_channels(self, _guild_id: int) -> list[SimpleNamespace]:
        self.calls += 1
        await asyncio.sleep(self.stall)
        text, news = hikari.ChannelType.GUILD_TEXT, hikari.ChannelType.GUILD_NEWS

        def chan(
            id_: int, name: str, type_: hikari.ChannelType, position: int
        ) -> SimpleNamespace:
            return SimpleNamespace(
                id=hikari.Snowflake(id_),
                guild_id=GUILD,
                name=name,
                type=type_,
                position=position,
                permission_overwrites={},
            )

        return [
            chan(2, "logs", text, 2),
            chan(3, "news", news, 0),
            chan(1, "suggestions", text, 1),
        ]

    async def fetch_roles(self, _guild_id: int) -> list[SimpleNamespace]:
        def role(
            id_: int, name: str, position: int, perms: P = P.NONE
        ) -> SimpleNamespace:
            return SimpleNamespace(
                id=hikari.Snowflake(id_), name=name, position=position, permissions=perms
            )

        return [
            role(GUILD, "@everyone", 0, P.VIEW_CHANNEL),
            role(20, "Members", 1),
            role(21, "Mods", 2),
        ]

    async def fetch_my_user(self) -> SimpleNamespace:
        self.my_user_calls += 1
        return SimpleNamespace(id=hikari.Snowflake(BOT))

    async def fetch_member(self, _guild_id: int, user_id: int) -> SimpleNamespace:
        # Custom bots run under their own token, so only the token's bot is right.
        assert user_id == BOT, "look up the token's own bot"
        return SimpleNamespace(id=BOT, role_ids=[])

    async def fetch_my_member(self, _guild_id: int) -> None:
        msg = "fetch_my_member is OAuth-only: Discord refuses bot tokens (20001)"
        raise AssertionError(msg)


@pytest.fixture
def fake_rest(
    monkeypatch: pytest.MonkeyPatch,
    redis_client: aioredis.Redis,  # noqa: ARG001 -- the lookup is cached in Redis
) -> FakeRest:
    rest = FakeRest()
    monkeypatch.setattr(guild_home, "_bot_user_ids", {})

    class Acquire:
        async def __aenter__(self) -> FakeRest:
            return rest

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        guild_home.constants,
        "DISCORD_REST_CLIENT",
        SimpleNamespace(acquire=lambda *_: Acquire()),
    )
    return rest


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """guild_home's clock (only); move it on with clock[0] += seconds."""
    now = [1_000_000.0]
    monkeypatch.setattr(guild_home, "_now", lambda: now[0])
    return now


@pytest.mark.usefixtures("fake_rest")
class TestGuildChannels:
    async def test_text_channels_in_discord_order(self) -> None:
        channels = await guild_home.guild_channels(100)
        assert [c.name for c in channels.values()] == ["suggestions", "logs"]
        assert channels[1].bot_permissions == P.VIEW_CHANNEL

    async def test_roles_highest_first_without_everyone(
        self, fake_rest: FakeRest
    ) -> None:
        roles = await guild_home.guild_roles(100)
        assert [(r.id, r.name) for r in roles.values()] == [(21, "Mods"), (20, "Members")]
        await guild_home.guild_channels(100)
        assert fake_rest.calls == 1  # one cached lookup serves both

    async def test_bot_looks_itself_up_once(
        self, fake_rest: FakeRest, clock: list[float]
    ) -> None:
        await guild_home.guild_channels(100)
        clock[0] += guild_home.REFRESH_AFTER_SECONDS
        await guild_home.guild_channels(100)
        assert fake_rest.calls == 2  # noqa: PLR2004
        assert fake_rest.my_user_calls == 1  # its ID never changes

    async def test_cached_until_refreshed(
        self, fake_rest: FakeRest, clock: list[float]
    ) -> None:
        first = await guild_home.guild_channels(100)
        assert await guild_home.guild_channels(100) == first
        assert fake_rest.calls == 1
        clock[0] += guild_home.REFRESH_AFTER_SECONDS
        await guild_home.guild_channels(100)
        assert fake_rest.calls == 2  # noqa: PLR2004

    async def test_an_older_cache_entry_is_looked_up_again(
        self, fake_rest: FakeRest
    ) -> None:
        await guild_home.DISCORD_OAUTH.cache_set(
            "dashboard:guild_lookup:100",
            {"channels": [[1, "old", 0]]},  # no roles
        )
        channels = await guild_home.guild_channels(100)
        assert fake_rest.calls == 1
        assert [c.name for c in channels.values()] == ["suggestions", "logs"]

    async def test_a_stalled_discord_does_not_hold_the_page(
        self, fake_rest: FakeRest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(guild_home, "DISCORD_TIMEOUT_SECONDS", 0.05)
        fake_rest.stall = 5
        started = time.monotonic()
        with pytest.raises(guild_home.DISCORD_ERRORS):
            await guild_home.guild_channels(100)
        assert time.monotonic() - started < 1

    async def test_check_again_can_not_be_spammed(
        self, fake_rest: FakeRest, clock: list[float]
    ) -> None:
        """Reloading "Check again" mustn't spend the bot's Discord rate limit."""
        await guild_home.guild_channels(100)
        for _ in range(5):
            clock[0] += 1
            await guild_home.guild_channels(100)
        assert fake_rest.calls == 1  # all within 10 seconds of the lookup
        clock[0] += guild_home.REFRESH_AFTER_SECONDS
        await guild_home.guild_channels(100)
        assert fake_rest.calls == 2  # noqa: PLR2004
