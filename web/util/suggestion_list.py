"""Filters, queries and display rows for the guild suggestions list page.

Everything here is server-rendered: the page is a GET form, and these turn its
query string into one database query for the page of rows, one batched query for
their votes and one grouped count per state. No Discord API calls happen here.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, cast, Literal
from urllib.parse import parse_qsl, urlencode

from litestar.datastructures import MultiDict
from piccolo.custom_types import Combinable
from piccolo.query.functions.aggregate import Count
from piccolo.querystring import QueryString

from bot.constants import DEFAULT_DOWN_VOTE, DEFAULT_NEUTRAL_VOTE, DEFAULT_UP_VOTE
from shared.tables import GuildConfigs, Suggestions, SuggestionStateEnum, SuggestionVotes
from shared.tables.suggestions_vote import SuggestionsVoteTypeEnum
from web import constants
from web.guild_settings import form_text, form_values
from web.util.suggestion_display import person, timestamp

if TYPE_CHECKING:
    from multidict import MultiMapping
    from piccolo.columns.combination import Where

PAGE_SIZE = 15
HOME_SIZE = 6
"""Rows on the guild home page's suggestions card."""
HOME_TABS: dict[str, str] = {
    "recent": "Recent",
    "pending": "Pending",
    "mine": "My suggestions",
}
MIN_QUERY_LENGTH = 3
"""Shorter searches are ignored: they match almost everything."""
MAX_QUERY_LENGTH = 100
"""Longer searches are rejected, surely don't need longer."""
EXCERPT_LENGTH = 60
"""Characters of a suggestion kept in a row's screen reader link text."""
SUMMARY_LENGTH = 140
"""Characters of a suggestion shown in a row."""
PANEL_TEXT_LENGTH = SUMMARY_LENGTH * 2
"""Characters of the selected suggestion shown in the side panel."""


def shorten(text: str, length: int) -> str:
    """``text`` cut to ``length`` characters at most, ending "…" if cut."""
    return text if len(text) <= length else text[: length - 1].rstrip() + "..."


FILTER_STATES: list[SuggestionStateEnum] = [
    SuggestionStateEnum.PENDING,
    SuggestionStateEnum.APPROVED,
    SuggestionStateEnum.REJECTED,
    SuggestionStateEnum.IMPLEMENTED,
    SuggestionStateEnum.DUPLICATE,
]
"""States shown on the list and in the filter, in display order. Never Cleared."""


def resolutions() -> list[SuggestionStateEnum]:
    """The states a suggestion can be resolved to, in display order.

    get_resolved_states() is a set, which has no fixed order, so the panel's
    choices are listed in FILTER_STATES order instead.
    """
    resolved = SuggestionStateEnum.get_resolved_states()
    return [state for state in FILTER_STATES if state in resolved]


SORTS: dict[str, str] = {
    "oldest": "Oldest first",
    "newest": "Newest first",
    "most_up": "Most up votes",
    "most_down": "Most down votes",
    "most_neutral": "Most neutral votes",
    "recently_changed": "Recently changed",
}
DEFAULT_SORT = "newest"
VOTE_SORTS: dict[str, SuggestionsVoteTypeEnum] = {
    "most_up": SuggestionsVoteTypeEnum.UpVote,
    "most_down": SuggestionsVoteTypeEnum.DownVote,
    "most_neutral": SuggestionsVoteTypeEnum.NeutralVote,
}


def sorts_for(show_neutral_vote: bool) -> dict[str, str]:
    """The sorts a guild's list offers: most neutral votes only if it allows them."""
    if show_neutral_vote:
        return SORTS

    return {value: label for value, label in SORTS.items() if value != "most_neutral"}


def note_hash(note: str | None) -> str:
    """What action forms send back as ``expected_note``; empty when there's no note."""
    if not note:
        return ""

    return hashlib.sha256(note.encode()).hexdigest()


def _escape_like(value: str) -> str:
    """No wild card searches for accidental users"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass
class ListFilters:
    """The list page's state, parsed from a query string or an action form.

    Only the names below are ever read, and :meth:`query_items` only writes them
    back out, so a redirect built from this can't be pointed anywhere else.
    """

    states: list[SuggestionStateEnum] = field(default_factory=list)
    """The states shown; empty means all of them."""
    mine: bool = False
    """Only the viewer's own suggestions (``mine=1``)."""
    author_id: int | None = None
    """Whose "mine" is: always the signed-in user, never taken from the URL, so
    nobody can list someone else's suggestions, anonymous ones included."""
    raw_query: str = ""
    """The search as sent. Empty if it was over MAX_QUERY_LENGTH."""
    query_too_long: bool = False
    """The search sent was over MAX_QUERY_LENGTH, so it isn't applied."""
    sort: str = DEFAULT_SORT
    page: int = 1
    selected: str | None = None

    @classmethod
    def from_params(
        cls, params: MultiMapping[object], *, user_id: int | None = None
    ) -> ListFilters:
        """Every state unless some are ticked; ticking all of them is the same.

        ``user_id``: the signed-in user's Discord id, which ``mine=1`` filters by.
        """
        filters = cls()
        filters.mine = form_text(params, "mine") == "1"
        filters.author_id = user_id if filters.mine else None
        # form_text/form_values throughout: a form can send a file under any name.
        wanted = set(form_values(params, "state"))
        ticked = [s for s in FILTER_STATES if s.value.lower() in wanted]
        filters.states = ticked if len(ticked) < len(FILTER_STATES) else []

        raw_query = form_text(params, "q")
        filters.query_too_long = len(raw_query) > MAX_QUERY_LENGTH
        filters.raw_query = "" if filters.query_too_long else raw_query
        sort = form_text(params, "sort") or DEFAULT_SORT
        filters.sort = sort if sort in SORTS else DEFAULT_SORT
        try:
            filters.page = max(1, int(form_text(params, "page") or 1))
        except ValueError:
            filters.page = 1

        selected = form_text(params, "selected")
        filters.selected = selected[:32] or None
        return filters

    @property
    def query(self) -> str:
        """The search actually applied: empty unless at least 3 characters."""
        q = self.raw_query.strip()
        return q if len(q) >= MIN_QUERY_LENGTH else ""

    @property
    def query_too_short(self) -> bool:
        return 0 < len(self.raw_query.strip()) < MIN_QUERY_LENGTH

    @property
    def filters_states(self) -> bool:
        return 0 < len(self.states) < len(FILTER_STATES)

    def shows(self, state: SuggestionStateEnum) -> bool:
        """Whether ``state`` is ticked in the filter: all are, until some aren't."""
        return not self.filters_states or state in self.states

    @property
    def any_active(self) -> bool:
        return bool(self.filters_states or self.mine or self.query)

    def states_label(self) -> str:
        """What the state dropdown's button says: "All states", or the ticked ones."""
        if not self.filters_states:
            return "All states"

        return ", ".join(s.value for s in self.states)

    def summary(self) -> str:
        """e.g. 'Pending, Approved · "game"'."""
        parts: list[str] = []
        if self.mine:
            parts.append("My suggestions")

        if self.filters_states:
            parts.append(self.states_label())

        if self.query:
            parts.append(f'"{self.query}"')

        return " · ".join(parts)

    def query_items(self, **overrides: object) -> list[tuple[str, str]]:
        """The whitelisted params as (name, value) pairs; overrides win but must exist in the preset."""
        values: dict[str, object] = {
            "state": (
                [s.value.lower() for s in self.states] if self.filters_states else None
            ),
            "mine": "1" if self.mine else None,
            "q": self.query or None,
            "sort": self.sort if self.sort != DEFAULT_SORT else None,
            "page": self.page if self.page > 1 else None,
            "selected": self.selected,
        }
        if unknown := overrides.keys() - values.keys():
            msg = f"Not a valid parameter: {', '.join(sorted(unknown))}"
            raise TypeError(msg)

        values.update(overrides)

        items: list[tuple[str, str]] = []
        for key, value in values.items():
            if value is None or value in ("", []):
                continue

            if isinstance(value, list):
                items.extend((key, str(v)) for v in value)

            else:
                items.append((key, str(value)))

        return items

    def url(self, base: str, **overrides: object) -> str:
        query = urlencode(self.query_items(**overrides))
        return f"{base}?{query}" if query else base


def base_where_clauses(guild_id: int, filters: ListFilters) -> list[Combinable]:
    """Add where clauses based on filters and default."""
    clauses: list[Combinable] = [
        Suggestions.guild_configuration.guild_id == guild_id,
        Suggestions.state_raw != SuggestionStateEnum.CLEARED.value,
    ]
    if filters.mine:
        # By the signed-in user only (see ListFilters.author_id).
        clauses.append(Suggestions.user_configuration.user_id == filters.author_id)

    if filters.query:
        # Only the stored display text is searched, never the user relation, so
        # anonymous suggestions can't be found by their author's real name.
        pattern = f"%{_escape_like(filters.query)}%"
        clauses.append(
            Suggestions.suggestion.ilike(pattern)
            | Suggestions.sID.ilike(pattern)
            | Suggestions.author_display_name.ilike(pattern)
        )

    return clauses


def _vote_count_sql(vote_type: SuggestionsVoteTypeEnum) -> QueryString:
    # Correlated subquery so vote sorts stay one query. The values are constants.
    # Only table names are interpolated; the vote type is a bound parameter.
    return QueryString(
        f'(SELECT COUNT(*) FROM "{SuggestionVotes._meta.tablename}" AS sv '  # noqa: S608
        f'WHERE sv."suggestion" = "{Suggestions._meta.tablename}"."id" '
        'AND sv."vote_type" = {})',
        vote_type.value,
    )


@dataclass
class ListPage:
    rows: list[dict]
    total: int
    state_counts: dict[SuggestionStateEnum, int]
    page: int
    pages: int
    page_size: int = PAGE_SIZE

    @property
    def first(self) -> int:
        return 0 if self.total == 0 else (self.page - 1) * self.page_size + 1

    @property
    def last(self) -> int:
        return min(self.page * self.page_size, self.total)

    @property
    def all_count(self) -> int:
        """Every listed suggestion, whatever the state filter (never Cleared)."""
        return sum(self.state_counts.values())


LIST_CACHE_TTL = timedelta(seconds=30)
"""How long a page of the list (or the guild home card) is served from Redis."""
MAX_CACHED_VIEWS = 50
"""Filter combinations remembered per guild, so an edit can refresh or drop them."""
REFRESHED_VIEWS = 5
"""How many of those (the most recently used) an edit rebuilds; the rest it drops."""


def _cache_key(guild_id: int, page_size: int, query: str) -> str:
    return f"web:suggestion-list:{guild_id}:{page_size}:{query}"


def _cache_index_key(guild_id: int) -> str:
    return f"web:suggestion-list:{guild_id}:views"


async def _cache_get(key: str) -> object:
    from web.controllers.oauth_controller import DISCORD_OAUTH

    return await DISCORD_OAUTH.cache_get(key)


async def _cache_set(key: str, data: dict | list) -> None:
    from web.controllers.oauth_controller import DISCORD_OAUTH

    await DISCORD_OAUTH.cache_set(key, data, ex=LIST_CACHE_TTL)


async def _cached_views(guild_id: int) -> list[list]:
    """The guild's cached views, newest first: [page_size, query] each."""
    return cast("list[list]", await _cache_get(_cache_index_key(guild_id)) or [])


def _cache_generation_key(guild_id: int) -> str:
    return f"web:suggestion-list:{guild_id}:generation"


async def _cache_generation(guild_id: int) -> int:
    """Goes up with every dashboard edit (refresh_cached_lists)."""
    return int(await constants.REDIS_CLIENT.get(_cache_generation_key(guild_id)) or 0)


def _page_to_cache(page: ListPage) -> dict:
    return {
        "rows": [{**row, "state": row["state"].value} for row in page.rows],
        "total": page.total,
        "state_counts": {s.value: n for s, n in page.state_counts.items()},
        "page": page.page,
        "pages": page.pages,
        "page_size": page.page_size,
    }


def _page_from_cache(data: dict) -> ListPage:
    return ListPage(
        rows=[
            {**row, "state": SuggestionStateEnum(row["state"])} for row in data["rows"]
        ],
        total=data["total"],
        state_counts={SuggestionStateEnum(s): n for s, n in data["state_counts"].items()},
        page=data["page"],
        pages=data["pages"],
        page_size=data["page_size"],
    )


async def _cache_page(guild_id: int, page_size: int, query: str, page: ListPage) -> None:
    await _cache_set(_cache_key(guild_id, page_size, query), _page_to_cache(page))
    # Remember this view, so refresh_cached_lists() can rebuild it after an edit.
    views = [v for v in await _cached_views(guild_id) if v != [page_size, query]]
    views = [[page_size, query], *views][:MAX_CACHED_VIEWS]
    await _cache_set(_cache_index_key(guild_id), views)


async def fetch_list_page(
    guild_id: int, filters: ListFilters, *, page_size: int = PAGE_SIZE
) -> ListPage:
    """One page of the list, from Redis for up to 30 seconds.

    Dashboard edits refresh the guild's cached pages (refresh_cached_lists), so a
    moderator sees their change at once; changes made in Discord show within 30s.
    "My suggestions" differs for every viewer, so it's always queried afresh.
    """
    if filters.mine:
        return await _query_list_page(guild_id, filters, page_size=page_size)

    query = urlencode(filters.query_items(selected=None))
    cached = await _cache_get(_cache_key(guild_id, page_size, query))
    if isinstance(cached, dict):
        return _page_from_cache(cached)

    generation = await _cache_generation(guild_id)
    page = await _query_list_page(guild_id, filters, page_size=page_size)
    if await _cache_generation(guild_id) == generation:
        # Only if no edit refreshed the cache while this was queried: the page read
        # before it mustn't go back over the refreshed one.
        await _cache_page(guild_id, page_size, query, page)

    return page


async def refresh_cached_lists(guild_id: int) -> None:
    """After a dashboard edit: rebuild the guild's most used views, drop the rest.

    Bounded, so an edit stays quick however many searches were cached meanwhile;
    a dropped view is simply queried afresh the next time someone opens it.
    """
    generation_key = _cache_generation_key(guild_id)
    generation = await constants.REDIS_CLIENT.incr(generation_key)
    # Outlives any cached page, so a page can't see the count start again.
    await constants.REDIS_CLIENT.expire(generation_key, LIST_CACHE_TTL * 10)
    views = await _cached_views(guild_id)
    kept, dropped = views[:REFRESHED_VIEWS], views[REFRESHED_VIEWS:]
    for page_size, query in dropped:
        await constants.REDIS_CLIENT.delete(_cache_key(guild_id, page_size, query))

    # Forget the dropped ones too, so the next edit doesn't go through them again.
    await _cache_set(_cache_index_key(guild_id), kept)
    for page_size, query in reversed(kept):
        filters = ListFilters.from_params(
            MultiDict(parse_qsl(query, keep_blank_values=True))
        )
        page = await _query_list_page(guild_id, filters, page_size=page_size)
        if await _cache_generation(guild_id) != generation:
            # A later edit's refresh has newer pages to write: leave it to that.
            return

        await _cache_page(guild_id, page_size, query, page)


async def _query_list_page(
    guild_id: int, filters: ListFilters, *, page_size: int = PAGE_SIZE
) -> ListPage:
    """Rows + votes + per-state counts: three queries, whatever the page size."""
    base = base_where_clauses(guild_id, filters)

    count_rows = await (
        Suggestions.select(Suggestions.state_raw, Count())
        .where(*base)
        .group_by(Suggestions.state_raw)
    )
    raw_counts = {row["state_raw"]: row["count"] for row in count_rows}
    state_counts = {s: raw_counts.get(s.value, 0) for s in FILTER_STATES}

    shown_states = filters.states if filters.filters_states else FILTER_STATES
    total = sum(state_counts[s] for s in shown_states)
    pages = max(1, math.ceil(total / page_size))
    page = min(filters.page, pages)

    query = Suggestions.objects().where(*base)
    if filters.filters_states:
        query = query.where(Suggestions.state_raw.is_in([s.value for s in shown_states]))

    if filters.sort == "oldest":
        query = query.order_by(Suggestions.created_at, Suggestions.id)

    elif filters.sort in VOTE_SORTS:
        query = query.order_by(
            _vote_count_sql(VOTE_SORTS[filters.sort]), ascending=False
        ).order_by(Suggestions.created_at, Suggestions.id, ascending=False)

    elif filters.sort == "recently_changed":
        query = query.order_by(
            Suggestions.last_modified_at, Suggestions.id, ascending=False
        )

    else:
        query = query.order_by(Suggestions.created_at, Suggestions.id, ascending=False)

    suggestions = await query.limit(page_size).offset((page - 1) * page_size)
    votes = await Suggestions.vote_counts_for([s.id for s in suggestions])
    rows = [display_row(s, votes[s.id]) for s in suggestions]
    return ListPage(
        rows=rows,
        total=total,
        state_counts=state_counts,
        page=page,
        pages=pages,
        page_size=page_size,
    )


async def voting_display(guild_id: int, guild_config: GuildConfigs | None = None) -> dict:
    """The guild's vote emojis and whether it shows neutral votes.

    Pass the config if it's loaded (with its premium row). Otherwise it's looked up
    the way ensure_guild_config() reads it, but not created: a page view shouldn't
    add rows, and a guild with no config has the bot's default emojis.
    """
    if guild_config is None:
        guild_config = await GuildConfigs.objects(GuildConfigs.premium).get(
            GuildConfigs.guild_id == guild_id
        )

    if guild_config is None:
        return {
            "up_vote_emoji": DEFAULT_UP_VOTE,
            "down_vote_emoji": DEFAULT_DOWN_VOTE,
            "neutral_vote_emoji": DEFAULT_NEUTRAL_VOTE,
            # As the bot creates the config: neutral votes are on by default.
            "show_neutral_vote": bool(GuildConfigs.allow_neutral_votes.default),
        }

    up, down, neutral = await guild_config.get_voting_emojis()
    return {
        "up_vote_emoji": up,
        "down_vote_emoji": down,
        "neutral_vote_emoji": neutral,
        "show_neutral_vote": bool(guild_config.allow_neutral_votes),
    }


async def guild_home_suggestions(
    guild_id: int,
    tab: Literal["recent", "pending", "mine"] | None,
    *,
    user_id: int | None,
) -> dict:
    """The guild home card: the newest few, of a tab's choosing.

    Recent is every state, Pending just those, and My suggestions the viewer's own
    (``user_id``, their Discord id).

    Uses the list page's own query, so the counts and rows always agree with it.
    """
    tab = tab if tab in HOME_TABS else "recent"
    filters = ListFilters(
        states=[SuggestionStateEnum.PENDING] if tab == "pending" else [],
        mine=tab == "mine",
        author_id=user_id if tab == "mine" else None,
    )
    page = await fetch_list_page(guild_id, filters, page_size=HOME_SIZE)
    return {
        "suggestions_tab": tab,
        "suggestions_tabs": HOME_TABS,
        "suggestions_page": page,
        "suggestions_pending": page.state_counts[SuggestionStateEnum.PENDING],
        # "View all" opens the list with the same filter as the tab, and so does
        # a manager's click on a row, with that suggestion open in the side panel.
        "suggestions_filters": filters,
        "suggestions_list_query": urlencode(filters.query_items()),
        **await voting_display(guild_id),
    }


def display_row(suggestion: Suggestions, votes: tuple[int, int, int]) -> dict:
    """One list row. Uses only stored text: no avatars, no Discord API calls."""
    up, down, neutral = votes
    text = suggestion.suggestion or ""
    return {
        "sid": suggestion.sID,
        "state": suggestion.state,
        "excerpt": shorten(text, EXCERPT_LENGTH),
        "summary": shorten(text, SUMMARY_LENGTH),
        "submitter": person(suggestion.author_display_name),
        "created": timestamp(suggestion.created_at),
        "changed": timestamp(suggestion.last_modified_at),
        "has_image": bool(suggestion.image_urls),
        "has_moderator_note": bool(suggestion.moderator_note),
        "has_resolution_note": bool(suggestion.resolved_note),
        "up": up,
        "down": down,
        "neutral": neutral,
    }
