# ruff: noqa: CPY001
"""The guild suggestion list: filters, member vs admin views and the panel's actions."""

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from commons.async_util.create_task import background_tasks
from litestar import Litestar
from litestar.datastructures import MultiDict, UploadFile
from litestar.testing import AsyncTestClient

from app import CSRF_EXCLUDE
from bot.extensions import notes
from shared.tables import (
    Suggestions,
    SuggestionStateEnum,
    SuggestionsVoteTypeEnum,
    SuggestionVotes,
)
from shared.tables.suggestion import ResolveOutcome, ResolveResult
from shared.utils import configs
from tests.conftest import BaseGiven, BaseWhen
from tests.test_web.test_guilds import (
    GUILD_ID,
    MANAGER_PERMISSIONS,
    MEMBER_PERMISSIONS,
    signed_in,
)
from web import constants as w_constants
from web import guild_home
from web.controllers import suggestions_controller
from web.tables import OAuthEntry
from web.util import suggestion_list
from web.util.suggestion_list import (
    FILTER_STATES,
    MAX_QUERY_LENGTH,
    ListFilters,
    note_hash,
)

OTHER_GUILD_ID = 67890
USER_ID = 271612318947868673  # BaseWhen.has_profile()'s default Discord id
EMAIL = "list@suggestions.gg"
LIST_URL = f"/guilds/{GUILD_ID}/suggestions"

Given = BaseGiven()


# --- helpers -------------------------------------------------------------------


async def make_suggestion(
    sid: str,
    *,
    guild_id: int = GUILD_ID,
    text: str = "Add a music channel",
    author: str = "Vixen (<@111>)",
    state: SuggestionStateEnum = SuggestionStateEnum.PENDING,
    user_id: int = 111,
    **fields: Any,
) -> Suggestions:
    guild_config = await configs.ensure_guild_config(guild_id)
    user_config = await configs.ensure_user_config(user_id)
    suggestion = Suggestions(
        guild_configuration=guild_config,
        user_configuration=user_config,
        suggestion=text,
        author_display_name=author,
        state_raw=state.value,
        sID=sid,
        **fields,
    )
    await suggestion.save()
    return suggestion


async def signed_in_discord_id(email: str = EMAIL) -> int:
    """The Discord id on the signed-in user's login, which "My suggestions" uses.

    Test logins get a random one; the mocked Discord profile says USER_ID.
    """
    entry = await OAuthEntry.objects().get(OAuthEntry.oauth_email == email)
    return entry.oauth_id


async def reload(sid: str) -> Suggestions:
    return await Suggestions.objects().get(Suggestions.sID == sid)


async def get_page(
    client: AsyncTestClient[Litestar], cookie: str, url: str = LIST_URL, **params: Any
):
    return await client.get(
        url, params=params, cookies={"id": cookie}, follow_redirects=False
    )


async def post_action(
    client: AsyncTestClient[Litestar],
    cookie: str,
    sid: str,
    action: str,
    data: dict[str, Any],
    *,
    csrf: bool = True,
):
    cookies = {"id": cookie}
    headers = {}
    if csrf:
        token = client.cookies.get("csrf_token")
        if token is None:  # one page load per client gets a token; reuse it after
            resp = await client.get("/")
            token = resp.cookies.get("csrf_token") or client.cookies["csrf_token"]
        cookies["csrf_token"] = token
        headers["x-csrftoken"] = token
    return await client.post(
        f"/guilds/{GUILD_ID}/suggestions/{sid}/{action}",
        data=data,
        cookies=cookies,
        headers=headers,
        follow_redirects=False,
    )


@pytest.fixture(autouse=True)
def no_discord_lookups(monkeypatch) -> None:
    """Pages look things up on Discord with the bot's client, which tests don't run.

    The suggestion page fetches the author's avatar, and the guild home fetches
    channels and roles for managers: answer those without the network, as
    tests/test_web/test_guilds.py does.
    """
    monkeypatch.setattr(
        suggestions_controller, "avatar_url", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(guild_home, "guild_channels", AsyncMock(return_value={}))
    monkeypatch.setattr(guild_home, "guild_roles", AsyncMock(return_value={}))


@pytest.fixture
def no_discord(monkeypatch, discord_rest) -> SimpleNamespace:
    """Stub the actions' DMs and queued edits; the REST client is conftest's mock."""
    notify = AsyncMock(return_value=None)
    notify_resolution = AsyncMock(return_value=None)
    queue_edit = AsyncMock(return_value=None)

    monkeypatch.setattr(notes, "notify_user_of_change", notify)
    # Message edits and resolution notices are queued jobs; don't touch the queue.
    monkeypatch.setattr(Suggestions, "queue_message_edit", queue_edit)
    monkeypatch.setattr(Suggestions, "notify_users_of_resolution", notify_resolution)
    return SimpleNamespace(
        rest=discord_rest,
        notify=notify,
        notify_resolution=notify_resolution,
        queue_edit=queue_edit,
    )


# --- ListFilters (no database) --------------------------------------------------


def Params(pairs: list[tuple[str, str]]) -> MultiDict:  # noqa: N802
    """A query string exactly as Litestar gives it, missing-key KeyError and all."""
    return MultiDict(pairs)


def test_no_parameters_at_all() -> None:
    # Regression: getall() on Litestar's MultiDict raises KeyError for a missing key.
    filters = ListFilters.from_params(MultiDict())
    assert filters.states == []
    assert filters.sort == "newest"


def test_short_search_is_kept_but_not_applied() -> None:
    filters = ListFilters.from_params(Params([("q", "ab")]))
    assert filters.raw_query == "ab"
    assert filters.query == ""
    assert filters.query_too_short

    filters = ListFilters.from_params(Params([("q", "abc")]))
    assert filters.query == "abc"
    assert not filters.query_too_short


def test_long_search_is_not_applied() -> None:
    filters = ListFilters.from_params(Params([("q", "a" * MAX_QUERY_LENGTH)]))
    assert filters.query == "a" * MAX_QUERY_LENGTH
    assert not filters.query_too_long

    filters = ListFilters.from_params(Params([("q", "a" * (MAX_QUERY_LENGTH + 1))]))
    assert filters.query == ""
    assert filters.query_too_long
    # Not echoed back into the page or its links.
    assert filters.raw_query == ""
    assert "q" not in dict(filters.query_items())


def test_ticking_every_state_is_no_filter() -> None:
    every = [
        ("state", s)
        for s in ("pending", "approved", "rejected", "implemented", "duplicate")
    ]
    assert not ListFilters.from_params(Params(every)).filters_states
    assert ListFilters.from_params(Params(every[:2])).filters_states


def test_every_state_is_shown_until_some_are_unticked() -> None:
    for params in ([], [("state", s.value.lower()) for s in FILTER_STATES]):
        filters = ListFilters.from_params(Params(params))
        assert filters.states == []
        assert all(filters.shows(state) for state in FILTER_STATES)
        assert filters.states_label() == "All states"
        assert "state" not in dict(filters.query_items())

    some = ListFilters.from_params(Params([("state", "pending"), ("state", "approved")]))
    assert some.states == [SuggestionStateEnum.PENDING, SuggestionStateEnum.APPROVED]
    assert some.shows(SuggestionStateEnum.PENDING)
    assert not some.shows(SuggestionStateEnum.REJECTED)
    assert some.states_label() == "Pending, Approved"
    assert some.query_items() == [("state", "pending"), ("state", "approved")]


def test_unknown_values_fall_back_and_unknown_params_are_dropped() -> None:
    filters = ListFilters.from_params(
        Params(
            [
                ("sort", "evil"),
                ("state", "everything"),
                ("next", "https://evil.example"),
            ]
        )
    )
    assert filters.sort == "newest"
    assert filters.states == []
    assert "next" not in dict(filters.query_items())


def test_nul_characters_are_dropped_from_search_and_selection() -> None:
    filters = ListFilters.from_params(
        Params([("q", "mu\x00sic"), ("selected", "ab\x00c")])
    )
    assert filters.query == "music"
    assert filters.selected == "abc"


def test_files_sent_in_place_of_text_are_ignored() -> None:
    upload = UploadFile(content_type="text/plain", filename="x.txt")
    filters = ListFilters.from_params(
        Params([(name, upload) for name in ("page", "sort", "state", "q", "selected")])
    )
    assert filters.page == 1
    assert filters.sort == ListFilters().sort
    assert filters.states == []
    assert filters.query == ""
    assert filters.selected is None


def test_note_hash() -> None:
    assert note_hash(None) == ""
    assert note_hash("") == ""
    assert note_hash("a") == note_hash("a") != note_hash("b")


# --- Viewing the list -------------------------------------------------------------


async def test_member_sees_the_list_without_admin_controls(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("mem00001", text="Members can read this")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, selected="mem00001")

    assert resp.status_code == 200
    assert "Members can read this" in resp.text
    assert "Admin view" not in resp.text
    assert 'id="actions-panel"' not in resp.text
    # Rows open the suggestion page instead of selecting it.
    assert f"/guilds/{GUILD_ID}/suggestions/mem00001" in resp.text
    assert "data-select" not in resp.text


async def test_admin_sees_the_panel_for_the_selected_row(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("adm00001", moderator_note="Looking into it")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, selected="adm00001")

    assert resp.status_code == 200
    assert "Admin view" in resp.text
    assert 'id="actions-panel"' in resp.text
    assert "Save note" in resp.text
    assert "Looking into it" in resp.text


async def test_non_members_are_refused(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    session_cookie = Given.user(EMAIL).session_cookie
    when = BaseWhen()
    when.bot_is_in_guild(GUILD_ID, redis_client)
    when.patches_discord_get_requests(patch_discord_get)
    when.user_discord_oauth.has_profile(USER_ID)
    when.user_discord_oauth.contains_guild(OTHER_GUILD_ID)

    resp = await get_page(test_client, session_cookie)
    assert resp.status_code == 403


async def test_list_hides_cleared_and_other_guilds(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("vis00001", text="Visible one")
    await make_suggestion(
        "clr00001", text="Cleared one", state=SuggestionStateEnum.CLEARED
    )
    await make_suggestion("oth00001", text="Other guild one", guild_id=OTHER_GUILD_ID)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie)

    assert "Visible one" in resp.text
    assert "Cleared one" not in resp.text
    assert "Other guild one" not in resp.text


async def test_state_filter(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("st000001", text="Still pending")
    await make_suggestion(
        "st000002", text="Already approved", state=SuggestionStateEnum.APPROVED
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, state="approved")

    assert "Already approved" in resp.text
    assert "Still pending" not in resp.text


async def test_search_needs_three_characters(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("sr000001", text="Add a music channel")
    await make_suggestion("sr000002", text="More emoji slots")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    short = await get_page(test_client, cookie, q="mu")
    assert "Add a music channel" in short.text
    assert "More emoji slots" in short.text
    assert "too short" in short.text

    long = await get_page(test_client, cookie, q="music")
    assert "Add a music channel" in long.text
    assert "More emoji slots" not in long.text


async def test_search_treats_wildcards_literally(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("wc000001", text="Nothing special here")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, q="%%%")
    assert "Nothing special here" not in resp.text


async def test_search_never_reveals_anonymous_authors(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    # The user relation knows who wrote it; only the stored display text is searched.
    await make_suggestion("an000001", text="Secret idea", author="Anonymous")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    by_name = await get_page(test_client, cookie, q="Vixen")
    assert "Secret idea" not in by_name.text

    by_id = await get_page(test_client, cookie, q="111")
    assert "Secret idea" not in by_id.text


async def test_anonymous_people_never_reach_the_browser(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    """Anonymous author, note and resolution: no id of theirs in any page's HTML.

    The database knows who they are (user relation, moderator_note_added_by,
    resolved_by); the pages only ever get the stored "Anonymous" text.
    """
    author, moderator, resolver = (
        987650000000000001,
        987650000000000002,
        987650000000000003,
    )
    await make_suggestion(
        "an000002",
        text="Hidden people",
        author="Anonymous",
        user_id=author,
        state=SuggestionStateEnum.APPROVED,
        moderator_note="A note",
        moderator_note_added_by=moderator,
        moderator_note_added_by_display_text="Anonymous",
        resolved_note="A reason",
        resolved_by=resolver,
        resolved_by_display_text="Anonymous",
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    pages = {
        "list": await get_page(test_client, cookie),
        "panel": await get_page(test_client, cookie, selected="an000002"),
        "guild home": await get_page(test_client, cookie, url=f"/guilds/{GUILD_ID}"),
        "suggestion": await get_page(test_client, cookie, url=f"{LIST_URL}/an000002"),
    }
    for where, resp in pages.items():
        assert resp.status_code == 200, where
        assert "Hidden people" in resp.text, where
        for person_id in (author, moderator, resolver):
            assert str(person_id) not in resp.text, f"{where} shows {person_id}"
    assert "Added by Anonymous" in pages["panel"].text
    assert "Resolved by Anonymous" in pages["panel"].text


async def test_suggestion_page_links_moderators_to_the_panel(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    """A Manage link for moderators; the page itself stays read-only for everyone."""
    await make_suggestion("mp000001")
    url = f"{LIST_URL}/mp000001"
    manager = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    plain = await get_page(test_client, manager, url=url)
    from_list = await get_page(
        test_client, manager, url=url, list="state=pending&q=music"
    )

    assert f'href="{LIST_URL}?selected=mp000001#actions"' in plain.text
    # Back to the same list view, with the suggestion open in its panel.
    assert (
        f'href="{LIST_URL}?state=pending&amp;q=music&amp;selected=mp000001#actions"'
        in from_list.text
    )
    assert 'name="resolution"' not in plain.text  # no actions on this page


async def test_suggestion_page_has_no_manage_link_for_members(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("mp000002")
    member = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, member, url=f"{LIST_URL}/mp000002")

    assert resp.status_code == 200
    assert "#actions" not in resp.text
    assert ">Manage<" not in resp.text and "Manage<span" not in resp.text


async def test_markers_are_shown(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion(
        "mk000001",
        image_urls=["https://cdn.example/a.png"],
        moderator_note="Noted",
        resolved_note=None,
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie)

    assert "Has image" in resp.text
    assert "Has moderator note" in resp.text
    assert "Has resolution note" not in resp.text


async def make_neutral_pair() -> None:
    """An older suggestion with more neutral votes, so the two sorts disagree."""
    many = await make_suggestion("nv000002", text="Many neutral")
    await make_suggestion("nv000003", text="Few neutral")
    for user_id in (101, 102):
        await SuggestionVotes(
            suggestion=many,
            user_id=user_id,
            vote_type=SuggestionsVoteTypeEnum.NeutralVote.value,
        ).save()


def test_neutral_sort_is_only_offered_when_neutral_votes_are_allowed() -> None:
    assert "most_neutral" not in suggestion_list.sorts_for(False)
    assert "most_neutral" in suggestion_list.sorts_for(True)
    # Every other sort is offered either way.
    assert suggestion_list.sorts_for(False).keys() == (
        suggestion_list.SORTS.keys() - {"most_neutral"}
    )


async def test_neutral_sort_is_ignored_when_neutral_votes_are_disabled(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_neutral_pair()
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.allow_neutral_votes = False
    await guild_config.save()
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, sort="most_neutral")

    assert resp.status_code == 200
    # Not offered, not echoed back into links or the form, and Newest is selected.
    assert "Most neutral votes" not in resp.text
    assert "most_neutral" not in resp.text
    assert re.search(r'value="newest"\s+selected', resp.text)
    # Sorted newest first, not by neutral votes.
    assert resp.text.index("Few neutral") < resp.text.index("Many neutral")


async def test_sorting_by_neutral_votes_when_the_guild_allows_them(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_neutral_pair()
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.allow_neutral_votes = True
    await guild_config.save()
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, sort="most_neutral")

    assert "Most neutral votes" in resp.text
    assert re.search(r'value="most_neutral"\s+selected', resp.text)
    assert resp.text.index("Many neutral") < resp.text.index("Few neutral")


# --- Actions ----------------------------------------------------------------------


async def test_members_cannot_post_actions(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000001")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000001",
        "resolve",
        {"resolution": "Approved", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 403
    assert (await reload("ac000001")).state is SuggestionStateEnum.PENDING


async def test_actions_need_csrf(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000002",
        "note",
        {"moderator_note": "Hi", "expected_state": "Pending", "expected_note": ""},
        csrf=False,
    )

    assert resp.status_code == 403
    assert not (await reload("ac000002")).moderator_note  # untouched: no note


@pytest.mark.parametrize(
    ("path", "skipped"),
    [
        ("/admin/", True),
        ("/auth/oauth/discord/sign_in", True),
        ("/auth/token", True),
        ("/stripe/webhook", True),
        ("/api/alerts", True),
        # Only from the start of the path, and only whole segments.
        (f"/guilds/{GUILD_ID}/suggestions/apiab-cdefg/resolve", False),
        (f"/guilds/{GUILD_ID}/suggestions/authz-12345/note", False),
        (f"/guilds/{GUILD_ID}/suggestions/admin-12345/note/remove", False),
        ("/authentication", False),
        ("/stripe/webhooks", False),
    ],
)
def test_csrf_exclusions_match_only_from_the_start(path: str, skipped: bool) -> None:
    # findall, as Litestar applies the pattern: a match anywhere skips CSRF.
    assert bool(re.findall(CSRF_EXCLUDE, path)) is skipped


async def test_csrf_applies_whatever_the_suggestion_id(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    """Ids are random letters and digits: one starting "api" or "auth" puts that
    text in the action's path, which must not match the CSRF exclusions."""
    for sid in ("apiab-cdefg", "authz-12345"):
        await make_suggestion(sid)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    for sid in ("apiab-cdefg", "authz-12345"):
        resp = await post_action(
            test_client,
            cookie,
            sid,
            "note",
            {"moderator_note": "Hi", "expected_state": "Pending", "expected_note": ""},
            csrf=False,
        )
        assert resp.status_code == 403
        assert not (await reload(sid)).moderator_note  # untouched: no note


async def test_other_guilds_suggestion_is_not_found(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000003", guild_id=OTHER_GUILD_ID)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000003",
        "note",
        {"moderator_note": "Hi", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 404
    assert not (await reload("ac000003")).moderator_note  # untouched: no note


async def test_a_nul_in_the_suggestion_id_is_not_found(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    """Every route with a sid 404s before Postgres sees it (it refuses NUL)."""
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    for path in ("suggestions/ab%00cd", "queued-suggestions/ab%00cd"):
        resp = await get_page(test_client, cookie, f"/guilds/{GUILD_ID}/{path}")
        assert resp.status_code == 404, path

    for action in ("note", "note/remove", "resolve"):
        resp = await post_action(test_client, cookie, "ab%00cd", action, {})
        assert resp.status_code == 404, action


async def test_add_note_redirects_back_to_the_same_view(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000004")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000004",
        "note",
        {
            "moderator_note": "We'll look at this",
            "expected_state": "Pending",
            "expected_note": "",
            "state": "pending",
            "sort": "oldest",
            "next": "https://evil.example",
        },
    )

    assert resp.status_code == 303
    location = urlsplit(resp.headers["location"])
    assert location.path.rstrip("/") == LIST_URL
    assert location.fragment == "actions"
    query = parse_qs(location.query)
    assert query["selected"] == ["ac000004"]
    assert query["state"] == ["pending"]
    assert query["sort"] == ["oldest"]
    assert "next" not in query
    assert "evil" not in resp.headers["location"]

    stored = await reload("ac000004")
    assert stored.moderator_note == "We'll look at this"
    assert stored.moderator_note_added_by == USER_ID
    # The author is DM'd by the bot's own /note helper.
    no_discord.notify.assert_awaited_once()
    assert no_discord.notify.await_args_list[-1].kwargs["suggestion"].sID == "ac000004"


async def test_note_conflict_is_refused(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000005", moderator_note="Someone else's note")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000005",
        "note",
        # The panel was loaded before the note existed.
        {"moderator_note": "Mine", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 409  # shown again, with what was typed
    assert (await reload("ac000005")).moderator_note == "Someone else's note"


async def test_empty_or_long_note_is_rejected(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000006")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    base = {"expected_state": "Pending", "expected_note": ""}

    empty = await post_action(
        test_client, cookie, "ac000006", "note", {"moderator_note": "   ", **base}
    )
    assert empty.status_code == 400
    assert "Enter a note" in empty.text

    too_long = await post_action(
        test_client, cookie, "ac000006", "note", {"moderator_note": "x" * 2001, **base}
    )
    assert too_long.status_code == 400
    assert not (await reload("ac000006")).moderator_note  # untouched: no note


async def test_remove_note(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ac000007", moderator_note="Old note")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "ac000007",
        "note/remove",
        {"expected_state": "Pending", "expected_note": note_hash("Old note")},
    )

    assert resp.status_code == 303
    assert (await reload("ac000007")).moderator_note is None
    no_discord.notify.assert_awaited_once()


async def test_slow_discord_does_not_cut_a_resolve_short(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    """Past the time limit the page answers; the resolve itself still finishes."""
    await make_suggestion("ac000018")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    finished = asyncio.Event()

    async def slow_resolve(*_args: Any, **_kwargs: Any) -> ResolveResult:
        await asyncio.sleep(0.2)
        finished.set()
        return ResolveResult(ResolveOutcome.MOVED_TO_LOG)

    monkeypatch.setattr(Suggestions, "resolve", slow_resolve)
    monkeypatch.setattr(suggestions_controller, "DISCORD_TIMEOUT_SECONDS", 0.01)

    resp = await post_action(
        test_client,
        cookie,
        "ac000018",
        "resolve",
        {
            "resolution": "Approved",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    lock_key = f"web:suggestion-action:{GUILD_ID}:ac000018"
    # Still running, and still holding the lock against a second moderator.
    assert not finished.is_set()
    assert await w_constants.REDIS_CLIENT.exists(lock_key)

    await asyncio.wait_for(finished.wait(), 5)
    # The resolve task, kept running by commons.async_util.create_task().
    await asyncio.gather(*(task for _, task in background_tasks))
    assert not await w_constants.REDIS_CLIENT.exists(lock_key)


async def test_a_page_read_before_an_edit_is_not_cached_after_it(
    redis_client, monkeypatch
) -> None:
    """An edit's refresh during a slow query wins over that query's older result."""
    real_query = suggestion_list._query_list_page

    async def query_during_an_edit(*args: Any, **kwargs: Any) -> Any:
        page = await real_query(*args, **kwargs)
        await suggestion_list.refresh_cached_lists(GUILD_ID)  # the edit lands
        return page

    monkeypatch.setattr(suggestion_list, "_query_list_page", query_during_an_edit)
    await suggestion_list.fetch_list_page(GUILD_ID, ListFilters())

    query = urlencode(ListFilters().query_items(selected=None))
    key = suggestion_list._cache_key(GUILD_ID, suggestion_list.PAGE_SIZE, query)
    assert not await w_constants.REDIS_CLIENT.exists(key)


async def test_resolve_state_conflict_is_refused(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    await make_suggestion("ac000009", state=SuggestionStateEnum.REJECTED)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    resolve = AsyncMock()
    monkeypatch.setattr(Suggestions, "resolve", resolve)

    resp = await post_action(
        test_client,
        cookie,
        "ac000009",
        "resolve",
        {"resolution": "Approved", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 409  # shown again, saying why
    assert "is now Rejected" in resp.text
    resolve.assert_not_awaited()


async def test_a_selection_not_on_the_page_still_gets_its_panel(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    """Below xl the panel sits under its row; with no row, it goes above the list."""
    await make_suggestion("op000001", state=SuggestionStateEnum.APPROVED)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, state="pending", selected="op000001")

    assert resp.status_code == 200
    assert '<div id="actions" class="d-xl-none mb-3">' in resp.text
    assert 'id="inline-panel-title"' in resp.text


async def test_resolve_validation(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    await make_suggestion("ac000010", state=SuggestionStateEnum.APPROVED)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    resolve = AsyncMock()
    monkeypatch.setattr(Suggestions, "resolve", resolve)
    base = {"expected_state": "Approved", "expected_note": ""}

    same = await post_action(
        test_client, cookie, "ac000010", "resolve", {"resolution": "Approved", **base}
    )
    assert same.status_code == 400
    assert "already Approved" in same.text

    # Pending and Cleared aren't resolutions.
    for bad in ("Pending", "Cleared", "nonsense"):
        resp = await post_action(
            test_client, cookie, "ac000010", "resolve", {"resolution": bad, **base}
        )
        assert resp.status_code == 400

    resolve.assert_not_awaited()


async def test_resolution_note_starts_filled_in_and_clearing_it_removes_it(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    await make_suggestion(
        "ac000011", state=SuggestionStateEnum.APPROVED, resolved_note="Original reason"
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    page = await get_page(test_client, cookie, selected="ac000011")
    assert "Original reason</textarea>" in page.text

    resolve = AsyncMock(return_value=ResolveResult(ResolveOutcome.NO_LOG_CHANNEL))
    monkeypatch.setattr(Suggestions, "resolve", resolve)
    resp = await post_action(
        test_client,
        cookie,
        "ac000011",
        "resolve",
        {
            "resolution": "Rejected",
            "resolved_note": "",
            "expected_state": "Approved",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    assert resolve.await_args_list[-1].kwargs["note"] is None


# --- Shared helpers ---------------------------------------------------------------


async def test_vote_counts_for() -> None:
    first = await make_suggestion("vc000001")
    second = await make_suggestion("vc000002")
    for user_id, vote in (
        (1, SuggestionsVoteTypeEnum.UpVote),
        (2, SuggestionsVoteTypeEnum.UpVote),
        (3, SuggestionsVoteTypeEnum.DownVote),
        (4, SuggestionsVoteTypeEnum.NeutralVote),
    ):
        await SuggestionVotes(
            suggestion=first, user_id=user_id, vote_type=vote.value
        ).save()

    counts = await Suggestions.vote_counts_for([first.id, second.id])

    assert counts == {first.id: (2, 1, 1), second.id: (0, 0, 0)}
    assert await first.vote_counts() == (2, 1, 1)
    assert await Suggestions.vote_counts_for([]) == {}


# --- Review fixes -----------------------------------------------------------------


async def test_a_second_moderator_is_told_to_wait(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("lk000001")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    # Another dashboard action on this suggestion is in progress.
    await w_constants.REDIS_CLIENT.set(
        f"web:suggestion-action:{GUILD_ID}:lk000001", b"1", ex=60, nx=True
    )

    resp = await post_action(
        test_client,
        cookie,
        "lk000001",
        "note",
        {"moderator_note": "Mine", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 409
    assert not (await reload("lk000001")).moderator_note  # untouched: no note


async def test_the_lock_is_released_after_an_action(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("lk000002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    base = {"expected_state": "Pending"}

    first = await post_action(
        test_client,
        cookie,
        "lk000002",
        "note",
        {"moderator_note": "One", "expected_note": "", **base},
    )
    second = await post_action(
        test_client,
        cookie,
        "lk000002",
        "note",
        {"moderator_note": "Two", "expected_note": note_hash("One"), **base},
    )

    assert first.status_code == second.status_code == 303
    assert (await reload("lk000002")).moderator_note == "Two"
    assert (
        await w_constants.REDIS_CLIENT.get(f"web:suggestion-action:{GUILD_ID}:lk000002")
        is None
    )


async def test_note_on_a_resolved_suggestion_keeps_its_message_resolved(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("rs000001", state=SuggestionStateEnum.APPROVED)
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "rs000001",
        "note",
        {
            "moderator_note": "Shipping Friday",
            "expected_state": "Approved",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    no_discord.queue_edit.assert_awaited_once_with(exclude_buttons=True, as_resolved=True)


async def test_note_on_a_pending_suggestion_keeps_its_buttons(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("rs000002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    await post_action(
        test_client,
        cookie,
        "rs000002",
        "note",
        {"moderator_note": "Looking", "expected_state": "Pending", "expected_note": ""},
    )

    no_discord.queue_edit.assert_awaited_once_with(
        exclude_buttons=False, as_resolved=False
    )


async def test_discord_failing_after_the_save_warns_instead_of_erroring(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    await make_suggestion("de000001")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    async def saves_then_fails(suggestion, *, state, **kwargs):  # noqa: ARG001
        suggestion.state = state
        await suggestion.save()
        message = "Discord didn't answer"
        raise TimeoutError(message)

    monkeypatch.setattr(Suggestions, "resolve", saves_then_fails)

    resp = await post_action(
        test_client,
        cookie,
        "de000001",
        "resolve",
        {"resolution": "Approved", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.status_code == 303
    assert (await reload("de000001")).state is SuggestionStateEnum.APPROVED


async def test_a_failed_note_only_change_is_not_reported_as_saved(
    redis_client, monkeypatch
) -> None:
    """The state alone can't tell: a note-only change keeps the same state."""
    suggestion = await make_suggestion(
        "de000003", state=SuggestionStateEnum.APPROVED, resolved_note="Old reason"
    )
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        suggestions_controller,
        "alert",
        lambda _request, message, level="info": alerts.append((level, message)),
    )
    failed = suggestions_controller.SuggestionController._resolve_failed

    # Discord failed before the new note was saved: nothing changed.
    await failed(
        Mock(),
        Mock(),
        GUILD_ID,
        suggestion,
        SuggestionStateEnum.APPROVED,
        "Better reason",
        "Resolution note on de000003 updated.",
    )
    assert alerts[-1][0] == "error"
    assert "Couldn't resolve de000003" in alerts[-1][1]

    # Saved, then Discord failed: say it's done, but the message may lag.
    stored = await reload("de000003")
    stored.resolved_note = "Better reason"
    await stored.save([Suggestions.resolved_note])
    await failed(
        Mock(),
        Mock(),
        GUILD_ID,
        suggestion,
        SuggestionStateEnum.APPROVED,
        "Better reason",
        "Resolution note on de000003 updated.",
    )
    assert alerts[-1][0] == "warning"
    assert alerts[-1][1].startswith("Resolution note on de000003 updated.")


async def test_discord_failing_on_the_dm_still_saves_the_note(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("de000002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    no_discord.notify.side_effect = TimeoutError("Discord didn't answer")

    resp = await post_action(
        test_client,
        cookie,
        "de000002",
        "note",
        {
            "moderator_note": "Saved anyway",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    assert (await reload("de000002")).moderator_note == "Saved anyway"


async def test_nul_in_a_search_does_not_error(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("ed000001", text="Still listed")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, q="Sti\x00ll")

    assert resp.status_code == 200
    assert "Still listed" in resp.text


# --- Guild home card --------------------------------------------------------------


async def test_guild_home_lists_the_newest_suggestions(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    for n in range(8):
        await make_suggestion(f"hm00000{n}", text=f"Home idea {n}")
    await make_suggestion(
        "hmclear1", text="Cleared idea", state=SuggestionStateEnum.CLEARED
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, url=f"/guilds/{GUILD_ID}")

    assert resp.status_code == 200
    assert 'id="suggestions"' in resp.text
    # The six newest, each linking to its own page.
    for n in range(2, 8):
        assert f"Home idea {n}" in resp.text
        assert f"/guilds/{GUILD_ID}/suggestions/hm00000{n}" in resp.text
    assert "Home idea 1" not in resp.text
    assert "Cleared idea" not in resp.text
    assert "View all 8 suggestions" in resp.text


async def test_guild_home_rows_open_the_side_panel_for_managers(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("mg000001", text="Manage me")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    recent = await get_page(test_client, cookie, url=f"/guilds/{GUILD_ID}")
    pending = await get_page(
        test_client, cookie, url=f"/guilds/{GUILD_ID}", suggestions="pending"
    )

    # The list, filtered like the tab, with the suggestion open in the panel.
    assert f"/guilds/{GUILD_ID}/suggestions?selected=mg000001#actions" in recent.text
    assert (
        f"/guilds/{GUILD_ID}/suggestions?state=pending&amp;selected=mg000001"
        "#actions" in pending.text
    )
    assert f'href="/guilds/{GUILD_ID}/suggestions/mg000001"' not in recent.text


async def test_guild_home_my_suggestions_tab(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )
    me = await signed_in_discord_id()
    await make_suggestion("ms000001", text="My own idea", user_id=me)
    await make_suggestion(
        "ms000002", text="My anonymous idea", author="Anonymous", user_id=me
    )
    await make_suggestion("ms000003", text="Someone else's idea")

    resp = await get_page(
        test_client, cookie, url=f"/guilds/{GUILD_ID}", suggestions="mine"
    )

    assert resp.status_code == 200
    assert "My suggestions" in resp.text
    assert "My own idea" in resp.text
    assert "My anonymous idea" in resp.text  # their own, so shown to them
    assert "Someone else" not in resp.text
    assert "View all 2 of yours" in resp.text
    assert f"/guilds/{GUILD_ID}/suggestions?mine=1" in resp.text


async def test_my_suggestions_are_always_the_viewers_own(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    """The list filters by the signed-in user: nothing in the URL can change whose."""
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )
    await make_suggestion(
        "ms000004", text="The viewer idea", user_id=await signed_in_discord_id()
    )
    await make_suggestion("ms000005", text="Hidden author's idea", author="Anonymous")

    resp = await get_page(
        test_client, cookie, mine="1", author_id="111", user_id="111", author="111"
    )

    assert resp.status_code == 200
    assert "The viewer idea" in resp.text
    assert "Hidden author" not in resp.text
    assert "My suggestions" in resp.text  # in the filter summary
    # No button for it on the page, but searching keeps it.
    assert '<input type="hidden" name="mine" value="1">' in resp.text
    assert 'id="filter-mine"' not in resp.text


def test_mine_takes_the_user_from_the_caller_not_the_params() -> None:
    filters = ListFilters.from_params(
        Params([("mine", "1"), ("author_id", "111")]), user_id=USER_ID
    )
    assert filters.mine
    assert filters.author_id == USER_ID
    assert filters.query_items() == [("mine", "1")]
    assert ListFilters.from_params(Params([]), user_id=USER_ID).author_id is None


async def test_guild_home_pending_tab(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("hp000001", text="Waiting on a decision")
    await make_suggestion(
        "hp000002", text="Already decided", state=SuggestionStateEnum.APPROVED
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(
        test_client, cookie, url=f"/guilds/{GUILD_ID}", suggestions="pending"
    )

    assert "Waiting on a decision" in resp.text
    assert "Already decided" not in resp.text
    assert f"/guilds/{GUILD_ID}/suggestions?state=pending" in resp.text
    assert "View all 1 pending" in resp.text


async def test_guild_home_with_no_suggestions(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(
        test_client, cookie, url=f"/guilds/{GUILD_ID}", suggestions="nonsense"
    )

    assert resp.status_code == 200
    assert "No suggestions yet" in resp.text


# --- In-place resolution changes and anonymous moderators --------------------------


async def test_changing_a_logged_resolution_edits_the_log_message(monkeypatch) -> None:
    suggestion = await make_suggestion(
        "ip000001", state=SuggestionStateEnum.APPROVED, channel_id=555, message_id=777
    )
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.log_channel_id = 555
    guild_config.keep_logs = False
    guild_config.auto_archive_threads = False
    await guild_config.save()
    queue_edit = AsyncMock()
    monkeypatch.setattr(Suggestions, "queue_message_edit", queue_edit)
    monkeypatch.setattr(Suggestions, "notify_users_of_resolution", AsyncMock())
    rest = Mock()

    # Loaded as the bot and dashboard load it: with the guild settings saved above.
    suggestion = await Suggestions.fetch_suggestion("ip000001", GUILD_ID)
    assert suggestion is not None
    result = await suggestion.resolve(
        state=SuggestionStateEnum.IMPLEMENTED,
        note=None,
        anonymously=False,
        resolver_id=USER_ID,
        resolver_display_name="Skelmis",
        rest=rest,
        localisations=Mock(),
    )

    assert result.outcome is ResolveOutcome.KEPT_LOGS
    queue_edit.assert_awaited_once_with(exclude_buttons=True, as_resolved=True)
    rest.fetch_channel.assert_not_called()  # nothing reposted
    stored = await reload("ip000001")
    assert stored.state is SuggestionStateEnum.IMPLEMENTED
    assert (stored.channel_id, stored.message_id) == (555, 777)


async def test_moving_to_the_log_keeps_changes_made_while_discord_was_busy(
    monkeypatch,
) -> None:
    """Saving the log message's location doesn't undo a note added meanwhile."""
    suggestion = await make_suggestion("ip000002", channel_id=111, message_id=222)
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.log_channel_id = 555
    guild_config.keep_logs = False
    guild_config.auto_archive_threads = False
    await guild_config.save()
    monkeypatch.setattr(Suggestions, "as_components", AsyncMock(return_value=[]))
    monkeypatch.setattr(Suggestions, "notify_users_of_resolution", AsyncMock())
    monkeypatch.setattr(type(guild_config), "queue_sticky_button_edit", AsyncMock())

    async def post_log_message(**_kwargs: Any) -> Mock:
        # Someone adds a note from the bot while the log message is posted.
        await Suggestions.update({Suggestions.moderator_note: "Added meanwhile"}).where(
            Suggestions.sID == "ip000002"
        )
        return Mock(channel_id=555, id=888)

    rest = Mock()
    rest.fetch_channel = AsyncMock(return_value=Mock(send=post_log_message))
    rest.fetch_message = AsyncMock(return_value=Mock(delete=AsyncMock()))

    # Loaded as the bot and dashboard load it: with the guild settings saved above.
    suggestion = await Suggestions.fetch_suggestion("ip000002", GUILD_ID)
    assert suggestion is not None
    result = await suggestion.resolve(
        state=SuggestionStateEnum.APPROVED,
        note=None,
        anonymously=False,
        resolver_id=USER_ID,
        resolver_display_name="Skelmis",
        rest=rest,
        localisations=Mock(),
    )

    assert result.outcome is ResolveOutcome.MOVED_TO_LOG
    stored = await reload("ip000002")
    assert stored.state is SuggestionStateEnum.APPROVED
    assert (stored.channel_id, stored.message_id) == (555, 888)
    assert stored.moderator_note == "Added meanwhile"


async def test_no_log_channel_changes_nothing(monkeypatch) -> None:
    """Logs aren't kept and there's no log channel: refused before anything is saved."""
    await make_suggestion("ip000003", channel_id=111, message_id=222)
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.keep_logs = False
    guild_config.log_channel_id = None
    await guild_config.save()
    queue_edit = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(Suggestions, "queue_message_edit", queue_edit)
    monkeypatch.setattr(Suggestions, "notify_users_of_resolution", notify)
    rest = Mock()
    suggestion = await Suggestions.fetch_suggestion("ip000003", GUILD_ID)
    assert suggestion is not None

    result = await suggestion.resolve(
        state=SuggestionStateEnum.APPROVED,
        note="Sounds good",
        anonymously=False,
        resolver_id=USER_ID,
        resolver_display_name="Skelmis",
        rest=rest,
        localisations=Mock(),
    )

    assert result.outcome is ResolveOutcome.NO_LOG_CHANNEL
    stored = await reload("ip000003")
    assert stored.state is SuggestionStateEnum.PENDING
    assert stored.resolved_by is None
    assert stored.resolved_at is None
    assert not stored.resolved_note
    queue_edit.assert_not_awaited()
    notify.assert_not_awaited()
    rest.fetch_channel.assert_not_called()  # no thread archived either


async def test_anonymous_note_when_the_guild_allows_it(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("an100001")
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.allow_anonymous_moderators = True
    await guild_config.save()
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    page = await get_page(test_client, cookie, selected="an100001")
    assert "Act anonymously" in page.text

    resp = await post_action(
        test_client,
        cookie,
        "an100001",
        "note",
        {
            "moderator_note": "From the team",
            "anonymously": "1",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    stored = await reload("an100001")
    assert stored.moderator_note == "From the team"
    assert stored.moderator_note_added_by_display_text == "Anonymous"


async def test_anonymous_is_refused_when_the_guild_does_not_allow_it(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    await make_suggestion("an100002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    resolve = AsyncMock()
    monkeypatch.setattr(Suggestions, "resolve", resolve)

    page = await get_page(test_client, cookie, selected="an100002")
    assert "Act anonymously" not in page.text

    resp = await post_action(
        test_client,
        cookie,
        "an100002",
        "resolve",
        {
            "resolution": "Approved",
            "anonymously": "1",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    assert resp.status_code == 409
    resolve.assert_not_awaited()
    assert (await reload("an100002")).state is SuggestionStateEnum.PENDING


async def test_action_redirects_are_paths_not_urls(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("rd000001")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "rd000001",
        "note",
        {"moderator_note": "Hi", "expected_state": "Pending", "expected_note": ""},
    )

    assert resp.headers["location"].startswith(f"/guilds/{GUILD_ID}/suggestions")


# --- Caching ------------------------------------------------------------------------


async def test_list_is_cached_for_a_short_while(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("ca000001", text="Cached text")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )
    assert "Cached text" in (await get_page(test_client, cookie)).text

    # A change made elsewhere (the bot) shows once the 30 seconds are up.
    stored = await reload("ca000001")
    stored.suggestion = "Changed in Discord"
    await stored.save()

    resp = await get_page(test_client, cookie)
    assert "Cached text" in resp.text
    assert "Changed in Discord" not in resp.text


async def test_a_dashboard_edit_refreshes_the_cached_list(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("ca000002")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    before = await get_page(test_client, cookie, state="pending")
    assert "Has moderator note" not in before.text
    home_before = await get_page(test_client, cookie, url=f"/guilds/{GUILD_ID}")
    assert "Has moderator note" not in home_before.text

    await post_action(
        test_client,
        cookie,
        "ca000002",
        "note",
        {"moderator_note": "Noted", "expected_state": "Pending", "expected_note": ""},
    )

    # Both views cached before the edit now show it, without waiting.
    assert (
        "Has moderator note"
        in (await get_page(test_client, cookie, state="pending")).text
    )
    assert (
        "Has moderator note"
        in (await get_page(test_client, cookie, url=f"/guilds/{GUILD_ID}")).text
    )


# --- Usability -------------------------------------------------------------------


async def test_every_state_is_shown_by_default(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("us000001", text="Waiting")
    await make_suggestion(
        "us000002", text="Done already", state=SuggestionStateEnum.APPROVED
    )
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie)
    assert "Waiting" in resp.text
    assert "Done already" in resp.text
    # Every state is ticked in the dropdown, which says so.
    ticked = re.findall(r'name="state"\s+value="\w+"[^>]*\schecked>', resp.text)
    assert len(ticked) == len(FILTER_STATES)
    assert "All states</button>" in resp.text

    pending = await get_page(test_client, cookie, state="pending")
    assert "Waiting" in pending.text
    assert "Done already" not in pending.text


async def test_rows_keep_alternating_around_the_selected_one(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    """table-striped counts every row, so the panel's rows must come in a pair."""
    for n in range(4):
        await make_suggestion(f"st00000{n}")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, selected="st000002")

    body = resp.text.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    # Top-level rows only: the panel's card has no table of its own.
    rows = re.findall(r"<tr\b[^>]*>", body)
    data_rows = [i for i, tag in enumerate(rows) if "position-relative" in tag]
    assert len(data_rows) == 4
    # The CSS stripes odd positions: data rows must alternate between odd and even.
    parities = [i % 2 for i in data_rows]
    assert all(a != b for a, b in zip(parities, parities[1:], strict=False))


async def test_clear_filters_also_clears_the_selection(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("cf000001", text="Clear me")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(
        test_client,
        cookie,
        q="Clear",
        state="pending",
        sort="oldest",
        selected="cf000001",
    )

    clear = re.search(r'href="([^"]*)">Clear filters', resp.text)
    assert clear is not None
    assert clear.group(1) == f"/guilds/{GUILD_ID}/suggestions?sort=oldest"


async def test_nothing_is_pre_picked_when_resolving(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("us000003")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, selected="us000003")
    assert 'name="resolution"' in resp.text
    assert (
        " checked"
        not in resp.text.split('name="resolution"', 1)[1].split("</fieldset>", 1)[0]
    )


async def test_the_current_note_is_ready_to_edit(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("us000004", moderator_note="Typo in thsi note")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await get_page(test_client, cookie, selected="us000004")
    assert "Typo in thsi note</textarea>" in resp.text


async def test_a_refused_note_keeps_what_was_typed(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("us000005", moderator_note="Someone else's")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "us000005",
        "note",
        {
            "moderator_note": "My long careful note",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    assert resp.status_code == 409
    assert "My long careful note</textarea>" in resp.text


async def test_resolving_moves_on_to_the_next_pending_one(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("nx000001")
    await make_suggestion("nx000002")
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.keep_logs = True  # edits in place: no Discord channels needed
    guild_config.auto_archive_threads = False
    await guild_config.save()
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    # Newest first: nx000002, then nx000001.
    resp = await post_action(
        test_client,
        cookie,
        "nx000002",
        "resolve",
        {
            "resolution": "Approved",
            "state": "pending",
            "expected_state": "Pending",
            "expected_note": "",
        },
    )

    location = urlsplit(resp.headers["location"])
    assert parse_qs(location.query)["selected"] == ["nx000001"]
    assert location.fragment == "actions"
    # Notified the way the bot's /resolve does it.
    no_discord.notify_resolution.assert_awaited_once()


async def test_a_member_can_get_back_to_the_filtered_list(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("bk000001", text="Find me again")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    listing = await get_page(test_client, cookie, q="Find", sort="oldest")
    assert "/suggestions/bk000001?list=" in listing.text

    page = await get_page(
        test_client,
        cookie,
        url=f"/guilds/{GUILD_ID}/suggestions/bk000001",
        list="q=Find&sort=oldest&next=https%3A%2F%2Fevil.example",
    )
    assert "Back to suggestions" in page.text
    assert "q=Find" in page.text
    assert "evil.example" not in page.text


async def test_sorting_by_recently_changed_shows_the_changed_date(
    test_client, patch_saq, patch_discord_get, redis_client
) -> None:
    await make_suggestion("ch000001")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MEMBER_PERMISSIONS, email=EMAIL
    )

    assert (
        ">Changed</th>"
        in (await get_page(test_client, cookie, sort="recently_changed")).text
    )
    assert ">Created</th>" in (await get_page(test_client, cookie)).text


# --- Second review ------------------------------------------------------------------


async def test_saving_an_unchanged_note_does_nothing(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    await make_suggestion("rv000001", moderator_note="Same as before")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "rv000001",
        "note",
        {
            "moderator_note": "Same as before",
            "expected_state": "Pending",
            "expected_note": note_hash("Same as before"),
        },
    )

    assert resp.status_code == 303
    no_discord.queue_edit.assert_not_awaited()
    no_discord.notify.assert_not_awaited()


async def test_changing_only_the_resolution_note(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord
) -> None:
    """Edited in place and notified, as the bot's /resolve with the same state is."""
    await make_suggestion(
        "rv000002",
        state=SuggestionStateEnum.APPROVED,
        resolved_note="Old reason",
        channel_id=555,
        message_id=777,
    )
    guild_config = await configs.ensure_guild_config(GUILD_ID)
    guild_config.auto_archive_threads = False
    await guild_config.save()
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )

    resp = await post_action(
        test_client,
        cookie,
        "rv000002",
        "resolve",
        {
            "resolution": "Approved",
            "resolved_note": "Better reason",
            "expected_state": "Approved",
            "expected_note": "",
        },
    )

    assert resp.status_code == 303
    stored = await reload("rv000002")
    assert stored.state is SuggestionStateEnum.APPROVED
    assert stored.resolved_note == "Better reason"
    assert (stored.channel_id, stored.message_id) == (555, 777)  # not reposted
    no_discord.queue_edit.assert_awaited_once_with(exclude_buttons=True, as_resolved=True)
    no_discord.notify_resolution.assert_awaited_once()


async def test_an_edit_rebuilds_only_the_most_recent_views(
    test_client, patch_saq, patch_discord_get, redis_client, no_discord, monkeypatch
) -> None:
    from web.util import suggestion_list

    monkeypatch.setattr(suggestion_list, "REFRESHED_VIEWS", 1)
    await make_suggestion("rv000003", text="Searchable thing")
    cookie = signed_in(
        redis_client, patch_discord_get, permissions=MANAGER_PERMISSIONS, email=EMAIL
    )
    await get_page(test_client, cookie, q="Searchable")  # older view: dropped
    await get_page(test_client, cookie, sort="oldest")  # newest view: rebuilt

    await post_action(
        test_client,
        cookie,
        "rv000003",
        "note",
        {"moderator_note": "Noted", "expected_state": "Pending", "expected_note": ""},
    )

    # Both show the edit: one rebuilt, the other queried afresh.
    for params in ({"q": "Searchable"}, {"sort": "oldest"}):
        assert (
            "Has moderator note" in (await get_page(test_client, cookie, **params)).text
        )
