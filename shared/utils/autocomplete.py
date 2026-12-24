from typing import Literal

from redis.commands.search.suggestion import Suggestion

from web.constants import REDIS_CLIENT


async def delete_autocomplete_cache_sid(suggestion_id: str, guild_id: int) -> None:
    """Deletes the autocomplete cache sid from all caches."""
    index = [
        "shared_sid_autocomplete_index",
        "queue_sid_autocomplete_index",
        "suggestion_sid_autocomplete_index",
    ]
    for idx in index:
        await REDIS_CLIENT.ft(idx).sugdel(
            f"ac:{guild_id}:{idx}", suggestion_id
        )  # ty:ignore[invalid-await]


async def cache_sid_in_autocomplete(
    *,
    guild_id: int,
    suggestion_id: str,
    index: Literal[
        "shared_sid_autocomplete_index",
        "queue_sid_autocomplete_index",
        "suggestion_sid_autocomplete_index",
    ],
):
    await REDIS_CLIENT.ft(index).sugadd(
        f"ac:{guild_id}:{index}", Suggestion(string=suggestion_id)
    )


async def get_sid_autocomplete_for_guild(
    *,
    guild_id: int,
    search: str,
    index: Literal[
        "shared_sid_autocomplete_index",
        "queue_sid_autocomplete_index",
        "suggestion_sid_autocomplete_index",
    ],
    max_return: int = 20,
) -> list[str]:
    results = await REDIS_CLIENT.ft(index).sugget(
        f"ac:{guild_id}:{index}", search, num=max_return
    )
    return [r.string for r in results]


async def get_guild_ids_with_autocomplete() -> set[int]:
    """Every guild_id which currently has sIDs cached."""
    return {
        # Keys look like ac:<guild_id>:<index>
        int(key.split(b":")[1])
        async for key in REDIS_CLIENT.scan_iter("ac:*", count=1000)
    }


async def replace_autocomplete_for_guilds(
    guilds: dict[int, tuple[list[str], list[str]]],
) -> None:
    """Swap each guild's cached sIDs for exactly the ones given.

    Maps guild_id to (suggestion sIDs, queued suggestion sIDs).

    Runs as one transaction, so nobody sees autocomplete half filled and
    any sIDs that are no longer valid are dropped.
    """
    async with REDIS_CLIENT.pipeline(transaction=True) as pipe:
        for guild_id, (suggestion_ids, queued_suggestion_ids) in guilds.items():
            suggestion_key = f"ac:{guild_id}:suggestion_sid_autocomplete_index"
            queue_key = f"ac:{guild_id}:queue_sid_autocomplete_index"
            shared_key = f"ac:{guild_id}:shared_sid_autocomplete_index"

            pipe.unlink(suggestion_key, queue_key, shared_key)
            for sid in suggestion_ids:
                pipe.execute_command("FT.SUGADD", suggestion_key, sid, 1)
                pipe.execute_command("FT.SUGADD", shared_key, sid, 1)

            for sid in queued_suggestion_ids:
                pipe.execute_command("FT.SUGADD", queue_key, sid, 1)
                pipe.execute_command("FT.SUGADD", shared_key, sid, 1)

        await pipe.execute()
