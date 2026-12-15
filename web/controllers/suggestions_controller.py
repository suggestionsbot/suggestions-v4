"""Web views of suggestions: the guild list, and pages laid out like the bot's embed."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Annotated, cast
from urllib.parse import parse_qsl, urlencode

import hikari
import httpx
from commons import async_util
from litestar import Controller, Request, get, post
from litestar.datastructures import MultiDict, State
from litestar.exceptions import NotAuthorizedException, NotFoundException
from litestar.params import Parameter
from litestar.response import Redirect, Template

from bot.constants import LOCALISATIONS, MAX_CONTENT_LENGTH
from bot.extensions import notes
from bot.utils.users import fetch_user_avatar
from shared.tables import (
    QueuedSuggestions,
    QueuedSuggestionStateEnum,
    Suggestions,
)
from shared.tables.suggestion import ResolveOutcome, ResolveResult, SuggestionStateEnum
from web import constants
from web.guards import (
    ensure_guild_id_is_digits,
    ensure_sid_has_no_nul,
    ensure_user_has_manage_permissions,
    ensure_user_is_in_guild,
    user_can_manage_guild,
)
from web.guild_home import DISCORD_ERRORS, DISCORD_TIMEOUT_SECONDS
from web.guild_settings import DISCORD_DOWN, form_text
from web.middleware import EnsureAuth
from web.tables import OAuthEntry, Users
from web.util import alert, html_template
from web.util.suggestion_display import person, timestamp
from web.util.suggestion_list import (
    DEFAULT_SORT,
    FILTER_STATES,
    MAX_QUERY_LENGTH,
    MIN_QUERY_LENGTH,
    PANEL_TEXT_LENGTH,
    ListFilters,
    fetch_list_page,
    note_hash,
    refresh_cached_lists,
    resolutions,
    shorten,
    sorts_for,
    voting_display,
)

logger = logging.getLogger(__name__)

__all__ = ("SuggestionController", "person", "timestamp")


async def avatar_url(user_id: int | None) -> str | None:
    if user_id is None:
        return None

    async with constants.DISCORD_REST_CLIENT.acquire(
        constants.BOT_TOKEN, hikari.TokenType.BOT
    ) as client:
        try:
            url = await fetch_user_avatar(user_id, rest=client)
        except (hikari.HTTPError, httpx.HTTPError):
            return None
    return None if url is None else str(url)


async def submitter(author_display_name: str | None) -> dict:
    """The embed's author: person(), plus their avatar."""
    # "Anonymous" has no mention or user id, so it also gets no avatar, as in Discord.
    author = person(author_display_name)
    author["avatar_url"] = await avatar_url(author["user_id"])
    return author


async def suggestion_context(suggestion: Suggestions) -> dict:
    """Everything templates/guilds/suggestions/suggestion_embed.jinja needs."""
    up_votes, down_votes, neutral_votes = await suggestion.vote_counts()
    return {
        "suggestion": suggestion,
        "submitter": await submitter(suggestion.author_display_name),
        "moderator": person(suggestion.moderator_note_added_by_display_text),
        "resolved_by": person(suggestion.resolved_by_display_text),
        "up_votes": up_votes,
        "down_votes": down_votes,
        "neutral_votes": neutral_votes,
        "thread_url": suggestion.thread_jump_link,
        "created": timestamp(suggestion.created_at),
        "resolved_at": timestamp(suggestion.resolved_at),
        **await voting_display(
            suggestion.guild_configuration.guild_id, suggestion.guild_configuration
        ),
    }


async def panel_context(suggestion: Suggestions) -> dict:
    """The list's side panel: the suggestion page's context, plus what its forms need.

    The panel reads the suggestion itself as ``selected.suggestion``.
    """
    return {
        **await suggestion_context(suggestion),
        "pending": suggestion.state is SuggestionStateEnum.PENDING,
        "text": shorten(suggestion.suggestion or "", PANEL_TEXT_LENGTH),
        # Sent back by the action forms to spot a change made meanwhile.
        "expected_note": note_hash(suggestion.moderator_note),
    }


async def queued_suggestion_context(suggestion: QueuedSuggestions) -> dict:
    """Everything templates/guilds/suggestions/suggestion_embed.jinja needs."""
    return {
        "suggestion": suggestion,
        "submitter": await submitter(suggestion.author_display_name),
        "resolved_by": person(suggestion.resolved_by_display_text),
        "created": timestamp(suggestion.created_at),
        "resolved_at": timestamp(suggestion.resolved_at),
        "show_neutral_vote": suggestion.guild_configuration.allow_neutral_votes,
    }


async def discord_login(request: Request) -> OAuthEntry:
    """The signed-in user's Discord login.

    Every route here runs ensure_user_is_in_guild first, which needs one, so this
    only refuses if that ever changes.
    """
    oauth_entry = await cast("Users", request.user).get_oauth_entry()
    if oauth_entry is None:
        msg = "Sign in with Discord to use this page."
        raise NotAuthorizedException(msg)

    return oauth_entry


async def current_discord_user(request: Request) -> tuple[int, str | None]:
    """(Discord user id, display name) of the signed-in user, from cached OAuth."""
    from web.controllers.oauth_controller import DISCORD_OAUTH

    oauth_entry = await discord_login(request)
    profile = await DISCORD_OAUTH.get_profile(
        oauth_entry.access_token, user_id=oauth_entry.oauth_id
    )
    return int(profile["id"]), profile.get("global_name") or profile.get("username")


async def viewer_id(request: Request) -> int:
    """The signed-in user's Discord id, which "My suggestions" filters by."""
    return (await discord_login(request)).oauth_id


async def guild_name(request: Request, guild_id: int) -> str:
    from web.controllers.oauth_controller import DISCORD_OAUTH

    oauth_entry = await discord_login(request)
    return await DISCORD_OAUTH.get_guild_name(
        oauth_entry.access_token, user_id=oauth_entry.oauth_id, guild_id=guild_id
    )


BUSY = "This suggestion is being changed right now. Try again in a moment."
NO_ANONYMOUS = (
    "This server doesn't allow anonymous moderators. Untick Act anonymously to go ahead."
)

ACTION_LOCK_SECONDS = 360
"""Only bounds a lock left behind by a crashed process: an action releases its lock
when it ends. Longer than hikari's longest rate-limit wait (five minutes), so a
resolve that Discord slows down still holds it."""


@dataclass(slots=True)
class SuggestionLock:
    guild_id: int
    sid: str
    acquired: bool
    held_by_task: bool = False
    """Set when a background task takes the lock over; it then calls release()."""

    def __bool__(self) -> bool:
        return self.acquired

    @property
    def key(self) -> str:
        return f"web:suggestion-action:{self.guild_id}:{self.sid}"

    async def release(self) -> None:
        await constants.REDIS_CLIENT.delete(self.key)


@contextlib.asynccontextmanager
async def suggestion_lock(guild_id: int, sid: str) -> AsyncIterator[SuggestionLock]:
    """The one dashboard action a suggestion may have at a time.

    False if one is already running (a double-click, or two moderators at once):
    with the expected-state check, that makes "check, then change" safe. Released
    when the block ends, unless a background task took it over (resolve()).

    Keyed on the sid from the path, so it's taken before the suggestion is read:
    the read inside it is then current. The guild is in the key too, so a request
    for another guild's sid (a 404) can't hold that guild's lock, even briefly.
    """
    lock = SuggestionLock(guild_id, sid, acquired=False)
    lock.acquired = bool(
        await constants.REDIS_CLIENT.set(lock.key, b"1", ex=ACTION_LOCK_SECONDS, nx=True)
    )
    try:
        yield lock
    finally:
        if lock.acquired and not lock.held_by_task:
            await lock.release()


class SuggestionController(Controller):
    middleware = [EnsureAuth]  # noqa: RUF012
    include_in_schema = False
    path = "/guilds/{guild_id:int}"
    guards = [ensure_guild_id_is_digits, ensure_sid_has_no_nul]  # noqa: RUF012

    @get(path="/suggestions", name="list_suggestions", guards=[ensure_user_is_in_guild])
    async def list_suggestions(
        self, request: Request[Users, None, State], guild_id: int
    ) -> Template:
        is_admin = await user_can_manage_guild(request, guild_id)
        filters = ListFilters.from_params(
            request.query_params, user_id=await viewer_id(request)
        )
        return await self._render_list(request, guild_id, filters, is_admin=is_admin)

    @get(
        path="/suggestions/{sid:str}",
        name="view_suggestion",
        guards=[ensure_user_is_in_guild],
    )
    async def view_suggestion(
        self,
        guild_id: int,
        sid: str,
        request: Request,
        list_query: Annotated[
            str | None, Parameter(query="list", max_length=1000)
        ] = None,
    ) -> Template:
        oauth_entry = await discord_login(request)
        logger.debug(
            "Discord user %s attempted to view suggestion %s using guild %s as the id",
            oauth_entry.oauth_id,
            sid,
            guild_id,
        )
        suggestion = await self._fetch_suggestion(guild_id, sid)
        context = await suggestion_context(suggestion)
        context["guild_id"] = guild_id
        context["guild_name"] = await guild_name(request, guild_id)
        list_path = request.app.route_reverse("list_suggestions", guild_id=guild_id)
        back = ListFilters.from_params(MultiDict(parse_qsl(list_query or "")))
        context["list_url"] = back.url(list_path, selected=None)
        if await user_can_manage_guild(request, guild_id):
            # Moderators get a link to act on it in the list's side panel; this page
            # itself stays read-only for everyone.
            context["manage_url"] = (
                back.url(list_path, selected=suggestion.sID) + "#actions"
            )

        return html_template(
            "guilds/suggestions/view_suggestion.jinja",
            context,
            csp_allow_discord_cdn_in_images=True,  # cached avatars
        )

    @get(
        path="/queued-suggestions/{sid:str}",
        name="view_queued_suggestion",
        guards=[ensure_user_is_in_guild],
    )
    async def view_queued_suggestion(
        self, guild_id: int, sid: str, request: Request
    ) -> Template:
        oauth_entry = await discord_login(request)
        logger.debug(
            "Discord user %s attempted to view queued suggestion %s using guild %s as the id",
            oauth_entry.oauth_id,
            sid,
            guild_id,
        )
        suggestion = await QueuedSuggestions.fetch_queued_suggestion(sid, guild_id)
        if suggestion is None or suggestion.state is QueuedSuggestionStateEnum.CLEARED:
            raise NotFoundException

        return html_template(
            "guilds/queued_suggestions/view_suggestion.jinja",
            await queued_suggestion_context(suggestion),
            csp_allow_discord_cdn_in_images=True,  # cached avatars
        )

    @post(
        path="/suggestions/{sid:str}/note",
        name="suggestion_note",
        guards=[ensure_user_has_manage_permissions],
    )
    async def add_or_change_note(
        self, request: Request[Users, None, State], guild_id: int, sid: str
    ) -> Template | Redirect:
        form = await request.form()
        filters = ListFilters.from_params(form, user_id=await viewer_id(request))
        filters.selected = sid
        note = form_text(form, "moderator_note")
        anonymously = form.get("anonymously") == "1"
        typed = {"moderator_note": note, "anonymously": anonymously}
        error = None
        if not note:
            error = "Enter a note, or use Remove note."

        elif len(note) > MAX_CONTENT_LENGTH:
            error = f"The note must be {MAX_CONTENT_LENGTH} characters or fewer."

        async with suggestion_lock(guild_id, sid) as lock:
            if not lock:
                alert(request, BUSY, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=typed, status_code=409
                )

            suggestion = await self._fetch_suggestion(guild_id, sid)
            if (
                conflict := self._check_conflicts(form, suggestion, check_note=True)
            ) is not None:
                alert(request, conflict, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=typed, status_code=409
                )

            if (
                anonymously
                and not suggestion.guild_configuration.allow_anonymous_moderators
            ):
                alert(request, NO_ANONYMOUS, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=typed, status_code=409
                )

            if error is not None:
                return await self._render_list(
                    request,
                    guild_id,
                    filters,
                    errors={"moderator_note": error},
                    values=typed,
                    status_code=400,
                )

            was_anonymous = suggestion.moderator_note_added_by_display_text == "Anonymous"
            if note == (suggestion.moderator_note or "").strip() and (
                anonymously == was_anonymous
            ):
                # The box starts with the current note: saving it untouched changes
                # nothing, and shouldn't edit the message or DM the author.
                alert(
                    request, f"The note on {suggestion.sID} is unchanged.", level="info"
                )
                return self._redirect(request, guild_id, filters)

            discord_user = await current_discord_user(request)
            had_note = bool(suggestion.moderator_note)
            await suggestion.set_moderator_note(
                note=note,
                moderator_id=discord_user[0],
                moderator_display_name=discord_user[1],
                anonymously=anonymously,
            )
            logger.info(
                "Dashboard user %s on suggestion %s in guild %s: %s",
                request.user.id,
                suggestion.sID,
                guild_id,
                "note changed" if had_note else "note added",
                extra={
                    "guild.id": str(guild_id),
                    "suggestion.id": suggestion.sID,
                    "dashboard.user.id": request.user.id,
                    "action": "note changed" if had_note else "note added",
                },
            )
            await refresh_cached_lists(guild_id)
            message = f"Note {'saved on' if had_note else 'added to'} {suggestion.sID}."
            await self._notify_author_of_note_change(request, suggestion, message)

        return self._redirect(request, guild_id, filters)

    @post(
        path="/suggestions/{sid:str}/note/remove",
        name="suggestion_note_remove",
        guards=[ensure_user_has_manage_permissions],
    )
    async def remove_note(
        self, request: Request[Users, None, State], guild_id: int, sid: str
    ) -> Template | Redirect:
        form = await request.form()
        filters = ListFilters.from_params(form, user_id=await viewer_id(request))
        filters.selected = sid
        async with suggestion_lock(guild_id, sid) as lock:
            if not lock:
                alert(request, BUSY, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values={}, status_code=409
                )

            suggestion = await self._fetch_suggestion(guild_id, sid)
            if (
                conflict := self._check_conflicts(form, suggestion, check_note=True)
            ) is not None:
                alert(request, conflict, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values={}, status_code=409
                )

            if not suggestion.moderator_note:
                alert(
                    request,
                    f"{suggestion.sID} already has no moderator note.",
                    level="info",
                )
                return self._redirect(request, guild_id, filters)

            discord_user = await current_discord_user(request)
            await suggestion.set_moderator_note(
                note=None,
                moderator_id=discord_user[0],
                moderator_display_name=discord_user[1],
            )
            logger.info(
                "Dashboard user %s on suggestion %s in guild %s: %s",
                request.user.id,
                suggestion.sID,
                guild_id,
                "note removed",
                extra={
                    "guild.id": str(guild_id),
                    "suggestion.id": suggestion.sID,
                    "dashboard.user.id": request.user.id,
                    "action": "note removed",
                },
            )
            await refresh_cached_lists(guild_id)
            await self._notify_author_of_note_change(
                request, suggestion, f"Note removed from {suggestion.sID}."
            )
        return self._redirect(request, guild_id, filters)

    @post(
        path="/suggestions/{sid:str}/resolve",
        name="suggestion_resolve",
        guards=[ensure_user_has_manage_permissions],
    )
    async def resolve(
        self, request: Request[Users, None, State], guild_id: int, sid: str
    ) -> Template | Redirect:
        form = await request.form()
        filters = ListFilters.from_params(form, user_id=await viewer_id(request))
        filters.selected = sid
        resolution = form_text(form, "resolution")
        note = form_text(form, "resolved_note")
        anonymously = form.get("anonymously") == "1"
        values: dict[str, object] = {
            "resolution": resolution,
            "resolved_note": note,
            "anonymously": anonymously,
        }
        new_resolution = next(
            (
                state
                for state in SuggestionStateEnum.get_resolved_states()
                if state.value == resolution
            ),
            None,
        )

        async with suggestion_lock(guild_id, sid) as lock:
            if not lock:
                alert(request, BUSY, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=values, status_code=409
                )

            suggestion = await self._fetch_suggestion(guild_id, sid)
            if (conflict := self._check_conflicts(form, suggestion)) is not None:
                alert(request, conflict, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=values, status_code=409
                )

            previous = suggestion.state
            if (
                anonymously
                and not suggestion.guild_configuration.allow_anonymous_moderators
            ):
                alert(request, NO_ANONYMOUS, level="warning")
                return await self._render_list(
                    request, guild_id, filters, values=values, status_code=409
                )

            if errors := self._check_resolve_is_valid(suggestion, new_resolution, note):
                return await self._render_list(
                    request,
                    guild_id,
                    filters,
                    errors=errors,
                    values=values,
                    status_code=400,
                )

            discord_user = await current_discord_user(request)
            new_resolution = cast("SuggestionStateEnum", new_resolution)
            # The box starts with the current note, so what's sent is the note:
            # cleared means no note.
            resolved_note = note or None
            # Where this suggestion sits in the list, to move on from it after.
            before = await fetch_list_page(guild_id, filters)
            position = next(
                (i for i, row in enumerate(before.rows) if row["sid"] == sid), None
            )

            if previous is SuggestionStateEnum.PENDING:
                done_message = f"{suggestion.sID} resolved as {new_resolution.value}."

            elif new_resolution is previous:
                done_message = f"Resolution note on {suggestion.sID} updated."

            else:
                done_message = f"{suggestion.sID} changed from {previous.value} to {new_resolution.value}."

            # Even a new note on the same resolution goes through Suggestions.resolve(),
            # as the bot's /resolve does: its message is edited in place and the
            # author and voters are notified, just as they would be from Discord.
            #
            # The resolve runs as its own task and isn't cancelled at the time limit:
            # cut off halfway, it could post the log message without recording it,
            # or leave the author untold. Past the limit the page answers, and the
            # task finishes on its own and releases the lock when it does.
            # commons keeps a reference to the task until it ends, so it isn't
            # garbage collected once this request has answered.
            task = async_util.create_task(
                self._resolve_and_record(
                    request,
                    guild_id,
                    suggestion,
                    state=new_resolution,
                    note=resolved_note,
                    anonymously=anonymously,
                    discord_user=discord_user,
                    lock=lock,
                )
            )
            lock.held_by_task = True
            try:
                result = await asyncio.wait_for(
                    asyncio.shield(task), DISCORD_TIMEOUT_SECONDS
                )
            except DISCORD_ERRORS:
                if not task.done():
                    alert(
                        request,
                        f"Discord is slow to answer, so {suggestion.sID} is still "
                        f"being resolved as {new_resolution.value}. Its Discord message and "
                        "this list will catch up in a moment.",
                        level="warning",
                    )
                    return self._redirect(request, guild_id, filters)

                await self._resolve_failed(
                    request,
                    guild_id,
                    suggestion,
                    new_resolution,
                    resolved_note,
                    done_message,
                )
                return self._redirect(request, guild_id, filters)

        self._handle_resolution_outcome(request, result, done_message)
        await self._select_next(request, guild_id, filters, sid, position)
        return self._redirect(request, guild_id, filters)

    async def _resolve_and_record(
        self,
        request: Request,
        guild_id: int,
        suggestion: Suggestions,
        *,
        state: SuggestionStateEnum,
        note: str | None,
        anonymously: bool,
        discord_user: tuple[int, str | None],
        lock: SuggestionLock,
    ) -> ResolveResult:
        """Resolve, log it and refresh the cached lists, however long it takes.

        Holds the suggestion's lock (taken over from resolve()) and releases it.
        """
        try:
            async with constants.DISCORD_REST_CLIENT.acquire(
                constants.BOT_TOKEN, hikari.TokenType.BOT
            ) as rest:
                result = await suggestion.resolve(
                    state=state,
                    note=note,
                    anonymously=anonymously,
                    resolver_id=discord_user[0],
                    resolver_display_name=discord_user[1],
                    rest=rest,
                    localisations=LOCALISATIONS,
                )

        except Exception:
            # Logged here, as nobody may be waiting on this task any more.
            logger.warning(
                "Resolving suggestion %s from the dashboard failed",
                suggestion.sID,
                exc_info=True,
                extra={
                    "guild.id": str(guild_id),
                    "suggestion.id": suggestion.sID,
                    "dashboard.user.id": request.user.id,
                },
            )
            raise

        finally:
            await lock.release()

        logger.info(
            "Dashboard user %s on suggestion %s in guild %s: %s",
            request.user.id,
            suggestion.sID,
            guild_id,
            f"resolved as {state.value} ({result.outcome.value})",
            extra={
                "guild.id": str(guild_id),
                "suggestion.id": suggestion.sID,
                "dashboard.user.id": request.user.id,
                "action": f"resolved as {state.value} ({result.outcome.value})",
            },
        )
        await refresh_cached_lists(guild_id)
        return result

    # --- helpers ---------------------------------------------------------------

    @staticmethod
    def _check_resolve_is_valid(
        suggestion: Suggestions, new_resolution: SuggestionStateEnum | None, note: str
    ) -> dict[str, str]:
        previous = suggestion.state
        errors: dict[str, str] = {}
        if new_resolution is None:
            errors["resolution"] = "Choose a resolution."

        elif (
            previous is not SuggestionStateEnum.PENDING
            and new_resolution is previous
            and note == (suggestion.resolved_note or "").strip()
        ):
            errors["resolution"] = (
                f"It's already {previous.value} with this note. "
                "Change the resolution or the note."
            )

        if len(note) > MAX_CONTENT_LENGTH:
            errors["resolved_note"] = (
                f"The resolution note must be {MAX_CONTENT_LENGTH} characters or fewer."
            )

        return errors

    async def _resolve_failed(
        self,
        request: Request,
        guild_id: int,
        suggestion: Suggestions,
        target_state: SuggestionStateEnum,
        note: str | None,
        done: str,
    ) -> None:
        """Discord failed mid-resolve: say what actually happened.

        The state alone can't tell: a note-only change keeps the same state.
        """
        saved = await Suggestions.fetch_suggestion(suggestion.sID, guild_id)
        if (
            saved is None
            or saved.state is not target_state
            or (saved.resolved_note or None) != note
        ):
            alert(
                request,
                f"Couldn't resolve {suggestion.sID}. {DISCORD_DOWN}",
                level="error",
            )
            return

        logger.info(
            "Dashboard user %s on suggestion %s in guild %s: %s",
            cast("Users", request.user).id,
            suggestion.sID,
            guild_id,
            f"resolved as {target_state.value}",
            extra={
                "guild.id": str(guild_id),
                "suggestion.id": suggestion.sID,
                "dashboard.user.id": cast("Users", request.user).id,
                "action": f"resolved as {target_state.value}",
            },
        )
        await refresh_cached_lists(guild_id)
        alert(
            request,
            f"{done} Discord didn't answer while the bot updated the message, "
            "so it may still show the old state until the suggestion next changes.",
            level="warning",
        )

    @staticmethod
    def _handle_resolution_outcome(
        request: Request, result: ResolveResult, done_message: str
    ) -> None:
        if result.outcome is ResolveOutcome.NOT_ALLOWED_ANONYMOUS:
            alert(request, NO_ANONYMOUS, level="warning")

        elif result.outcome is ResolveOutcome.NO_LOG_CHANNEL:
            alert(
                request,
                "Nothing was changed: this server moves resolved suggestions to a "
                "log channel, and has none set. Set one in its settings, then try "
                "again.",
                level="warning",
            )

        elif result.outcome is ResolveOutcome.CANT_GET_LOG_CHANNEL:
            alert(
                request,
                f"{done_message} The bot couldn't post in the log channel, so the Discord "
                "message wasn't moved. Check the bot's permissions there.",
                level="warning",
            )

        elif result.missing_suggestion_channel_perms:
            alert(
                request,
                f"{done_message} The bot couldn't delete the original message in the "
                "suggestions channel. Check its permissions there.",
                level="warning",
            )

        elif result.outcome is ResolveOutcome.KEPT_LOGS:
            alert(
                request,
                f"{done_message} Its Discord message will update in a moment.",
                level="success",
            )

        else:
            alert(request, done_message, level="success")

    @staticmethod
    async def _fetch_suggestion(guild_id: int, sid: str) -> Suggestions:
        """Guild-scoped lookup: a missing, Cleared or other-guild suggestion is a 404."""
        suggestion = await Suggestions.fetch_suggestion(sid, guild_id)
        if suggestion is None or suggestion.state is SuggestionStateEnum.CLEARED:
            raise NotFoundException

        return suggestion

    @staticmethod
    def _check_conflicts(
        form: Mapping[str, str], suggestion: Suggestions, *, check_note: bool = False
    ) -> str | None:
        """A warning when someone else changed the suggestion since the panel loaded."""
        if form.get("expected_state") != suggestion.state_raw:
            # Not "by someone else": a double-clicked button gets here too.
            return (
                f"{suggestion.sID} is now {suggestion.state.value}: it changed after "
                "this page loaded. Review the change and try again if required."
            )

        if check_note and form.get("expected_note", "") != note_hash(
            suggestion.moderator_note
        ):
            return (
                f"The moderator note on {suggestion.sID} changed after this page "
                "loaded. Review the change and try again if required."
            )

        return None

    @staticmethod
    async def _select_next(
        request: Request,
        guild_id: int,
        filters: ListFilters,
        sid: str,
        position: int | None,
    ) -> None:
        """After a resolve, select the next suggestion if this one left the view.

        With a Pending filter, say, the one just resolved drops out: the one that took
        its place is selected, so a moderator can work down the list.
        """
        after = await fetch_list_page(guild_id, filters)
        if position is None or any(row["sid"] == sid for row in after.rows):
            return

        if not after.rows:
            filters.selected = None
            return

        filters.page = after.page
        filters.selected = after.rows[min(position, len(after.rows) - 1)]["sid"]
        alert(
            request,
            f"{sid} no longer matches these filters, so here's the next one: "
            f"{filters.selected}.",
            level="info",
        )

    @staticmethod
    def _redirect(request: Request, guild_id: int, filters: ListFilters) -> Redirect:
        base = request.app.route_reverse("list_suggestions", guild_id=guild_id)

        # Reopen at the panel under the row on small screens; from xl up that one is
        # hidden, so the page doesn't jump and the panel shows beside the list.
        fragment = "#actions" if filters.selected else ""
        return Redirect(filters.url(base) + fragment, status_code=303)

    async def _notify_author_of_note_change(
        self, request: Request, suggestion: Suggestions, message: str
    ) -> None:
        """DM the author; the note is already saved, so a failure only warns."""
        try:
            async with constants.DISCORD_REST_CLIENT.acquire(
                constants.BOT_TOKEN, hikari.TokenType.BOT
            ) as rest:
                # The bot's own /note DM, so the author hears the same either way.
                await notes.notify_user_of_change(
                    rest=rest,
                    guild_config=suggestion.guild_configuration,
                    suggestion=suggestion,
                    localisations=LOCALISATIONS,
                )
        except DISCORD_ERRORS:
            logger.warning(
                "Couldn't DM the author about a note change on %s",
                suggestion.sID,
                exc_info=True,
                extra={"suggestion.id": suggestion.sID},
            )
            alert(
                request,
                f"{message} Discord didn't answer, so the author wasn't told.",
                level="warning",
            )
            return

        alert(request, message, level="success")

    async def _render_list(
        self,
        request: Request,
        guild_id: int,
        filters: ListFilters,
        *,
        errors: dict[str, str] | None = None,
        values: Mapping[str, object] | None = None,
        status_code: int = 200,
        is_admin: bool | None = None,
    ) -> Template:
        if is_admin is None:
            is_admin = await user_can_manage_guild(request, guild_id)

        if not is_admin:
            filters.selected = None

        # Before the query, so a sort the guild doesn't offer (most neutral votes,
        # with neutral votes off) isn't run or cached.
        voting = await voting_display(guild_id)
        sorts = sorts_for(voting["show_neutral_vote"])
        if filters.sort not in sorts:
            filters.sort = DEFAULT_SORT

        page = await fetch_list_page(guild_id, filters)
        filters.page = page.page

        selected = None
        if filters.selected is not None:
            suggestion = await Suggestions.fetch_suggestion(filters.selected, guild_id)
            if suggestion is None or suggestion.state is SuggestionStateEnum.CLEARED:
                filters.selected = None

            else:
                selected = await panel_context(suggestion)

        base_url = request.app.route_reverse("list_suggestions", guild_id=guild_id)
        return html_template(
            "guilds/suggestions/list_suggestions.jinja",
            {
                "guild_id": guild_id,
                "guild_name": await guild_name(request, guild_id),
                "is_admin": is_admin,
                "filters": filters,
                "page": page,
                "selected": selected,
                "errors": errors or {},
                "values": values or {},
                "base_url": base_url,
                # Back to the whole list with nothing selected; only the sort stays.
                "clear_url": filters.url(
                    base_url,
                    state=None,
                    mine=None,
                    q=None,
                    page=None,
                    selected=None,
                ),
                # So an action's redirect lands back on this same view.
                "action_inputs": (
                    filters.query_items(selected=filters.selected)
                    if filters.selected
                    else []
                ),
                "filter_states": FILTER_STATES,
                "resolutions": resolutions(),
                "sorts": sorts,
                "min_query_length": MIN_QUERY_LENGTH,
                "max_query_length": MAX_QUERY_LENGTH,
                "max_note_length": MAX_CONTENT_LENGTH,
                # Members' rows open the suggestion page, which links back here.
                "back_query": urlencode(
                    {"list": urlencode(filters.query_items(selected=None))}
                ),
                "date_column": (
                    "changed" if filters.sort == "recently_changed" else "created"
                ),
                **voting,
            },
            status_code=status_code,
            csp_allow_discord_cdn_in_images=True,  # custom vote emojis
        )
