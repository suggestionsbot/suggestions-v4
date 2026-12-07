"""The bot's settings rules, for the dashboard's settings popups.

The popups are static templates (web/templates/guilds/settings/sections/), and
the controller's hard-coded lists say which setting is which kind, as the
bot's own menu handler does (bot/menus/guild_configuration_menu.py). This
module is the rules those share: how one value of each kind is read, the
prefix format, the queue, and what the bot needs before it works.

Every reader is given only a value that changed: anything unchanged from
what's saved is kept as it is, even outside the dashboard's limits, as the
bot's own menus allow some and a saved channel or role may since have gone.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast

from bot.constants import IS_CUSTOM_BOT

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from multidict import MultiMapping
    from collections.abc import Set as AbstractSet

    from shared.tables import GuildConfigs

DISCORD_DOWN = "Discord didn't respond. Try again in a minute."
# As the bot's prefix form: 150 characters of text, plus up to 15 roles.
MAX_PREFIX_TEXT = 150
MAX_PREFIX_ROLES = 15


class SettingsError(ValueError):
    """Shown to the member as a flash alert."""


# --- Reading form values -------------------------------------------------------


def clean(value: str | int | None) -> str:
    """Text as the database keeps it: browsers send line breaks as CRLF."""
    return ("" if value is None else str(value)).replace("\r\n", "\n").strip()


def form_text(form: MultiMapping[object], name: str) -> str:
    """The text sent for ``name``, or "" if none was (or a file was, instead)."""
    value = form.get(name)
    return clean(value) if isinstance(value, str) else ""


def form_values(form: MultiMapping[object], name: str) -> list[str]:
    """Every text value sent for ``name`` (each ticked checkbox sends one)."""
    return [value for value in form.getall(name, []) if isinstance(value, str)]


MAX_DIGITS = 30


def as_snowflake(raw: str) -> int | None:
    """A non-negative whole number, or None for anything else."""
    if raw.isascii() and raw.isdecimal() and len(raw) <= MAX_DIGITS:
        return int(raw)

    return None


def read_channel(
    raw_value: str,
    label: str,
    channel_ids: AbstractSet[int] | None,
    *,
    none_allowed: bool,
) -> int | None:
    """One of the guild's text channels.

    As in the bot, a saved channel can be changed but not cleared: blank is
    refused unless ``none_allowed`` (then it's None). ``channel_ids`` is None if
    Discord didn't answer: only then is a pick refused for that reason, so the
    rest of the popup still saves.
    """
    if not raw_value:
        if none_allowed:
            return None

        msg = f"The {label} can be changed, but not cleared."
        raise SettingsError(msg)

    if channel_ids is None:
        raise SettingsError(DISCORD_DOWN)

    channel_id = as_snowflake(raw_value)
    if channel_id is None or channel_id not in channel_ids:
        msg = f"Choose a {label} from the list."
        raise SettingsError(msg)

    return channel_id


def read_choice(raw_value: str, label: str, choices: Collection[str]) -> str:
    if raw_value not in choices:
        msg = f"Choose a {label} from the list."
        raise SettingsError(msg)

    return raw_value


def read_one_line_of_text(raw: str, label: str, max_length: int) -> str | None:
    """One line of text; blank is None (the default)."""
    if "\n" in raw:  # its input is one line, so it couldn't show it
        msg = f"{label} must be one line."
        raise SettingsError(msg)

    if len(raw) > max_length:
        msg = f"{label} can be at most {max_length} characters."
        raise SettingsError(msg)

    return raw or None


def read_number(raw_value: str, label: str, max_value: int) -> int | None:
    """A whole number from 1 to ``max_value``; blank is None (the default)."""
    if not raw_value:
        return None

    number = as_snowflake(raw_value)
    if number is None or not 1 <= number <= max_value:
        msg = f"{label} must be a whole number from 1 to {max_value:,}."
        raise SettingsError(msg)

    return number


_ROLES_AT_END = re.compile(r"(?:\A|\n\n)(<@&\d+>(?: <@&\d+>)*)\Z")


def split_prefix(prefix: str | None) -> tuple[str, list[int]]:
    """A saved prefix as (text, role ids), reading the bot's format."""
    if not prefix:
        return "", []

    match = _ROLES_AT_END.search(prefix)
    if match is None:
        return prefix, []

    roles = [int(r) for r in re.findall(r"\d+", match.group(1))]
    return prefix[: match.start()], roles


def join_prefix(text: str, roles: list[int]) -> str | None:
    """The bot's format: text, a blank line, then the role mentions."""
    mentions = " ".join(f"<@&{r}>" for r in roles)
    return "\n\n".join(part for part in (text, mentions) if part) or None


def read_prefix(
    form: MultiMapping[object],
    key: str,
    label: str,
    current: str | None,
    role_ids: AbstractSet[int] | None,
    *,
    guild_id: int,
) -> str | None:
    """A prefix as the bot's prefix form saves it: ``key`` and ``<key>_roles``.

    Unchanged text and roles keep the saved prefix exactly. ``role_ids`` is None
    if Discord didn't answer: then only a newly picked role is refused.
    """
    saved_text, saved_roles = split_prefix(current)
    text = form_text(form, key)
    picked = [as_snowflake(r) for r in form_values(form, f"{key}_roles")]
    if None in picked:
        msg = f'Choose roles for "{label}" from the list.'
        raise SettingsError(msg)

    roles = list(dict.fromkeys(cast("list[int]", picked)))
    if text == clean(saved_text) and set(roles) == set(saved_roles):
        return current

    if text != clean(saved_text):
        if len(text) > MAX_PREFIX_TEXT:
            msg = f"{label} can be at most {MAX_PREFIX_TEXT} characters."
            raise SettingsError(msg)

        # @everyone's role id is the guild's, so <@&guild id> is @everyone too.
        mass = ("@everyone", "@here", f"<@&{guild_id}>")
        if not IS_CUSTOM_BOT and any(m in text for m in mass):
            msg = f"{label} can't ping @everyone or @here."
            raise SettingsError(msg)

    if len(roles) > MAX_PREFIX_ROLES:
        msg = f"{label} can ping at most {MAX_PREFIX_ROLES} roles."
        raise SettingsError(msg)

    new_roles = [r for r in roles if r not in saved_roles]
    if new_roles and role_ids is None:
        raise SettingsError(DISCORD_DOWN)

    if any(r not in (role_ids or ()) for r in new_roles):
        msg = f'Choose roles for "{label}" from the list.'
        raise SettingsError(msg)

    return join_prefix(text, roles)


def link_columns_like_the_bot(
    changes: dict[str, object], guild_config: GuildConfigs
) -> None:
    """Add the columns the bot's menu changes along with these (in place).

    ``changes`` holds the queue popup's switch and channel as shown; they become
    the bot's three queue columns here.
    """
    if {"virtual_suggestions_queue", "queued_suggestion_channel_id"} & changes.keys():
        virtual_changed = "virtual_suggestions_queue" in changes
        channel_changed = "queued_suggestion_channel_id" in changes
        virtual = changes.pop(
            "virtual_suggestions_queue", guild_config.virtual_suggestions_queue
        )
        channel = changes.pop("queued_suggestion_channel_id", guild_config.queue_channel)
        if virtual and channel is not None:
            # It's one or the other: whichever the member just chose wins.
            if virtual_changed and channel_changed:
                msg = "Choose /queue review or a queue channel, not both."
                raise SettingsError(msg)

            virtual = virtual_changed

        if virtual:
            # the bot's "virtual" choice: the queue channel goes
            wanted = {
                "uses_suggestion_queue": True,
                "virtual_suggestions_queue": True,
                "queued_suggestion_channel_id": None,
            }

        elif channel is not None:
            # as picking a queue channel in the bot
            wanted = {
                "uses_suggestion_queue": True,
                "virtual_suggestions_queue": False,
                "queued_suggestion_channel_id": channel,
            }

        else:
            # the bot's "no queue" choice, which keeps the channel saved
            wanted = {"uses_suggestion_queue": False}

        changes.update({k: v for k, v in wanted.items() if getattr(guild_config, k) != v})

    if changes.get("log_channel_id") is not None and guild_config.keep_logs:
        # As the bot: picking a log channel means resolved suggestions go there.
        changes["keep_logs"] = False


# --- What the bot needs before it works ----------------------------------------
# Shown in "Needs attention" and as save errors.

SETUP_PROBLEMS = {
    "suggestions_channel": (
        "No suggestions channel",
        "Members can't post Suggestions until you choose one.",
    ),
    "log_channel": (
        "No log channel",
        "Choose one, or keep resolved Suggestions in the suggestions channel.",
    ),
    "queue_channel": (
        "No queue channel",
        "Choose one, or review queued Suggestions with /queue view.",
    ),
}


def get_setup_problems(
    guild_config: GuildConfigs, changes: Mapping[str, object] | None = None
) -> set[str]:
    """Check that channels the guild wants to use are actually set."""

    def get(column: str) -> object:
        return (changes or {}).get(column, getattr(guild_config, column))

    queue_in_channel = get("uses_suggestion_queue") and not get(
        "virtual_suggestions_queue"
    )
    checks = {
        "suggestions_channel": get("suggestions_channel_id") is None,
        "log_channel": not get("keep_logs") and get("log_channel_id") is None,
        "queue_channel": queue_in_channel and get("queued_suggestion_channel_id") is None,
    }
    return {key for key, failed in checks.items() if failed}


def refuse_new_setup_problems(
    guild_config: GuildConfigs, changes: Mapping[str, object]
) -> None:
    """Refuse a save that would stop the bot working.

    Checked against the whole row, so one popup can't break what another needs.
    Only a problem the save *causes* is refused, so a Guild that isn't set up
    yet can still change its other settings.
    """
    caused = get_setup_problems(guild_config, changes) - get_setup_problems(guild_config)
    if caused:
        title, fix = SETUP_PROBLEMS[min(caused)]
        msg = f"{title}. {fix}"
        raise SettingsError(msg)
