"""A guild is told about a failed suggestion edit with the error ID to quote."""

import inspect

import pytest
import redis.asyncio as aioredis

from bot.tables import InternalErrors
from shared.saq import error_propagation
from shared.utils import configs

GUILD_ID = 34567


async def notify(error_id: str | None) -> None:
    # The undecorated job: the tracing wrapper needs a real SAQ job.
    await inspect.unwrap(
        error_propagation.notify_guild_of_missing_suggestion_permissions
    )({}, guild_id=GUILD_ID, error_id=error_id)


@pytest.mark.usefixtures("redis_client")
async def test_the_updates_channel_message_shows_the_error_id(discord_rest) -> None:
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.update_channel_id = 1
    await guild_config.save()

    internal_error = await InternalErrors.persist_error(
        "Forbidden", command_name="Suggestion Message Edit", guild_id=GUILD_ID
    )

    await notify(internal_error.id)

    embed = discord_rest.create_message.await_args.kwargs["embed"]
    assert embed.footer.text == f"Error ID {internal_error.id}"


async def test_the_vote_fallback_holds_the_error_id(
    discord_rest, redis_client: aioredis.Redis
) -> None:
    """No updates channel: the next voter is told, so the ID waits in Redis."""
    await configs.ensure_guild_config(GUILD_ID)

    await notify("abc-123")

    discord_rest.create_message.assert_not_awaited()
    stored = await redis_client.get(f"errors:missing_suggestion_perms:{GUILD_ID}")
    assert stored in ("abc-123", b"abc-123")
