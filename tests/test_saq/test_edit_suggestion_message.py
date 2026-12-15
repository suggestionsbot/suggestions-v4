"""edit_suggestion_message renders the suggestion as it is when the job runs."""

import inspect
from unittest.mock import AsyncMock, Mock

import pytest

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


async def run_edit(sid: str, *, exclude_buttons: bool, as_resolved: bool) -> None:
    # The undecorated job: the tracing wrapper needs a real SAQ job.
    await inspect.unwrap(suggestions_jobs.edit_suggestion_message)(
        {"job": Mock(update=AsyncMock())},
        suggestion_id=sid,
        guild_id=GUILD_ID,
        exclude_buttons=exclude_buttons,
        as_resolved=as_resolved,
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
