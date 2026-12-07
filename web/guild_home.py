from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass
from datetime import timedelta

import aiohttp
import hikari
import humanize
from piccolo.query.functions.aggregate import Count

from bot.tables import InternalErrors
from shared.tables import (
    GuildConfigs,
    QueuedSuggestions,
    QueuedSuggestionStateEnum,
    Suggestions,
    SuggestionStateEnum,
    SuggestionVotes,
    SuggestionsVoteTypeEnum,
)
from shared.utils.locales import language_as_word
from web import constants
from web.controllers.oauth_controller import DISCORD_OAUTH
from web.guild_settings import SETUP_PROBLEMS, get_setup_problems

DOCS_URL = "https://docs.suggestions.gg/docs/intro"
SUPPORT_URL = "https://suggestions.gg/discord"
PERMISSIONS_HELP_URL = "https://support.discord.com/hc/en-us/articles/206029707"
# The bot's own channel pickers only offer text channels
TEXT_CHANNEL = hikari.ChannelType.GUILD_TEXT
# Discord answering with an error, or not answering at all.
DISCORD_ERRORS = (hikari.HikariError, aiohttp.ClientError, TimeoutError)


POSTING = (
    hikari.Permissions.VIEW_CHANNEL
    | hikari.Permissions.SEND_MESSAGES
    | hikari.Permissions.EMBED_LINKS
    | hikari.Permissions.READ_MESSAGE_HISTORY
)
ANNOUNCING = (
    hikari.Permissions.VIEW_CHANNEL
    | hikari.Permissions.SEND_MESSAGES
    | hikari.Permissions.EMBED_LINKS
)
THREADS = (
    hikari.Permissions.CREATE_PUBLIC_THREADS | hikari.Permissions.SEND_MESSAGES_IN_THREADS
)
# Resolving locks the thread (bot/extensions/resolve.py), which needs Manage Threads.
LOCK_THREADS = hikari.Permissions.MANAGE_THREADS
PERMISSION_NAMES = {
    hikari.Permissions.VIEW_CHANNEL: "View Channel",
    hikari.Permissions.SEND_MESSAGES: "Send Messages",
    hikari.Permissions.EMBED_LINKS: "Embed Links",
    hikari.Permissions.READ_MESSAGE_HISTORY: "Read Message History",
    hikari.Permissions.CREATE_PUBLIC_THREADS: "Create Public Threads",
    hikari.Permissions.SEND_MESSAGES_IN_THREADS: "Send Messages in Threads",
    hikari.Permissions.MANAGE_THREADS: "Manage Threads",
}


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    bot_permissions: hikari.Permissions


@dataclass(frozen=True)
class Role:
    id: int
    name: str


# "Check again" fetches anew only if the last lookup
# is at least this old to avoid rate limits
REFRESH_AFTER_SECONDS = 15
# The longest a page or save waits on Discord before saying it didn't respond
DISCORD_TIMEOUT_SECONDS = 15


async def guild_channels(guild_id: int) -> dict[int, Channel]:
    """The guild's text channels, in Discord's order, with the bot's permissions.

    Raises one of ``DISCORD_ERRORS`` if Discord fails or can't be reached.
    """
    return (await get_guild_channels_and_roles(guild_id))[0]


async def guild_roles(guild_id: int) -> dict[int, Role]:
    """The guild's roles, highest first, without @everyone. Same cache as channels."""
    return (await get_guild_channels_and_roles(guild_id))[1]


_bot_user_ids: dict[str, int] = {}


async def get_current_bot_user_id(rest: hikari.api.RESTClient) -> int:
    """The token's own bot, so custom instances check themselves and not the main bot."""
    if constants.BOT_TOKEN not in _bot_user_ids:
        _bot_user_ids[constants.BOT_TOKEN] = int((await rest.fetch_my_user()).id)

    return _bot_user_ids[constants.BOT_TOKEN]


async def get_guild_channels_and_roles(
    guild_id: int,
) -> tuple[dict[int, Channel], dict[int, Role]]:
    cache_key = f"dashboard:guild_lookup:{guild_id}"
    cached = await DISCORD_OAUTH.cache_get(cache_key)
    if cached is not None:
        assert isinstance(cached, dict)
        return (
            {
                c[0]: Channel(c[0], c[1], hikari.Permissions(c[2]))
                for c in cached["channels"]
            },
            {r[0]: Role(r[0], r[1]) for r in cached["roles"]},
        )

    # hikari waits out a rate limit of up to five minutes: don't hold the page.
    async with (
        asyncio.timeout(DISCORD_TIMEOUT_SECONDS),
        constants.DISCORD_REST_CLIENT.acquire(
            constants.BOT_TOKEN, hikari.TokenType.BOT
        ) as rest,
    ):
        channels = await rest.fetch_guild_channels(guild_id)
        roles = {role.id: role for role in await rest.fetch_roles(guild_id)}
        me = await rest.fetch_member(guild_id, await get_current_bot_user_id(rest))

    text_channels = {
        int(c.id): Channel(
            int(c.id), c.name or "unknown", get_permissions_in(c, roles, me)
        )
        for c in sorted(
            filter(lambda c: c.type == TEXT_CHANNEL, channels), key=lambda c: c.position
        )
    }
    pingable_roles = {
        int(r.id): Role(int(r.id), r.name)
        for r in sorted(roles.values(), key=lambda r: r.position, reverse=True)
        if r.id != guild_id  # @everyone isn't pinged with a role mention
    }
    await DISCORD_OAUTH.cache_set(
        cache_key,
        {
            "channels": [
                [c.id, c.name, int(c.bot_permissions)] for c in text_channels.values()
            ],
            "roles": [[r.id, r.name] for r in pingable_roles.values()],
        },
        ex=timedelta(seconds=REFRESH_AFTER_SECONDS),
    )
    return text_channels, pingable_roles


def get_permissions_in(
    channel: hikari.PermissibleGuildChannel,
    roles: dict[hikari.Snowflake, hikari.Role],
    member: hikari.Member,
) -> hikari.Permissions:
    """The member's effective permissions in a channel (Discord's documented order)."""
    everyone_id = channel.guild_id
    perms = roles[everyone_id].permissions
    for role_id in member.role_ids:
        if role_id in roles:
            perms |= roles[role_id].permissions

    if perms & hikari.Permissions.ADMINISTRATOR:
        return hikari.Permissions.all_permissions()

    overwrites = channel.permission_overwrites
    # hikari puts @everyone in role_ids too: its overwrite has a layer of its own.
    role_overwrites = [
        overwrites[r] for r in member.role_ids if r != everyone_id and r in overwrites
    ]
    layers = [
        (overwrites[everyone_id],) if everyone_id in overwrites else (),
        role_overwrites,  # all of the member's roles apply together
        (overwrites[member.id],) if member.id in overwrites else (),
    ]
    for layer in layers:
        deny = allow = hikari.Permissions.NONE
        for overwrite in layer:
            deny |= overwrite.deny
            allow |= overwrite.allow

        perms = (perms & ~deny) | allow

    return perms


@dataclass(frozen=True)
class AttentionItem:
    # User needs to fix something
    title: str
    detail: str
    action: str
    section: str | None = None  # a settings popup to open
    href: str | None = None  # or a link
    is_setup: bool = False


# The settings popup that fixes each problem (web/templates/guilds/settings/sections/).
SETUP_POPUPS = {
    "suggestions_channel": "suggestions",
    "log_channel": "resolved",
    "queue_channel": "queue",
}
CHANNEL_POPUPS = {
    "suggestions_channel_id": "suggestions",
    "log_channel_id": "resolved",
    "queued_suggestion_channel_id": "queue",
    "queued_suggestion_log_channel_id": "queue",
    "update_channel_id": "messages",
}


def configured_channels_in_use(
    gc: GuildConfigs,
) -> list[tuple[str, str, hikari.Permissions]]:
    """(column, label, permissions the bot needs) for each channel in use."""
    threads = hikari.Permissions.NONE
    if gc.threads_for_suggestions:
        threads = THREADS | (
            LOCK_THREADS if gc.auto_archive_threads else hikari.Permissions.NONE
        )

    out = [("suggestions_channel_id", "suggestions", POSTING | threads)]
    if not gc.keep_logs:
        out.append(("log_channel_id", "log", POSTING))

    if gc.uses_suggestion_queue and not gc.virtual_suggestions_queue:
        out.append(("queued_suggestion_channel_id", "queue", POSTING))

    if gc.uses_suggestion_queue:
        out.append(("queued_suggestion_log_channel_id", "rejected queue log", POSTING))

    out.append(("update_channel_id", "bot updates", ANNOUNCING))
    return out


async def attention_items(
    gc: GuildConfigs, channels: dict[int, Channel] | None
) -> list[AttentionItem]:
    """Setup gaps, then channel problems, then recent errors.

    ``channels`` is None when Discord couldn't be reached; channel problems
    are then skipped rather than reported.
    """
    items = [
        AttentionItem(
            *SETUP_PROBLEMS[key],
            "Choose channel",
            section=SETUP_POPUPS[key],
            is_setup=True,
        )
        for key in sorted(get_setup_problems(gc), key=list(SETUP_PROBLEMS).index)
    ]
    if channels is not None:
        items += generate_channel_problems_to_fix(gc, channels)

    count, latest = await recent_errors(gc.guild_id)
    if latest is not None:
        command = f"/{latest.command_name}" if latest.command_name else "A command"
        commands = "command" if count == 1 else "commands"
        items.append(
            AttentionItem(
                f"{count} failed {commands} in the last 7 days",
                f"Most recent: {command}, {humanize.naturaltime(latest.created_at)} ago. If it keeps "
                f"happening, share error ID {latest.id} with support.",
                "Get help",
                href=SUPPORT_URL,
            )
        )

    return items


def generate_channel_problems_to_fix(
    gc: GuildConfigs, current_guild_channels: dict[int, Channel]
) -> list[AttentionItem]:
    items = []
    for column, label, perms_needed in configured_channels_in_use(gc):
        channel_id = getattr(gc, column)
        if channel_id is None:
            # Seemingly not set yet
            continue

        channel = current_guild_channels.get(channel_id)
        if channel is None:
            items.append(
                AttentionItem(
                    f"The {label} channel is missing",
                    "It was deleted, or isn't a text channel. Choose another.",
                    "Choose channel",
                    section=CHANNEL_POPUPS[column],
                )
            )

        elif missing := perms_needed & ~channel.bot_permissions:
            names = ", ".join(n for flag, n in PERMISSION_NAMES.items() if missing & flag)
            items.append(
                AttentionItem(
                    f"The bot can't use #{channel.name} properly",
                    f"It's missing {names}.",
                    "How to fix",
                    href=PERMISSIONS_HELP_URL,
                )
            )

    return items


async def recent_errors(guild_id: int) -> tuple[int, InternalErrors | None]:
    """How many errors this guild had in the last 7 days, and the latest."""
    since = datetime.datetime.now(datetime.UTC) - timedelta(days=7)
    where = (
        (InternalErrors.guild_id == guild_id)
        & (InternalErrors.created_at >= since)
        & (InternalErrors.has_been_fixed.eq(False))  # noqa: FBT003
    )
    count = await InternalErrors.count().where(where)
    if not count:
        return 0, None

    latest = await (
        InternalErrors.objects()
        .where(where)
        .order_by(InternalErrors.created_at, ascending=False)
        .first()
    )
    return count, latest


def get_settings_summaries(
    gc: GuildConfigs, channels: dict[int, Channel] | None
) -> dict[str, str]:
    """One line per settings popup, keyed by section id."""

    def channel(channel_id: int | None) -> str:
        return channel_name(channels, channel_id)

    # Suggestions
    if gc.suggestions_channel_id is None:
        suggestions = "Not set up yet"
    else:
        threads = "threads on" if gc.threads_for_suggestions else "no threads"
        suggestions = f"{channel(gc.suggestions_channel_id)} · {threads}"

    # Resolution
    if gc.keep_logs:
        resolved = "Kept in the suggestions channel"
    else:
        resolved = (
            "No log channel chosen"
            if gc.log_channel_id is None
            else f"Moved to {channel(gc.log_channel_id)}"
        )

    if gc.allow_anonymous_moderators:
        resolved += " · anonymous moderators"

    # Queue
    if not gc.uses_suggestion_queue:
        queue = "Off"

    elif gc.virtual_suggestions_queue:
        queue = "On, reviewed with /queue view"

    else:
        queue = (
            "On, but no queue channel chosen"
            if gc.queued_suggestion_channel_id is None
            else f"On, in {channel(gc.queued_suggestion_channel_id)}"
        )

    try:
        language = language_as_word(gc.primary_language_raw)
    except KeyError:
        language = gc.primary_language_raw

    dms = "off" if gc.generic_dm_messages_disabled else "on"

    return {
        "suggestions": suggestions,
        "resolved": resolved,
        "queue": queue,
        "messages": f"{language} · DMs {dms}",
    }


def channel_name(channels: dict[int, Channel] | None, channel_id: int | None) -> str:
    """'#name', or why there's no name: none chosen, Discord didn't answer, or gone."""
    if channel_id is None:
        return "no channel"

    if channels is None:
        return "a saved channel"

    found = channels.get(channel_id)
    return f"#{found.name}" if found else "a missing channel"


def queue_hint(gc: GuildConfigs, channels: dict[int, Channel] | None) -> str:
    """Where moderators review queued Suggestions."""
    if gc.virtual_suggestions_queue or gc.queued_suggestion_channel_id is None:
        return "Review them with /queue view in Discord."

    return f"Review them in {channel_name(channels, gc.queued_suggestion_channel_id)}."
