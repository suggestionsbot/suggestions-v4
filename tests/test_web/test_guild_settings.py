"""Unit tests for the settings popups.

Each static template is read back as a browser sends it, through the
controller's hard-coded lists and the bot's rules (web/guild_settings.py).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jinja2
import pytest
from multidict import MultiDict

from shared.tables import GuildConfigs, PremiumGuildConfigs
from shared.tables.premium_guild_config import MAX_COOLDOWN_AMOUNT
from shared.utils.locales import GUILD_LANGUAGES
from tests.test_web.browser_forms import FormData, browser_forms, replace
from web import guild_home, guild_settings
from web.controllers import guilds_controller
from web.controllers.guilds_controller import (
    CHANNELS,
    COOLDOWN_PERIODS,
    EMOJIS,
    INVERTED_SWITCHES,
    LANGUAGES,
    POPUPS,
    PREFIXES,
    SWITCHES,
    GuildController,
    read_form,
    get_current_value_for_col,
)
from web.guild_settings import (
    MAX_DIGITS,
    SettingsError,
    form_text,
    form_values,
    join_prefix,
    read_channel,
    get_setup_problems,
    split_prefix,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

GUILD_CHANNELS = {1, 2, 3}
GUILD_ROLES = {111, 222, 333}
CHANNEL_OPTIONS = [(1, "#suggestions"), (2, "#logs"), (3, "#updates")]
ROLE_OPTIONS = [(222, "@Mods"), (111, "@Members"), (333, "@Helpers")]
PREMIUM_COLUMNS = set(POPUPS["premium"][1])
TEMPLATES = Path(__file__).resolve().parents[2] / "web" / "templates"


def make_config(**columns: Any) -> GuildConfigs:  # noqa: ANN401 -- any column's value
    """An unsaved, set-up GuildConfigs with its premium row; columns override."""
    premium_columns: dict[str, Any] = {
        k: v for k, v in columns.items() if k in PREMIUM_COLUMNS
    }
    guild_columns: dict[str, Any] = {
        "guild_id": 1,
        "suggestions_channel_id": 1,
        "log_channel_id": 2,
        **{k: v for k, v in columns.items() if k not in PREMIUM_COLUMNS},
    }
    config = GuildConfigs(**guild_columns)
    config.premium = PremiumGuildConfigs(guild_id=1, **premium_columns)
    return config


TEMPLATE_ENV = jinja2.Environment(
    loader=jinja2.FileSystemLoader(TEMPLATES),
    autoescape=True,
    undefined=jinja2.StrictUndefined,  # a variable the page lacks fails here
)


def url_for(_name: str, **params: object) -> str:
    """As Litestar's checks it: guild routes declare ``{guild_id:int}``."""
    guild_id = params["guild_id"]
    assert isinstance(guild_id, int), f"guild_id must be an int, not {guild_id!r}"
    return f"/guilds/{guild_id}/settings/{params['section_id']}"


def popup_html(popup: str, config: GuildConfigs, *, has_premium: bool = True) -> str:
    """The real popup template, with what the guild page gives it."""
    return TEMPLATE_ENV.get_template(f"guilds/settings/sections/{popup}.jinja").render(
        guild_config=config,
        guild_id=1,
        channel_options=CHANNEL_OPTIONS,
        role_options=ROLE_OPTIONS,
        has_premium=has_premium,
        languages=LANGUAGES,
        cooldown_periods=COOLDOWN_PERIODS,
        split_prefix=split_prefix,
        csrf_input="",
        url_for=url_for,
    )


def form_for(
    popup: str,
    config: GuildConfigs,
    edits: Mapping[str, object] | None = None,
    /,
    *,
    has_premium: bool = True,
    **named_edits: object,
) -> FormData:
    """What the browser sends for the real popup, plus the member's edits.

    Edits come as ``edits`` (for keys built at runtime) or by name. An edit of
    None unticks or removes a field; a list sends several values.
    """
    (form,) = browser_forms(popup_html(popup, config, has_premium=has_premium)).values()
    for key, value in {**(edits or {}), **named_edits}.items():
        if value is None:
            replace(form, key)
        elif isinstance(value, list):
            replace(form, key, *(str(v) for v in value))
        else:
            replace(form, key, str(value))

    return form


@pytest.mark.parametrize(
    "columns",
    [
        {"cooldown_amount": 0},
        {"primary_language_raw": "xx-old"},
        {"log_channel_id": 999},  # deleted since
        {"suggestions_prefix": "@everyone new idea"},
    ],
)
def test_saved_values_outside_the_forms_limits_save_unchanged(columns: dict) -> None:
    config = make_config(**columns)
    for section_id in POPUPS:
        form = form_for(section_id, config)
        assert read_form(section_id, form, config, GUILD_CHANNELS) == {}


@pytest.mark.parametrize(
    ("section_id", "edits", "error"),
    [
        ("messages", {"update_channel_id": "555"}, "from the list"),  # another guild's
        ("messages", {"update_channel_id": "9" * 40}, "from the list"),
        ("messages", {"update_channel_id": "²"}, "from the list"),
        ("messages", {"update_channel_id": "9" * 5000}, "from the list"),  # not a 500
        ("premium", {"cooldown_amount": "9" * 5000}, "whole number"),
        ("premium", {"suggestions_prefix_roles": ["9" * 5000]}, "Choose roles for"),
        ("premium", {"suggestions_prefix": "hi <@&1>"}, "@everyone or @here"),  # guild 1
        ("messages", {"primary_language_raw": "xx-evil"}, "from the list"),
        ("premium", {"cooldown_period": "Year"}, "from the list"),
        ("premium", {"cooldown_amount": "²"}, "whole number"),
        ("premium", {"cooldown_amount": "0"}, "whole number"),
        ("premium", {"cooldown_amount": "9" * 15}, "whole number"),
        ("premium", {"suggestions_prefix": "hi @everyone"}, "@everyone or @here"),
        ("premium", {"queued_suggestions_prefix": "@here"}, "@everyone or @here"),
    ],
)
def test_refuses_values_the_form_never_offered(
    section_id: str, edits: dict, error: str
) -> None:
    config = make_config()
    form = form_for(section_id, config, edits)
    with pytest.raises(SettingsError, match=error):
        read_form(section_id, form, config, GUILD_CHANNELS)


def test_custom_bots_may_ping_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guild_settings, "IS_CUSTOM_BOT", True)
    config = make_config()
    form = form_for("premium", config, suggestions_prefix="@everyone")
    changes = read_form("premium", form, config, set())
    assert changes == {"suggestions_prefix": "@everyone"}


@pytest.mark.parametrize(("amount", "saved"), [("1", 1), ("1000", 1000), ("", None)])
def test_cooldown_is_capped_like_the_bot(amount: str, saved: int | None) -> None:
    config = make_config(cooldown_amount=3)
    form = form_for("premium", config, cooldown_amount=amount)
    assert read_form("premium", form, config, set()) == {"cooldown_amount": saved}


def test_cooldown_over_the_cap_is_refused() -> None:
    config = make_config()
    form = form_for("premium", config, cooldown_amount=str(MAX_COOLDOWN_AMOUNT + 1))
    with pytest.raises(SettingsError, match="from 1 to 1,000"):
        read_form("premium", form, config, set())


def test_valid_edits_are_returned_as_column_values() -> None:
    config = make_config()
    form = form_for("premium", config, cooldown_amount="3", cooldown_period="Day")
    changes = read_form("premium", form, config, set())
    assert changes == {"cooldown_amount": 3, "cooldown_period": "Day"}

    form = form_for("messages", config, update_channel_id="3")
    assert read_form("messages", form, config, GUILD_CHANNELS) == {"update_channel_id": 3}


@pytest.mark.parametrize(
    ("column", "saved"),
    [("suggestions_prefix", "Hello"), ("up_vote_emoji", "👍"), ("cooldown_amount", 3)],
)
def test_blanking_a_premium_setting_restores_the_default(
    column: str, saved: object
) -> None:
    config = make_config(**{column: saved})
    form = form_for("premium", config, {column: ""})
    assert read_form("premium", form, config, set()) == {column: None}


def test_inverted_switch_saves_the_opposite() -> None:
    config = make_config()  # DMs on: generic_dm_messages_disabled is False
    form = form_for("messages", config, generic_dm_messages_disabled=None)  # unticked
    assert read_form("messages", form, config, set()) == {
        "generic_dm_messages_disabled": True
    }


def test_refuses_a_save_that_breaks_setup() -> None:
    # Resolved suggestions kept in place, and no log channel set yet:
    config = make_config(keep_logs=True, log_channel_id=None)
    form = form_for("resolved", config, keep_logs=None)  # stop keeping them
    with pytest.raises(SettingsError, match="No log channel"):
        read_form("resolved", form, config, GUILD_CHANNELS)


CLEARABLE = {"queued_suggestion_channel_id"}  # its "None" turns the queue off


@pytest.mark.parametrize("key", sorted(set(CHANNELS) - CLEARABLE))
def test_channels_can_be_changed_but_not_cleared(key: str) -> None:
    """As in the bot ("the channel choices cannot be empty")."""
    columns = {
        key: 2,
        "uses_suggestion_queue": True,
        "virtual_suggestions_queue": False,
        "queued_suggestion_channel_id": 1,
    }
    config = make_config(**columns)
    (popup,) = [p for p, (_, settings) in POPUPS.items() if key in settings]
    html = popup_html(popup, config)
    found = re.search(rf'<select[^>]*name="{key}".*?</select>', html, re.DOTALL)
    assert found is not None, f"no <select> for {key}"
    select = found.group(0)
    assert '<option value=""' not in select  # no blank choice once one is set
    with pytest.raises(SettingsError, match="not cleared"):
        read_form(popup, form_for(popup, config, {key: ""}), config, GUILD_CHANNELS)
    changed = read_form(
        popup, form_for(popup, config, {key: "3"}), config, GUILD_CHANNELS
    )
    assert changed[key] == 3  # noqa: PLR2004


def test_an_unset_channel_asks_to_choose_one() -> None:
    config = make_config(update_channel_id=None)
    html = popup_html("messages", config)
    assert '<option value="" selected>Choose…</option>' in html


def test_unfinished_setup_does_not_block_other_settings() -> None:
    config = make_config(suggestions_channel_id=None, log_channel_id=None)
    form = form_for("suggestions", config, threads_for_suggestions=None)
    assert read_form("suggestions", form, config, set()) == {
        "threads_for_suggestions": False
    }


@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        ({}, set()),
        ({"suggestions_channel_id": None}, {"suggestions_channel"}),
        ({"log_channel_id": None}, {"log_channel"}),
        ({"log_channel_id": None, "keep_logs": True}, set()),
        (
            {"uses_suggestion_queue": True, "virtual_suggestions_queue": False},
            {"queue_channel"},
        ),
        ({"uses_suggestion_queue": True}, set()),  # virtual by default
    ],
)
def test_setup_problems(columns: dict, expected: set) -> None:
    assert get_setup_problems(make_config(**columns)) == expected


def test_setup_problems_with_changes_applied() -> None:
    config = make_config()
    assert get_setup_problems(config, {"log_channel_id": None}) == {"log_channel"}
    assert get_setup_problems(config) == set()


# --- Matching the bot's own menus ---------------------------------------------


def test_languages_are_the_ones_the_bot_offers() -> None:
    assert {code for code, _ in LANGUAGES} == set(GUILD_LANGUAGES.values())
    config = make_config()
    form = form_for("messages", config, primary_language_raw="ja")  # no translations
    with pytest.raises(SettingsError, match="from the list"):
        read_form("messages", form, config, set())


@pytest.mark.parametrize(
    ("saved", "text", "roles"),
    [
        (None, "", []),
        ("New idea!", "New idea!", []),
        ("<@&111> <@&222>", "", [111, 222]),  # roles only
        ("New idea!\n\n<@&111> <@&222>", "New idea!", [111, 222]),  # the bot's format
        ("Ping <@&111> please", "Ping <@&111> please", []),  # a mention inside text
    ],
)
def test_prefixes_split_and_join_like_the_bot(
    saved: str | None, text: str, roles: list[int]
) -> None:
    assert split_prefix(saved) == (text, roles)
    assert join_prefix(text, roles) == saved


def test_saved_prefix_with_roles_saves_unchanged() -> None:
    config = make_config(suggestions_prefix="New idea!\n\n<@&111> <@&999>")  # 999 deleted
    form = form_for("premium", config)
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {}


def test_saved_line_breaks_in_prefix_text_are_not_a_change() -> None:
    config = make_config(suggestions_prefix="Line one\nLine two\n\n<@&111>")
    form = form_for(
        "premium", config, suggestions_prefix="Line one\r\nLine two"
    )  # textarea
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {}


def test_picking_roles_saves_them_like_the_bot() -> None:
    config = make_config(suggestions_prefix="New idea!")
    form = form_for("premium", config, suggestions_prefix_roles=["111", "222"])
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {
        "suggestions_prefix": "New idea!\n\n<@&111> <@&222>"
    }


def test_roles_only_and_unpicking_everything() -> None:
    config = make_config()
    form = form_for("premium", config, suggestions_prefix_roles=["333"])
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {
        "suggestions_prefix": "<@&333>"
    }
    config = make_config(suggestions_prefix="<@&333>")
    form = form_for("premium", config, suggestions_prefix_roles=[])
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {
        "suggestions_prefix": None
    }


def test_a_deleted_role_stays_while_other_roles_change() -> None:
    config = make_config(suggestions_prefix="<@&999>")  # 999 no longer exists
    form = form_for("premium", config, suggestions_prefix_roles=["999", "111"])
    assert read_form("premium", form, config, set(), GUILD_ROLES) == {
        "suggestions_prefix": "<@&999> <@&111>"
    }


@pytest.mark.parametrize(
    ("edits", "error"),
    [
        (
            {"suggestions_prefix_roles": ["444"]},
            "Choose roles for",
        ),  # not this guild's
        ({"suggestions_prefix_roles": ["abc"]}, "Choose roles for"),
        (
            {"suggestions_prefix_roles": [str(i) for i in range(1, 17)]},
            "at most 15 roles",
        ),
        ({"suggestions_prefix": "x" * 151}, "at most 150"),
    ],
)
def test_prefix_limits_match_the_bot(edits: dict, error: str) -> None:
    config = make_config()
    form = form_for("premium", config, edits)
    roles = GUILD_ROLES | set(range(1, 17))
    if "Choose roles for" in error:
        roles = GUILD_ROLES

    with pytest.raises(SettingsError, match=error):
        read_form("premium", form, config, set(), roles)


def test_discord_down_still_saves_what_needs_no_lookup() -> None:
    config = make_config(update_channel_id=3, suggestions_prefix="Hi\n\n<@&111>")
    form = form_for("messages", config, generic_dm_messages_disabled=None)  # DMs off
    assert read_form("messages", form, config, None) == {
        "generic_dm_messages_disabled": True
    }
    # Turning the queue off with the queue channel's "None" needs no lookup either.
    queue = make_config(
        uses_suggestion_queue=True,
        virtual_suggestions_queue=False,
        queued_suggestion_channel_id=3,
    )
    form = form_for("queue", queue, queued_suggestion_channel_id="")
    assert read_form("queue", form, queue, None) == {"uses_suggestion_queue": False}
    form = form_for("premium", config, suggestions_prefix="Hello", cooldown_amount="5")
    assert read_form("premium", form, config, set(), None) == {
        "suggestions_prefix": "Hello\n\n<@&111>",  # saved roles need no lookup either
        "cooldown_amount": 5,
    }


@pytest.mark.parametrize(
    ("section_id", "edits"),
    [
        ("messages", {"update_channel_id": "2"}),
        ("premium", {"suggestions_prefix_roles": ["111", "222"]}),
    ],
)
def test_discord_down_refuses_only_new_picks(section_id: str, edits: dict) -> None:
    config = make_config(suggestions_prefix="<@&111>")
    form = form_for(section_id, config, edits)
    with pytest.raises(SettingsError, match="Discord didn't respond"):
        read_form(section_id, form, config, None, None)


def test_fifteen_roles_and_full_text_fit() -> None:
    config = make_config()
    roles = [str(12345678901234567890 + i) for i in range(15)]  # 20-digit ids
    form = form_for(
        "premium", config, suggestions_prefix="x" * 150, suggestions_prefix_roles=roles
    )
    changes = read_form("premium", form, config, set(), {int(r) for r in roles})
    assert split_prefix(str(changes["suggestions_prefix"])) == (
        "x" * 150,
        [int(r) for r in roles],
    )


def test_choosing_a_log_channel_stops_keeping_resolved_suggestions() -> None:
    config = make_config(keep_logs=True, log_channel_id=None)
    form = form_for("resolved", config, log_channel_id="3")
    assert read_form("resolved", form, config, GUILD_CHANNELS) == {
        "log_channel_id": 3,
        "keep_logs": False,
    }


OFF = {"uses_suggestion_queue": False, "virtual_suggestions_queue": True}
VIRTUAL = {"uses_suggestion_queue": True, "virtual_suggestions_queue": True}
IN_CHANNEL = {
    "uses_suggestion_queue": True,
    "virtual_suggestions_queue": False,
    "queued_suggestion_channel_id": 3,
}
# The bot's "no queue" choice keeps the old channel saved.
OFF_WITH_OLD_CHANNEL = {**IN_CHANNEL, "uses_suggestion_queue": False}


@pytest.mark.parametrize(
    ("columns", "edits", "expected"),
    [
        # Turning on: either way of reviewing turns the queue on.
        (OFF, {"virtual_suggestions_queue": "on"}, {"uses_suggestion_queue": True}),
        (
            OFF,
            {"queued_suggestion_channel_id": "2"},
            {
                "uses_suggestion_queue": True,
                "virtual_suggestions_queue": False,
                "queued_suggestion_channel_id": 2,
            },
        ),
        # Turning off: neither way left.
        (VIRTUAL, {"virtual_suggestions_queue": None}, {"uses_suggestion_queue": False}),
        (
            IN_CHANNEL,
            {"queued_suggestion_channel_id": ""},
            {"uses_suggestion_queue": False},  # as the bot's "no queue": channel kept
        ),
        # Switching: /queue review wins, and the channel goes, as in the bot.
        (
            IN_CHANNEL,
            {"virtual_suggestions_queue": "on"},
            {"virtual_suggestions_queue": True, "queued_suggestion_channel_id": None},
        ),
        (
            IN_CHANNEL,
            {"queued_suggestion_channel_id": "2"},
            {"queued_suggestion_channel_id": 2},
        ),
        # Picking a channel while /queue review is on: the channel wins.
        (
            VIRTUAL,
            {"queued_suggestion_channel_id": "2"},
            {"virtual_suggestions_queue": False, "queued_suggestion_channel_id": 2},
        ),
        # An old channel from the bot's "no queue" isn't shown, or turned back on.
        (OFF_WITH_OLD_CHANNEL, {}, {}),
        (
            OFF_WITH_OLD_CHANNEL,
            {"virtual_suggestions_queue": "on"},
            {
                "uses_suggestion_queue": True,
                "virtual_suggestions_queue": True,
                "queued_suggestion_channel_id": None,
            },
        ),
    ],
)
def test_queue_is_on_when_reviewed_with_queue_or_in_a_channel(
    columns: dict, edits: dict, expected: dict
) -> None:
    config = make_config(**columns)
    form = form_for("queue", config, edits)
    assert read_form("queue", form, config, GUILD_CHANNELS) == expected


def test_queue_refuses_both_ways_at_once() -> None:
    config = make_config(**OFF)
    form = form_for(
        "queue",
        config,
        virtual_suggestions_queue="on",
        queued_suggestion_channel_id="2",
    )
    with pytest.raises(SettingsError, match="not both"):
        read_form("queue", form, config, GUILD_CHANNELS)


def test_queue_popup_shows_the_queue_as_it_works() -> None:
    def shown(columns: dict, key: str) -> object:
        return get_current_value_for_col("queue", key, make_config(**columns))

    assert shown(OFF, "virtual_suggestions_queue") is False
    assert shown(VIRTUAL, "virtual_suggestions_queue") is True
    channel = IN_CHANNEL["queued_suggestion_channel_id"]
    assert shown(IN_CHANNEL, "queued_suggestion_channel_id") == channel
    assert shown(OFF_WITH_OLD_CHANNEL, "queued_suggestion_channel_id") is None
    # The template shows the same: the old channel isn't selected.
    form = form_for("queue", make_config(**OFF_WITH_OLD_CHANNEL))
    assert form.get("queued_suggestion_channel_id") == ""
    assert "virtual_suggestions_queue" not in form


# --- Popups holding values the bot's menus can leave -------------------------


def lived_in_config() -> GuildConfigs:
    """Values the bot's menus can leave that the dashboard must not disturb."""
    return make_config(
        update_channel_id=3,
        log_channel_id=999,  # deleted since
        primary_language_raw="xx-old",
        suggestions_prefix="New <idea> & more!\n\n<@&222> <@&999>",  # 999 deleted
        queued_suggestions_prefix="Line one\nLine two",
        cooldown_amount=5000,
        cooldown_period="Day",
    )


@pytest.mark.parametrize("section_id", list(POPUPS))
@pytest.mark.parametrize(
    "config", [make_config(), lived_in_config()], ids=["new", "used"]
)
def test_untouched_real_popup_changes_nothing(
    section_id: str, config: GuildConfigs
) -> None:
    form = form_for(section_id, config)
    row = config.premium if section_id == "premium" else config
    assert form.get("version") == row.last_modified_at.isoformat()
    assert read_form(section_id, form, config, GUILD_CHANNELS, GUILD_ROLES) == {}


def test_real_popup_edits_reach_the_database_format() -> None:
    config = lived_in_config()
    form = form_for("premium", config)
    assert form.getall("suggestions_prefix_roles") == ["999", "222"]  # deleted one kept
    replace(form, "suggestions_prefix_roles", "999", "111")  # unpick Mods, pick Members
    replace(form, "cooldown_amount", "3")
    assert read_form("premium", form, config, set(), {111, 222}) == {
        "suggestions_prefix": "New <idea> & more!\n\n<@&999> <@&111>",
        "cooldown_amount": 3,
    }

    form = form_for("messages", config)
    replace(form, "update_channel_id", "1")
    assert read_form("messages", form, config, GUILD_CHANNELS) == {"update_channel_id": 1}


def test_real_popup_switches_send_only_when_ticked() -> None:
    config = make_config()
    form = form_for("suggestions", config)
    assert form.get("threads_for_suggestions") == "on"
    replace(form, "threads_for_suggestions")  # the member unticks it
    assert read_form("suggestions", form, config, set()) == {
        "threads_for_suggestions": False
    }


# --- Popups grouped like the bot's menus, Premium fields mixed in --------------


def test_popups_match_the_bots_menu_containers() -> None:
    def keys(popup: str) -> list[str]:
        return list(POPUPS[popup][1])

    assert keys("suggestions") == [
        "suggestions_channel_id",
        "threads_for_suggestions",
        "auto_archive_threads",
        "ping_on_thread_creation",
        "can_have_anonymous_suggestions",
        "can_have_images_in_suggestions",
        "allow_neutral_votes",
    ]
    assert "Suggestion button" in popup_html("suggestions", make_config())  # in Discord
    assert keys("resolved") == [
        "keep_logs",
        "log_channel_id",
        "allow_anonymous_moderators",
    ]
    assert keys("queue") == [  # no on/off switch: see the queue tests
        "virtual_suggestions_queue",
        "queued_suggestion_channel_id",
        "queued_suggestion_log_channel_id",
    ]
    assert keys("messages") == [
        "generic_dm_messages_disabled",
        "primary_language_raw",
        "update_channel_id",
    ]
    every = [key for _, settings in POPUPS.values() for key in settings]
    assert len(every) == len(set(every))  # each setting in exactly one popup
    assert not {k for k in every if k.startswith("suggestion_button")}  # Discord only


OTHER_RULES = {"primary_language_raw", "cooldown_amount", "cooldown_period"}


@pytest.mark.parametrize("popup", list(POPUPS))
def test_each_setting_has_one_rule_and_one_control(popup: str) -> None:
    """The controller's lists and the static template must list the same settings."""
    settings = POPUPS[popup][1]
    for key in settings:
        rules = [
            kind
            for kind in (
                CHANNELS,
                SWITCHES,
                INVERTED_SWITCHES,
                PREFIXES,
                EMOJIS,
                OTHER_RULES,
            )
            if key in kind
        ]
        assert len(rules) == 1, f"{key} needs exactly one rule"
    html = popup_html(popup, make_config())
    names = set(re.findall(r'name="(\w+)"', html)) - {"version"}
    names -= {f"{key}_roles" for key in PREFIXES}
    assert names == set(settings), "template and controller list differ"
    assert f'id="settings-{popup}"' in html


def test_linked_columns_stay_in_their_popup() -> None:
    """The bot's linked columns must share a popup, or a save would miss a row."""
    in_channel = {
        "uses_suggestion_queue": True,
        "virtual_suggestions_queue": False,
        "queued_suggestion_channel_id": 1,
    }
    cases = [
        # picking a queue channel turns the queue on, in that channel
        ("queue", {}, {"queued_suggestion_channel_id": "3"}, "virtual_suggestions_queue"),
        # reviewing with /queue lets the queue channel go
        (
            "queue",
            in_channel,
            {"virtual_suggestions_queue": "on"},
            "queued_suggestion_channel_id",
        ),
        # picking a log channel stops keeping resolved suggestions in place
        ("resolved", {"keep_logs": True}, {"log_channel_id": "3"}, "keep_logs"),
    ]
    for section_id, columns, edits, linked in cases:
        config = make_config(**columns)
        form = form_for(section_id, config, edits)
        changes = read_form(section_id, form, config, GUILD_CHANNELS)
        assert linked in changes
        # uses_suggestion_queue follows the queue fields; it isn't a field itself.
        assert set(changes) <= set(POPUPS[section_id][1]) | {"uses_suggestion_queue"}


def test_premium_popup_without_premium_sends_nothing_to_save() -> None:
    form = form_for("premium", make_config(cooldown_amount=3), has_premium=False)
    assert set(form) == {"version"}  # a locked popup's fields are disabled


async def test_saving_checks_new_channels_with_discord(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookups = []

    async def guild_channels(guild_id: int) -> dict[int, object]:
        lookups.append(guild_id)
        return dict.fromkeys(GUILD_CHANNELS)

    monkeypatch.setattr(guild_home, "guild_channels", guild_channels)
    config = make_config(keep_logs=True, log_channel_id=None)
    form = form_for("resolved", config, log_channel_id="3")
    changes = await GuildController._read_changes("resolved", form, config)
    assert changes == {"log_channel_id": 3, "keep_logs": False}
    assert lookups == [config.guild_id]


def test_one_line_text_refuses_line_breaks() -> None:
    """Its input is one line: a saved line break couldn't be shown, so would be lost."""
    config = make_config()
    form = form_for("premium", config, up_vote_emoji="a\r\nb")
    with pytest.raises(SettingsError, match="one line"):
        read_form("premium", form, config, set())


def test_uploaded_files_count_as_not_sent() -> None:
    """A multipart post can send a file where text belongs: it's no setting."""
    form = MultiDict[object]([("text", object()), ("roles", "1"), ("roles", object())])
    assert form_text(form, "text") == ""
    assert form_values(form, "roles") == ["1"]


def test_ids_up_to_max_digits_are_read() -> None:
    """Longer ids than Discord's today still work; absurd lengths are refused early."""
    longest = "9" * MAX_DIGITS
    assert read_channel(
        longest, "log channel", {int(longest)}, none_allowed=False
    ) == int(longest)
    with pytest.raises(SettingsError, match="from the list"):
        read_channel(
            longest + "9", "log channel", {int(longest + "9")}, none_allowed=False
        )


HOSTILE = [
    "", " ", "0", "-1", "1", "3", "1001", "²", "9" * 31, "9" * 5000, "on", "\uff19",
    "@everyone", "<@&1>", "<@&111>", "a\r\nb", "\x00", "x" * 151, "Hour", "Year",
    "en-GB", "xx-old", "<script>", "👍",
]  # fmt: skip


def test_hostile_forms_are_refused_cleanly_or_saved_stably() -> None:
    """Seeded fuzz of crafted forms.

    Only SettingsError may come out, and an accepted save must re-render so
    that saving it untouched changes nothing.
    """
    import random

    rng = random.Random(20261201)  # noqa: S311 -- repeatable, not secret
    for _ in range(300):
        popup = rng.choice(list(POPUPS))
        config = make_config(
            keep_logs=rng.choice([True, False]),
            uses_suggestion_queue=rng.choice([True, False]),
            virtual_suggestions_queue=rng.choice([True, False]),
            queued_suggestion_channel_id=rng.choice([None, 2]),
            suggestions_prefix=rng.choice([None, "Hi\n\n<@&111> <@&999>"]),
        )
        form = form_for(popup, config)
        keys = [*POPUPS[popup][1], *(f"{k}_roles" for k in PREFIXES), "version"]
        for _ in range(rng.randint(1, 3)):
            key = rng.choice(keys)
            replace(form, key, *(rng.choice(HOSTILE) for _ in range(rng.randint(1, 3))))
        try:
            changes = read_form(popup, form, config, GUILD_CHANNELS, GUILD_ROLES)
        except SettingsError:
            continue
        row = config.premium if popup == "premium" else config
        for key, value in changes.items():
            setattr(row, key, value)
        again = form_for(popup, config)
        assert read_form(popup, again, config, GUILD_CHANNELS, GUILD_ROLES) == {}


class _Acquire:
    """Stands in for DISCORD_REST_CLIENT.acquire(...): a client nothing calls."""

    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.mark.parametrize(
    ("columns", "validate_error", "message"),
    [
        ({"suggestions_channel_id": None}, None, "Choose a suggestions channel before"),
        ({}, ValueError("missing_channel_perms"), "needs to post and add reactions"),
        ({}, ValueError("not an emoji"), "The bot can't use :nope: as a vote emoji."),
    ],
)
async def test_vote_emojis_the_bot_cant_use_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    columns: dict,
    validate_error: Exception | None,
    message: str,
) -> None:
    """As the bot: it tries the emoji in the suggestions channel first."""
    validate = AsyncMock(side_effect=validate_error)
    monkeypatch.setattr(guilds_controller.emojis, "validate_emoji", validate)
    monkeypatch.setattr(
        guilds_controller.constants,
        "DISCORD_REST_CLIENT",
        SimpleNamespace(acquire=lambda *_: _Acquire()),
    )
    config = make_config(**columns)
    changes = {"up_vote_emoji": ":nope:"}
    with pytest.raises(SettingsError, match=re.escape(message)):
        await GuildController._validate_emojis(config, changes)
