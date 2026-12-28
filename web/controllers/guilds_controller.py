import datetime
import logging
from collections.abc import Set as AbstractSet
from typing import Literal, cast, Annotated

import hikari
from litestar import Controller, get, post, Request
from litestar.params import QueryParameter
from multidict import MultiMapping
from litestar.exceptions import NotFoundException
from litestar.response import Template, Redirect

from bot.constants import ENABLE_FREE_GUILD_PREMIUM, IS_CUSTOM_BOT
from bot.utils import emojis
from shared.tables import GuildConfigs, PremiumGuildConfigs
from shared.utils import configs
from web import constants, guild_home
from web.controllers.oauth_controller import DISCORD_OAUTH
from web.guards import (
    ensure_guild_id_is_digits,
    can_manage_guild,
    ensure_user_has_manage_permissions,
    ensure_user_is_in_guild,
)
from shared.tables.premium_guild_config import MAX_COOLDOWN_AMOUNT, CooldownPeriod
from shared.utils.locales import GUILD_LANGUAGES
from web.guild_settings import (
    DISCORD_DOWN,
    SettingsError,
    clean,
    form_text,
    link_columns_like_the_bot,
    read_channel,
    read_choice,
    read_number,
    read_prefix,
    read_one_line_of_text,
    refuse_new_setup_problems,
    split_prefix,
)
from web.middleware import EnsureAuth
from web.tables import OAuthEntry  # noqa: TC001
from web.util import html_template, alert
from web.util.suggestion_list import guild_home_suggestions

logger = logging.getLogger(__name__)

# --- Settings popups -----------------------------------------------------------
# Each popup is a static template (web/templates/guilds/settings/sections/) and
# saves the settings listed for it and nothing else. As in the bot's own
# menu handler (bot/menus/guild_configuration_menu.py), the lists below say how
# each setting is read; a setting must be in exactly one of them.

POPUPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "suggestions": (
        "Suggestions",
        (
            "suggestions_channel_id",
            "threads_for_suggestions",
            "auto_archive_threads",
            "ping_on_thread_creation",
            "can_have_anonymous_suggestions",
            "can_have_images_in_suggestions",
            "allow_neutral_votes",
        ),
    ),
    "resolved": (
        "Resolved suggestions",
        (
            "keep_logs",
            "log_channel_id",
            "allow_anonymous_moderators",
        ),
    ),
    "queue": (
        "Queue",
        (
            "virtual_suggestions_queue",
            "queued_suggestion_channel_id",
            "queued_suggestion_log_channel_id",
        ),
    ),
    "messages": (
        "Messages and language",
        (
            "generic_dm_messages_disabled",
            "primary_language_raw",
            "update_channel_id",
        ),
    ),
    # Saved to PremiumGuildConfigs; needs Premium.
    "premium": (
        "Premium",
        (
            "suggestions_prefix",
            "queued_suggestions_prefix",
            "up_vote_emoji",
            "neutral_vote_emoji",
            "down_vote_emoji",
            "cooldown_amount",
            "cooldown_period",
        ),
    ),
}
PREMIUM_POPUP = "premium"

# Channel columns that take IDs
CHANNELS = (
    "suggestions_channel_id",
    "log_channel_id",
    "update_channel_id",
    "queued_suggestion_channel_id",
    "queued_suggestion_log_channel_id",
)
# As in the bot, channels can be changed but not cleared. The queue channel's
# "None" is the exception: it turns the queue off (the channel stays saved).
QUEUE_OFF_CHANNELS = ("queued_suggestion_channel_id",)
# Bool columns
SWITCHES = (
    "threads_for_suggestions",
    "auto_archive_threads",
    "can_have_anonymous_suggestions",
    "can_have_images_in_suggestions",
    "ping_on_thread_creation",
    "allow_anonymous_moderators",
    "allow_neutral_votes",
    "keep_logs",
    "virtual_suggestions_queue",  # with the queue channel: see link_columns_like_the_bot
)
# Stored as "disabled", shown as "on" (flipped in the bot for legacy reasons too).
INVERTED_SWITCHES = ("generic_dm_messages_disabled",)
PREFIXES = ("suggestions_prefix", "queued_suggestions_prefix")
EMOJIS = ("up_vote_emoji", "neutral_vote_emoji", "down_vote_emoji")
EMOJI_MAX_LENGTH = 64


# How each setting is named in error messages.
LABELS = {
    "suggestions_channel_id": "suggestions channel",
    "log_channel_id": "log channel",
    "update_channel_id": "bot updates channel",
    "queued_suggestion_channel_id": "queue channel",
    "queued_suggestion_log_channel_id": "rejected queue log channel",
    "primary_language_raw": "language",
    "suggestions_prefix": "Prefix on new Suggestions",
    "queued_suggestions_prefix": "Prefix on queued Suggestions",
    "up_vote_emoji": "Up vote emoji",
    "neutral_vote_emoji": "Neutral vote emoji",
    "down_vote_emoji": "Down vote emoji",
    "cooldown_amount": "Custom /suggest cooldown",
    "cooldown_period": "cooldown period",
}
LANGUAGES = tuple((code, name) for name, code in GUILD_LANGUAGES.items())
COOLDOWN_PERIODS = tuple((p.value, p.value) for p in CooldownPeriod)


def get_current_value_for_col(
    popup: str, key: str, guild_config: GuildConfigs
) -> str | int | None:
    """A setting's value as its popup shows it."""
    if key == "virtual_suggestions_queue":
        return guild_config.queue_is_virtual

    if key == "queued_suggestion_channel_id":
        return guild_config.queue_channel

    row = guild_config.premium if popup == PREMIUM_POPUP else guild_config
    return getattr(row, key)


def read_form(  # noqa: C901, PLR0912 -- one branch per kind, as the bot's handler
    popup: str,
    form: MultiMapping[object],
    guild_config: GuildConfigs,
    channel_ids: AbstractSet[int] | None,
    role_ids: AbstractSet[int] | None = None,
) -> dict[str, object]:
    """The columns a popup's save changes.

    ``channel_ids`` and ``role_ids`` are the guild's, or None if Discord didn't
    answer. A value unchanged from what the popup showed is kept as saved.

    Ignore's arb form values so in theory can't set unexpected columns.
    """
    changes: dict[str, object] = {}
    get_expected_fields = POPUPS[popup][1]
    for key in get_expected_fields:
        current = get_current_value_for_col(popup, key, guild_config)
        raw_form_value = form_text(form, key)
        if key in SWITCHES:
            # unticked boxes aren't sent at all
            value = form.get(key) == "on"

        elif key in INVERTED_SWITCHES:
            value = form.get(key) != "on"

        elif key in PREFIXES:
            value = read_prefix(
                form,
                key,
                LABELS[key],
                cast("str | None", current),  # a prefix column: text or NULL
                role_ids,
                guild_id=guild_config.guild_id,
            )

        elif raw_form_value == clean(current):
            continue  # unchanged: keep it, whatever the limits below

        elif key in CHANNELS:
            none_allowed = key in QUEUE_OFF_CHANNELS
            value = read_channel(
                raw_form_value, LABELS[key], channel_ids, none_allowed=none_allowed
            )

        elif key == "primary_language_raw":
            value = read_choice(raw_form_value, LABELS[key], GUILD_LANGUAGES.values())

        elif key in EMOJIS:
            value = read_one_line_of_text(raw_form_value, LABELS[key], EMOJI_MAX_LENGTH)

        elif key == "cooldown_amount":
            value = read_number(raw_form_value, LABELS[key], MAX_COOLDOWN_AMOUNT)

        elif key == "cooldown_period":
            value = read_choice(
                raw_form_value, LABELS[key], [p.value for p in CooldownPeriod]
            )

        else:
            msg = f"No rule for reading {key}"
            raise AssertionError(msg)

        if value != current:
            changes[key] = value

    link_columns_like_the_bot(changes, guild_config)
    if popup != PREMIUM_POPUP:
        # In theory premium can't break anything
        refuse_new_setup_problems(guild_config, changes)

    return changes


class GuildController(Controller):
    middleware = [EnsureAuth]  # noqa: RUF012
    guards = [ensure_guild_id_is_digits]  # noqa: RUF012
    include_in_schema = False
    path = "/guilds"

    @get(path="/", name="view_all_guilds")
    async def view_all_guilds(
        self,
        request: Request,
        guilds_to_show: Annotated[
            Literal["all", "shared"] | None,
            QueryParameter(name="guilds"),
        ] = None,
    ) -> Template:
        """The guilds the user is in: all of them, or only those the bot is in too."""
        oauth_entry: OAuthEntry = await request.user.get_oauth_entry()
        guilds = await DISCORD_OAUTH.get_user_guilds(
            oauth_entry.access_token, user_id=oauth_entry.oauth_id
        )
        guilds_tab = guilds_to_show or "all"
        if guilds_tab == "shared":
            shared = await DISCORD_OAUTH.guilds_with_bot(
                [int(guild["id"]) for guild in guilds]
            )
            guilds = [guild for guild in guilds if int(guild["id"]) in shared]

        return html_template(
            "guilds/view_all_guilds.jinja",
            {"guilds": guilds, "current_tab": guilds_tab},
            csp_allow_discord_cdn_in_images=True,
        )

    @get(
        path="/{guild_id:int}/generate_invite",
        name="generate_guild_invite",
        guards=[ensure_user_is_in_guild],
    )
    async def generate_guild_invite(self, guild_id: int) -> Redirect:
        # Exists so we can clear to guild cache
        await DISCORD_OAUTH.set_tmp_bot_joining_guild(guild_id)
        client_id = DISCORD_OAUTH.client_id if IS_CUSTOM_BOT else constants.BOT_USER_ID
        return Redirect(
            f"{constants.BOT_INVITE_URL}&client_id={client_id}&guild_id={guild_id}",
            status_code=302,
        )

    @post(
        path="/{guild_id:int}/settings/{section_id:str}",
        name="guild_settings_save",
        guards=[ensure_user_has_manage_permissions],
    )
    async def save_guild_settings(
        self, request: Request, guild_id: int, section_id: str
    ) -> Redirect:
        if section_id not in POPUPS:
            raise NotFoundException

        section_title = POPUPS[section_id][0]

        back = Redirect(request.url_for("view_guild", guild_id=guild_id), status_code=303)
        log_extra = {
            "guild.id": guild_id,
            "dashboard.user.id": request.user.id,
            "settings.section": section_id,
        }

        def finish(
            outcome: Literal["saved", "unchanged", "refused", "stale", "premium_locked"],
            message: str,
            level: Literal["info", "warning", "error", "success"],
            **extra: str,
        ) -> Redirect:
            """Every save attempt ends here: one log line, one message to the user."""
            logger.info(
                "Dashboard user %s's %s settings save for guild %s: %s",
                request.user.id,
                section_id,
                guild_id,
                outcome,
                extra={**log_extra, "settings.outcome": outcome, **extra},
            )
            alert(request, message, level=level)
            return back

        guild_config: GuildConfigs = await configs.ensure_guild_config(guild_id)
        is_premium = section_id == PREMIUM_POPUP
        if is_premium and not await guild_config.premium_is_enabled():
            return finish("premium_locked", "These settings need Premium.", "error")

        form = await request.form()
        try:
            changes = await self._read_changes(section_id, form, guild_config)
        except SettingsError as e:
            return finish("refused", str(e), "error", **{"settings.error": str(e)})

        if not changes:
            return finish("unchanged", "Nothing changed.", "info")

        row = guild_config.premium if is_premium else guild_config
        version = form.get("version")
        if not await self._save_if_version(
            row, version if isinstance(version, str) else None, changes
        ):
            msg = "These settings were changed somewhere else. Reload and try again."
            return finish("stale", msg, "error")

        logger.info(
            "Dashboard user %s changed %s settings for guild %s: %s",
            request.user.id,
            section_id,
            guild_id,
            ", ".join(sorted(changes)),
            extra={
                **log_extra,
                "settings.outcome": "saved",
                # Plain text: log exporters (OpenTelemetry) only take simple values.
                "settings.changes": "; ".join(f"{k}={v!r}" for k, v in changes.items()),
            },
        )

        if "cooldown_amount" in changes and changes["cooldown_amount"] is None:
            # As the bot does when a custom cooldown is removed: reset members' cooldowns.
            await constants.REDIS_CLIENT.delete(f"premium:custom_cooldown:{guild_id}")
            logger.info(
                "Reset members' Suggestion cooldowns for guild %s",
                guild_id,
                extra=log_extra,
            )

        return finish("saved", f"{section_title} settings saved.", "success")

    @staticmethod
    async def _save_if_version(
        row: GuildConfigs | PremiumGuildConfigs,
        version: str | None,
        changes: dict[str, object],
    ) -> bool:
        """Write the changes only if nobody saved this row since the page loaded.

        ``version`` is the row's ``last_modified_at`` as the page rendered it.
        """
        try:
            loaded_at = datetime.datetime.fromisoformat(version or "")
        except ValueError:
            return False
        table = type(row)
        pk = table._meta.primary_key
        updated = await (
            table.update({getattr(table, c): v for c, v in changes.items()})
            .where(
                (pk == getattr(row, pk._meta.name))
                & (table.last_modified_at == loaded_at)
            )
            .returning(pk)
        )
        return bool(updated)

    @classmethod
    async def _read_changes(
        cls,
        popup: str,
        form: MultiMapping[object],
        guild_config: GuildConfigs,
    ) -> dict[str, object]:
        """Read the form, checking channels, roles and emojis with Discord as needed."""
        settings_to_check = POPUPS[popup][1]
        has_channels = any(key in CHANNELS for key in settings_to_check)
        has_roles = any(key in PREFIXES for key in settings_to_check)
        channel_ids: set[int] | None = set()
        role_ids: set[int] | None = set()

        try:
            if has_channels:
                channel_ids = set(await guild_home.guild_channels(guild_config.guild_id))

            if has_roles:
                role_ids = set(await guild_home.guild_roles(guild_config.guild_id))

        except guild_home.DISCORD_ERRORS:
            # Still save the rest; read_form refuses only new channels/roles.
            logger.warning(
                "Couldn't fetch channels or roles for guild %s",
                guild_config.guild_id,
                exc_info=True,
            )
            channel_ids = None if has_channels else set()
            role_ids = None if has_roles else set()

        changes = read_form(popup, form, guild_config, channel_ids, role_ids)
        await cls._validate_emojis(guild_config, changes)
        return changes

    @staticmethod
    async def _validate_emojis(guild_config: GuildConfigs, changes: dict) -> None:
        """Check emojis as the bot does (it reacts in the suggestions channel).

        Valid ones are converted to the bot's storage format in place.
        """
        to_check = [c for c in EMOJIS if changes.get(c)]
        if not to_check:
            return

        if guild_config.suggestions_channel_id is None:
            msg = "Please choose a suggestions channel before setting custom emojis."
            raise SettingsError(msg)

        async with constants.DISCORD_REST_CLIENT.acquire(
            constants.BOT_TOKEN, hikari.TokenType.BOT
        ) as rest:
            for column in to_check:
                try:
                    parsed = await emojis.validate_emoji(
                        rest, guild_config.suggestions_channel_id, changes[column]
                    )

                except guild_home.DISCORD_ERRORS:
                    logger.warning(
                        "Couldn't check vote emojis for guild %s",
                        guild_config.guild_id,
                        exc_info=True,
                    )
                    raise SettingsError(DISCORD_DOWN) from None

                except ValueError as e:
                    if "missing_channel_perms" in str(e):
                        msg = (
                            "To check emojis the bot needs to post and add reactions "
                            "in the suggestions channel."
                        )
                    else:
                        msg = f"The bot can't use {changes[column]} as a vote emoji."

                    raise SettingsError(msg) from None

                changes[column] = emojis.emoji_to_db(parsed)

    @get(
        path="/{guild_id:int}",
        name="view_guild",
        guards=[ensure_user_is_in_guild],
    )
    async def view_guild(
        self,
        request: Request,
        guild_id: int,
        refresh: bool = False,
        suggestions_to_filter: Annotated[
            Literal["recent", "pending", "mine"] | None,
            QueryParameter(name="suggestions"),
        ] = None,
    ) -> Template:
        oauth_entry: OAuthEntry = await request.user.get_oauth_entry()
        guild_data = await DISCORD_OAUTH.get_user_data_in_guild(
            oauth_entry.access_token, user_id=oauth_entry.oauth_id, guild_id=guild_id
        )
        guild_name = guild_data["name"] if guild_data else "Unknown"

        if not await DISCORD_OAUTH.is_bot_in_guild(guild_id):
            return html_template(
                "guilds/not_in_guild.jinja",
                context={"guild_name": guild_name, "guild_id": guild_id},
            )

        can_manage = can_manage_guild(guild_data) or bool(request.user.admin)
        context = {
            "guild_name": guild_name,
            "guild_id": guild_id,
            "can_manage": can_manage,
            "docs_url": guild_home.DOCS_URL,
            "support_url": guild_home.SUPPORT_URL,
            "discord_url": f"https://discord.com/channels/{guild_id}",
            # The newest suggestions, for members and managers alike: the same
            # ones the suggestion list shows them.
            **await guild_home_suggestions(
                guild_id, suggestions_to_filter, user_id=oauth_entry.oauth_id
            ),
        }

        if refresh:
            # Totally based, doesn't actually check anything on its own
            # but gives the user a sense of 'ah it's fine it rechecked'
            logger.debug(
                "Dashboard user %s re-checked guild %s setup",
                request.user.id,
                guild_id,
                extra={"guild.id": guild_id, "dashboard.user.id": request.user.id},
            )

        if can_manage:
            guild_config: GuildConfigs = await configs.ensure_guild_config(guild_id)

            try:
                channels = await guild_home.guild_channels(guild_id)
                roles = await guild_home.guild_roles(guild_id)  # same cached lookup

            except guild_home.DISCORD_ERRORS:
                logger.warning(
                    "Couldn't fetch channels and roles for guild %s",
                    guild_id,
                    exc_info=True,
                )
                alert(
                    request,
                    "Couldn't fetch channels and roles for your guild. Check the bot has the relevant permissions.",
                    level="warning",
                )
                channels, roles = None, {}

            attention = await guild_home.attention_items(guild_config, channels)
            context.update(
                queue_hint=guild_home.queue_hint(guild_config, channels),
                attention=attention,
                needs_setup=any(item.is_setup for item in attention),
                checked_now=refresh,
                has_premium=await guild_config.premium_is_enabled(),
                free_premium=ENABLE_FREE_GUILD_PREMIUM,
                summaries=guild_home.get_settings_summaries(guild_config, channels),
                guild_config=guild_config,
                channel_options=[(c.id, f"#{c.name}") for c in (channels or {}).values()],
                role_options=[(r.id, f"@{r.name}") for r in roles.values()],
                languages=LANGUAGES,
                cooldown_periods=COOLDOWN_PERIODS,
                split_prefix=split_prefix,
            )

        return html_template(
            "guilds/view_guild.jinja",
            context=context,
            csp_allow_discord_cdn_in_images=True,  # custom vote emojis
        )
