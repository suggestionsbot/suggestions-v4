import asyncio
from opentelemetry import trace

from shared.saq.worker import SAQ_QUEUE, traced_task, enqueue_traced
import logging
import math
import time
from datetime import timedelta
from itertools import batched

import commons
import hikari
from saq.types import Context

from bot import constants as b_constants
from shared.utils import query_helpers, configs
from shared.tables import (
    GuildConfigs,
    Suggestions,
    QueuedSuggestions,
    SuggestionStateEnum,
    QueuedSuggestionStateEnum,
    SuggestionButtons,
)
from shared.utils.autocomplete import (
    get_guild_ids_with_autocomplete,
    replace_autocomplete_for_guilds,
)
from shared.utils.configs import ensure_guild_config
from web import constants

log = logging.getLogger(__name__)

# Each batch is held in memory, and Redis waits while it applies one
AUTOCOMPLETE_GUILDS_PER_BATCH = 50

MAX_EDIT_ATTEMPTS = 30


async def queue_suggestion_edit(
    suggestion_id: str,
    guild_id: int,
    exclude_buttons: bool = False,
    as_resolved: bool = False,
    delay: int = 10,
    attempt: int = 1,
) -> None:
    redis_key = f"saq:queue_suggestion_edit:{suggestion_id}"
    result = await constants.REDIS_CLIENT.set(
        redis_key, suggestion_id, nx=True, ex=timedelta(seconds=delay - 1)
    )
    if result is None:
        # There is already a queued edit
        return

    await enqueue_traced(
        SAQ_QUEUE,
        "edit_suggestion_message",
        suggestion_id=suggestion_id,
        guild_id=guild_id,
        exclude_buttons=exclude_buttons,
        as_resolved=as_resolved,
        attempt=attempt,
        scheduled=time.time() + delay,
    )


async def queue_sticky_button_edit(
    channel_id: int,
    guild_id: int,
) -> None:
    redis_key = f"saq:queue_sticky_button_edit:{channel_id}"
    result = await constants.REDIS_CLIENT.set(
        redis_key, channel_id, nx=True, ex=timedelta(seconds=9)
    )
    if result is None:
        # There is already a queued edit
        return

    await enqueue_traced(
        SAQ_QUEUE,
        "sticky_button_edit",
        channel_id=channel_id,
        guild_id=guild_id,
        scheduled=time.time() + 10,
    )


@traced_task
async def sticky_button_edit(  # noqa: C901
    ctx: Context,
    channel_id: int,
    guild_id: int,
) -> None:
    span = trace.get_current_span()
    if span.get_span_context().is_valid:
        span.set_attribute("interaction.guild.id", guild_id)

    guild_config = await configs.ensure_guild_config(guild_id)
    suggestion_buttons: list[SuggestionButtons] = (
        await SuggestionButtons.fetch_sticky_buttons_for_channel(
            channel_id=channel_id, guild_configuration=guild_config
        )
    )
    if not suggestion_buttons:
        log.debug("No buttons to update")
        return

    # These are all sticky and we should therefore update something
    list_of_message_ids: set[int] = {sb.message_id for sb in suggestion_buttons}

    async with constants.DISCORD_REST_CLIENT.acquire(
        constants.BOT_TOKEN, hikari.TokenType.BOT
    ) as client:
        await ctx["job"].update()
        try:
            iterator = client.fetch_messages(channel_id).limit(1)
            async for message in iterator:
                if message.id in list_of_message_ids:
                    log.debug(
                        "The latest message is still a suggestion button, early return"
                    )
                    return

        except hikari.ForbiddenError:
            log.error("Missing permissions to fetch message history")
            return
        except hikari.NotFoundError:
            log.error("Couldn't find channel to lookup message in?")
            return

        # Need to edit at this point
        # Note if multiple 'sticky' messages exist then that's annoying
        # but if it's what the user wants...
        for button in suggestion_buttons:
            await asyncio.sleep(3)  # Hello rate limits
            try:
                await client.delete_message(channel_id, button.message_id)
            except hikari.ForbiddenError:
                log.error("Missing permissions to delete button message")
                return
            except hikari.NotFoundError:
                log.error("Couldn't find the button to delete, continuing")

            components = await button.build_suggestion_button(guild_config)
            try:
                message = await client.create_message(channel_id, components=components)
                button.message_id = message.id
                await button.save()
            except hikari.ForbiddenError:
                log.error("Missing permissions to send new message to channel")
                return
            except hikari.NotFoundError:
                log.error("Couldn't find channel to lookup to send?")
                return


@traced_task
async def edit_suggestion_message(
    ctx: Context,
    suggestion_id: str,
    guild_id: int,
    exclude_buttons: bool,
    as_resolved: bool,
    attempt: int = 1,
) -> None:
    span = trace.get_current_span()
    if span.get_span_context().is_valid:
        span.set_attribute("suggestion.id", suggestion_id)
        span.set_attribute("interaction.guild.id", guild_id)

    suggestion = await Suggestions.fetch_suggestion(suggestion_id, guild_id)
    if suggestion is None:
        log.error(
            "Suggestion was none when attempting to edit",
            extra={"suggestion.id": suggestion_id},
        )
        return

    if suggestion.channel_id is None or suggestion.message_id is None:
        log.error(
            "Suggestion channel or message id was none when attempting to edit",
            extra={
                "suggestion.id": suggestion_id,
                "suggestion.channel.id": suggestion.channel_id,
                "suggestion.message.id": suggestion.message_id,
            },
        )
        return

    # queue_suggestion_edit() drops an edit while one is queued, so this job may
    # carry the flags of an edit queued before the suggestion was resolved (a
    # vote, or a note, just before it). Render it as it is now: once resolved, it
    # never gets its vote buttons back.
    if suggestion.state in SuggestionStateEnum.get_resolved_states():
        exclude_buttons = as_resolved = True

    async with constants.DISCORD_REST_CLIENT.acquire(
        constants.BOT_TOKEN, hikari.TokenType.BOT
    ) as client:
        await ctx["job"].update()
        guild_config = await ensure_guild_config(suggestion.guild_id)
        components = await suggestion.as_components(
            guild_config=guild_config,
            locale=guild_config.primary_language,
            rest=client,
            localisations=b_constants.LOCALISATIONS,
            exclude_buttons=exclude_buttons,
            as_resolved=as_resolved,
        )

        try:
            async with constants.DISCORD_EDIT_REST_CLIENT.acquire(
                constants.BOT_TOKEN, hikari.TokenType.BOT
            ) as edit_client:
                await edit_client.edit_message(
                    suggestion.channel_id,
                    suggestion.message_id,
                    components=components,
                    # This must be set to None to clear old embeds
                    # to ensure we remain backwards compatible
                    embeds=None,
                )

        except hikari.RateLimitTooLongError as e:
            if attempt >= MAX_EDIT_ATTEMPTS:
                log.error(
                    "Gave up editing a rate limited suggestion",
                    extra={"suggestion.id": suggestion_id},
                )
                return

            # Free the worker slot, otherwise one busy channel delays every guild
            await queue_suggestion_edit(
                suggestion_id=suggestion_id,
                guild_id=guild_id,
                exclude_buttons=exclude_buttons,
                as_resolved=as_resolved,
                delay=max(min(10 * attempt, 60), math.ceil(e.retry_after) + 1),
                attempt=attempt + 1,
            )

        except hikari.NotFoundError:
            log.error(
                "Suggestion was not found when attempting to edit",
                extra={"suggestion.id": suggestion_id},
            )
        except hikari.ForbiddenError as e:
            from bot.tables import InternalErrors

            log.error(
                "Encountered ForbiddenError when attempting to edit suggestion",
                extra={
                    "suggestion.id": suggestion_id,
                    "traceback": commons.exception_as_string(e),
                },
            )
            # So it shows on the guild's dashboard home under "Needs attention".
            internal_error = await InternalErrors.persist_error(
                e,
                command_name="Suggestion Message Edit",
                guild_id=guild_config.guild_id,
                extra_info=f"Suggestion {suggestion_id}",
            )
            await enqueue_traced(
                SAQ_QUEUE,
                "notify_guild_of_missing_suggestion_permissions",
                guild_id=guild_config.guild_id,
                error_id=internal_error.id,
            )


async def rebuild_current_autocomplete_state(guild_configs: list[GuildConfigs]) -> None:
    """Makes autocomplete match the database for these guilds."""
    sids: dict[int, tuple[list[str], list[str]]] = {
        guild_config.id: ([], []) for guild_config in guild_configs
    }
    sources = (
        (Suggestions, SuggestionStateEnum.CLEARED),
        (QueuedSuggestions, QueuedSuggestionStateEnum.CLEARED),
    )
    for position, (table, cleared_state) in enumerate(sources):
        # Dont add cleared suggestions to autocomplete
        rows = (
            await table.select(table.sID, table.guild_configuration)
            .where(table.guild_configuration.is_in(list(sids)))
            .where(table.state_raw != cleared_state.value)
        )
        for row in rows:
            sids[row["guild_configuration"]][position].append(row["sID"])

    await replace_autocomplete_for_guilds(
        {guild_config.guild_id: sids[guild_config.id] for guild_config in guild_configs}
    )


@traced_task
async def populate_sid_autocomplete(_: Context) -> None:
    """Makes autocomplete match the database for every guild.

    The bot adds sids on creation and removes them on clear. This is the
    catch all for anything that misses: stale sids go, missing ones are added.

    Swaps guilds in batches so autocomplete keeps working while this runs.
    """
    # Must be read before the guilds, otherwise a guild that joins while this
    # runs looks like a leftover and loses its autocomplete
    leftover_guild_ids = await get_guild_ids_with_autocomplete()

    batch: list[GuildConfigs] = []
    async for guild_config in query_helpers.iterate_over_table(GuildConfigs):
        leftover_guild_ids.discard(guild_config.guild_id)
        batch.append(guild_config)
        if len(batch) >= AUTOCOMPLETE_GUILDS_PER_BATCH:
            await rebuild_current_autocomplete_state(batch)
            batch = []

    if batch:
        await rebuild_current_autocomplete_state(batch)

    # Whatever remains is cached but no longer in the database
    for guild_ids in batched(
        leftover_guild_ids, AUTOCOMPLETE_GUILDS_PER_BATCH, strict=False
    ):
        await replace_autocomplete_for_guilds(
            {guild_id: ([], []) for guild_id in guild_ids}
        )


async def test_message_send(_):
    async with constants.DISCORD_REST_CLIENT.acquire(
        constants.BOT_TOKEN, hikari.TokenType.BOT
    ) as client:
        await client.create_message(1459693890662830102, "SAQ works as expected")
