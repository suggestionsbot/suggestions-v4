"""populate_sid_autocomplete makes autocomplete match the database."""

import inspect

import fakeredis
import pytest

from shared.saq import suggestions as suggestions_jobs
from shared.tables import (
    QueuedSuggestions,
    QueuedSuggestionStateEnum,
    Suggestions,
    SuggestionStateEnum,
)
from shared.utils import autocomplete, configs
from tests import fake_autocomplete

GUILD_ID = 23456
OTHER_GUILD_ID = 34567
USER_ID = 12345
SUGGESTIONS = "suggestion_sid_autocomplete_index"
QUEUE = "queue_sid_autocomplete_index"
SHARED = "shared_sid_autocomplete_index"


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeAsyncRedis:
    fake_autocomplete.install()
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(autocomplete, "REDIS_CLIENT", client)
    return client


async def make_suggestion(
    sid: str,
    guild_id: int = GUILD_ID,
    state: SuggestionStateEnum = SuggestionStateEnum.PENDING,
) -> None:
    await Suggestions(
        guild_configuration=await configs.ensure_guild_config(guild_id),
        user_configuration=await configs.ensure_user_config(USER_ID),
        suggestion="test",
        author_display_name="Skelmis",
        state_raw=state.value,
        sID=sid,
    ).save()


async def make_queued_suggestion(
    sid: str,
    guild_id: int = GUILD_ID,
    state: QueuedSuggestionStateEnum = QueuedSuggestionStateEnum.PENDING,
) -> None:
    await QueuedSuggestions(
        guild_configuration=await configs.ensure_guild_config(guild_id),
        user_configuration=await configs.ensure_user_config(USER_ID),
        suggestion="test",
        author_display_name="Skelmis",
        state_raw=state.value,
        sID=sid,
    ).save()


async def cache(sid: str, guild_id: int = GUILD_ID) -> None:
    """Puts a sID in every index, the same way the bot does."""
    for index in (SUGGESTIONS, QUEUE, SHARED):
        await autocomplete.cache_sid_in_autocomplete(
            guild_id=guild_id, suggestion_id=sid, index=index
        )


async def offered(index: str, guild_id: int = GUILD_ID) -> list[str]:
    """What a user sees after typing "sid", which every sID here starts with.

    Sorted as redis picks its own order.
    """
    return sorted(
        await autocomplete.get_sid_autocomplete_for_guild(
            guild_id=guild_id, search="sid", index=index
        )
    )


async def run_job() -> None:
    # The undecorated job: the tracing wrapper needs a real SAQ job.
    await inspect.unwrap(suggestions_jobs.populate_sid_autocomplete)({})


async def test_autocomplete_matches_the_database() -> None:
    """Missing sIDs are added, cleared ones are not, and guilds don't mix."""
    await make_suggestion("sid-approved", state=SuggestionStateEnum.APPROVED)
    await make_suggestion("sid-cleared", state=SuggestionStateEnum.CLEARED)
    await make_suggestion("sid-pending")
    await make_queued_suggestion("sid-queued")
    await make_queued_suggestion(
        "sid-queued-cleared", state=QueuedSuggestionStateEnum.CLEARED
    )
    await make_suggestion("sid-other", guild_id=OTHER_GUILD_ID)

    await run_job()

    assert await offered(SUGGESTIONS) == ["sid-approved", "sid-pending"]
    assert await offered(QUEUE) == ["sid-queued"]
    assert await offered(SHARED) == ["sid-approved", "sid-pending", "sid-queued"]
    assert await offered(SHARED, OTHER_GUILD_ID) == ["sid-other"]


async def test_stale_sids_are_removed(redis: fakeredis.FakeAsyncRedis) -> None:
    """Also covers a guild which has nothing left to suggest."""
    await make_suggestion("sid-current")
    await configs.ensure_guild_config(OTHER_GUILD_ID)
    await cache("sid-stale")
    await cache("sid-stale", OTHER_GUILD_ID)

    await run_job()

    assert await offered(SUGGESTIONS) == ["sid-current"]
    assert await offered(QUEUE) == []
    assert await offered(SHARED) == ["sid-current"]
    assert await redis.keys(f"ac:{OTHER_GUILD_ID}:*") == []


async def test_guilds_not_in_the_database_are_removed(
    redis: fakeredis.FakeAsyncRedis,
) -> None:
    await make_suggestion("sid-current")
    await cache("sid-leftover", OTHER_GUILD_ID)
    await redis.set("unrelated", "keep")

    await run_job()

    assert await redis.keys(f"ac:{OTHER_GUILD_ID}:*") == []
    assert await offered(SHARED) == ["sid-current"]
    assert await redis.get("unrelated") == b"keep"


async def test_a_guild_joining_during_the_run_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It isn't in the guilds we read, but that doesn't make it a leftover."""
    await make_suggestion("sid-current")
    rebuild = suggestions_jobs.rebuild_current_autocomplete_state

    async def rebuild_as_guild_joins(guild_configs: list) -> None:
        await rebuild(guild_configs)
        await cache("sid-new", OTHER_GUILD_ID)

    monkeypatch.setattr(
        suggestions_jobs, "rebuild_current_autocomplete_state", rebuild_as_guild_joins
    )

    await run_job()

    assert await offered(SHARED, OTHER_GUILD_ID) == ["sid-new"]


async def test_every_batch_is_rebuilt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Five guilds in twos, so the last batch is only part full."""
    monkeypatch.setattr(suggestions_jobs, "AUTOCOMPLETE_GUILDS_PER_BATCH", 2)
    rebuild = suggestions_jobs.rebuild_current_autocomplete_state
    batch_sizes: list[int] = []

    async def record_batch(guild_configs: list) -> None:
        batch_sizes.append(len(guild_configs))
        await rebuild(guild_configs)

    monkeypatch.setattr(
        suggestions_jobs, "rebuild_current_autocomplete_state", record_batch
    )
    for guild_id in range(1, 6):
        await make_suggestion(f"sid-{guild_id}", guild_id=guild_id)

    await run_job()

    for guild_id in range(1, 6):
        assert await offered(SHARED, guild_id) == [f"sid-{guild_id}"]
    assert batch_sizes == [2, 2, 1]


async def test_removing_a_sid() -> None:
    """Used when a suggestion is cleared, or couldn't be created."""
    await cache("sid-keep")
    await cache("sid-remove")

    await autocomplete.delete_autocomplete_cache_sid("sid-remove", GUILD_ID)

    for index in (SUGGESTIONS, QUEUE, SHARED):
        assert await offered(index) == ["sid-keep"]
