"""edit_suggestion_message renders the suggestion as it is when the job runs."""

import inspect
import time
from unittest.mock import AsyncMock, Mock

import hikari
import pytest
from freezegun import freeze_time

from bot.tables import InternalErrors
from shared.saq import suggestions as suggestions_jobs
from shared.tables import Suggestions, SuggestionStateEnum
from shared.utils import configs

GUILD_ID = 23456
USER_ID = 12345


async def make_suggestion(sid: str, state: SuggestionStateEnum) -> Suggestions:
    suggestion = Suggestions(
        guild_configuration=await configs.ensure_guild_config(GUILD_ID),
        user_configuration=await configs.ensure_user_config(USER_ID),
        suggestion="test",
        author_display_name="Skelmis",
        state_raw=state.value,
        sID=sid,
        channel_id=1,
        message_id=2,
    )
    await suggestion.save()
    return suggestion


@pytest.fixture
def as_components(monkeypatch) -> AsyncMock:
    """Capture how the message would be rendered; conftest's mock client edits it."""
    rendered = AsyncMock(return_value=[])
    monkeypatch.setattr(Suggestions, "as_components", rendered)
    return rendered


async def run_edit(
    sid: str, *, exclude_buttons: bool, as_resolved: bool, attempt: int = 1
) -> None:
    # The undecorated job: the tracing wrapper needs a real SAQ job.
    await inspect.unwrap(suggestions_jobs.edit_suggestion_message)(
        {"job": Mock(update=AsyncMock())},
        suggestion_id=sid,
        guild_id=GUILD_ID,
        exclude_buttons=exclude_buttons,
        as_resolved=as_resolved,
        attempt=attempt,
    )


async def test_an_edit_queued_before_resolving_renders_it_resolved(
    as_components,
) -> None:
    """A vote's edit (buttons, not resolved) that runs after a resolve."""
    await make_suggestion("edit0001", SuggestionStateEnum.APPROVED)

    await run_edit("edit0001", exclude_buttons=False, as_resolved=False)

    kwargs = as_components.await_args_list[-1].kwargs
    assert kwargs["exclude_buttons"] is True
    assert kwargs["as_resolved"] is True


async def test_a_pending_suggestion_keeps_its_buttons(as_components) -> None:
    await make_suggestion("edit0002", SuggestionStateEnum.PENDING)

    await run_edit("edit0002", exclude_buttons=False, as_resolved=False)

    kwargs = as_components.await_args_list[-1].kwargs
    assert kwargs["exclude_buttons"] is False
    assert kwargs["as_resolved"] is False


async def test_a_permission_error_is_recorded_for_the_guild(
    as_components, discord_rest, monkeypatch
) -> None:
    """The dashboard home lists a guild's recent internal errors under Needs attention."""
    monkeypatch.setattr(suggestions_jobs, "enqueue_traced", AsyncMock())
    discord_rest.edit_message.side_effect = hikari.ForbiddenError(
        url="https://example.com", headers={}, raw_body=b"", message="test"
    )
    await make_suggestion("edit0003", SuggestionStateEnum.PENDING)

    await run_edit("edit0003", exclude_buttons=False, as_resolved=False)

    errors = await InternalErrors.objects().where(InternalErrors.guild_id == GUILD_ID)
    assert len(errors) == 1
    assert errors[0].error_name == "ForbiddenError"
    assert errors[0].command_name == "Suggestion Message Edit"
    assert errors[0].extra_info == "Suggestion edit0003"
    # The guild is still told, now with the error ID to quote to support.
    suggestions_jobs.enqueue_traced.assert_awaited_once()
    assert suggestions_jobs.enqueue_traced.await_args.kwargs == {
        "guild_id": GUILD_ID,
        "error_id": errors[0].id,
    }


@pytest.mark.parametrize(
    ("attempt", "retry_after", "delay"),
    [
        pytest.param(1, 10.2, 12, id="first retry"),
        pytest.param(3, 10.2, 30, id="later retries wait longer"),
        pytest.param(20, 10.2, 60, id="up to a minute"),
        pytest.param(1, 90.2, 92, id="never sooner than discord asked"),
        pytest.param(suggestions_jobs.MAX_EDIT_ATTEMPTS, 10.2, None, id="gives up"),
    ],
)
@freeze_time("2025-01-20")
async def test_a_rate_limited_edit_is_requeued(
    as_components: AsyncMock,  # noqa: ARG001
    discord_rest: AsyncMock,
    patch_saq: AsyncMock,
    attempt: int,
    retry_after: float,
    delay: int | None,
) -> None:
    discord_rest.edit_message.side_effect = hikari.RateLimitTooLongError(
        route=Mock(),
        is_global=False,
        retry_after=retry_after,
        max_retry_after=2,
        reset_at=0,
        limit=None,
        period=None,
    )
    await make_suggestion("edit0004", SuggestionStateEnum.PENDING)

    await run_edit("edit0004", exclude_buttons=False, as_resolved=False, attempt=attempt)

    if delay is None:
        patch_saq.assert_not_awaited()
        return

    patch_saq.assert_awaited_once_with(
        "edit_suggestion_message",
        suggestion_id="edit0004",
        guild_id=GUILD_ID,
        exclude_buttons=False,
        as_resolved=False,
        attempt=attempt + 1,
        scheduled=time.time() + delay,
        meta={"otel": {}},
    )
