from bot.constants import MAX_CONTENT_LENGTH
from bot.hooks import early_ephemeral_defer
import io
import logging
from typing import cast

import hikari
import lightbulb

import shared.utils
from bot import constants, utils
from bot.localisation import Localisation
from bot.tables import MessageAddons, PossibleMessageAddons, CommandTypes, CommandInvokes
from shared.tables.suggestion import ResolveOutcome
from shared.tables import (
    GuildConfigs,
    UserConfigs,
    Suggestions,
    SuggestionStateEnum,
    QueuedSuggestions,
)

loader = lightbulb.Loader()
logger = logging.getLogger(__name__)


async def notify_of_new_queue_resolution(
    *,
    ctx: lightbulb.Context,
    reason: str | None,
    user_config: UserConfigs,
    localisations: Localisation,
) -> None:
    """Notify users not to use this command anymore."""
    extra = {}
    if reason is not None:
        extra["attachment"] = hikari.files.Bytes(
            io.StringIO(reason),
            "response.txt",
        )

    await ctx.respond(
        embed=utils.error_embed(
            title=localisations.get_localized_string(
                "commands.resolve.responses.queued_suggestion.title",
                user_config.primary_language,
            ),
            description=localisations.get_localized_string(
                "commands.resolve.responses.queued_suggestion.description",
                user_config.primary_language,
            ),
        ),
        ephemeral=True,
        **extra,
    )


async def get_message_addon(user_config: UserConfigs, apply_message_addon: bool) -> str:
    if not apply_message_addon:
        return ""

    ma = await MessageAddons.get_message(
        user_config,
        hint=PossibleMessageAddons.LEGACY_RESOLUTION_COMMANDS,
    )
    if ma is None:
        return ""

    return "\n\n" + await ma.as_string()


async def resolve_suggestion(
    suggestion: Suggestions,
    response: str | None,
    anonymously: bool,
    suggestion_state: SuggestionStateEnum,
    ctx: lightbulb.Context | lightbulb.components.MenuContext,
    user_config: UserConfigs,
    localisations: Localisation,
    apply_message_addon: bool = False,
) -> None:
    """Resolve via :meth:`Suggestions.resolve`, then reply to the moderator.

    The web dashboard calls the same method.
    """
    result = await suggestion.resolve(
        state=suggestion_state,
        note=response,
        anonymously=anonymously,
        resolver_id=user_config.user_id,
        resolver_display_name=ctx.user.display_name,
        rest=ctx.client.rest,
        localisations=localisations,
    )
    outcome = result.outcome

    if outcome is ResolveOutcome.NOT_ALLOWED_ANONYMOUS:
        extra = {}
        if response is not None:
            extra["attachment"] = hikari.files.Bytes(
                io.StringIO(response),
                "response.txt",
            )

        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.not_allowed_anonymous",
                user_config.primary_language,
            ),
            ephemeral=True,
            **extra,  # ty:ignore[invalid-argument-type]
        )
        return

    if outcome is ResolveOutcome.KEPT_LOGS:
        content = localisations.get_localized_string(
            "commands.resolve.responses.keep_logs_edit_soon",
            user_config.primary_language,
            extras={"SID": suggestion.sID},
        )
        content += await get_message_addon(user_config, apply_message_addon)
        await ctx.respond(content)
        return

    if outcome is ResolveOutcome.NO_LOG_CHANNEL:
        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.no_log_channel",
                user_config.primary_language,
            ),
            ephemeral=True,
        )
        return

    if outcome is ResolveOutcome.CANT_GET_LOG_CHANNEL:
        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.cant_get_log_channel",
                user_config.primary_language,
            ),
            ephemeral=True,
        )
        return

    # ResolveOutcome.MOVED_TO_LOG
    if result.missing_suggestion_channel_perms:
        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.missing_suggestion_channel_perms",
                user_config.primary_language,
            ),
            ephemeral=True,
        )

    content = localisations.get_localized_string(
        "commands.resolve.responses.resolved_immediately",
        user_config.primary_language,
        extras={"SID": suggestion.sID, "JUMP": suggestion.message_jump_link},
    )
    content += await get_message_addon(user_config, apply_message_addon)
    await ctx.respond(content, ephemeral=True)


async def autocomplete_callback(ctx: lightbulb.AutocompleteContext[str]) -> None:
    current_value: str = str(ctx.focused.value) or ""
    values_to_recommend = await shared.utils.get_sid_autocomplete_for_guild(
        guild_id=cast("int", ctx.interaction.guild_id),
        search=current_value,
        index="suggestion_sid_autocomplete_index",
    )
    await ctx.respond(values_to_recommend)


@loader.command
class ResolveCmd(
    lightbulb.SlashCommand,
    name="commands.resolve.name",
    description="commands.resolve.description",
    localize=True,
    contexts=[hikari.ApplicationContextType.GUILD],
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    hooks=[early_ephemeral_defer],
):
    suggestion_id = lightbulb.string(
        "commands.resolve.options.suggestion_id.name",
        "commands.resolve.options.suggestion_id.description",
        localize=True,
        autocomplete=autocomplete_callback,
    )
    resolution_state_raw = lightbulb.string(
        "commands.resolve.options.resolution.name",
        "commands.resolve.options.resolution.description",
        localize=True,
        choices=[
            lightbulb.Choice(
                "commands.resolve.options.resolution.menu.choices.1.name",
                "Approved",
                localize=True,
            ),
            lightbulb.Choice(
                "commands.resolve.options.resolution.menu.choices.2.name",
                "Rejected",
                localize=True,
            ),
            lightbulb.Choice(
                "commands.resolve.options.resolution.menu.choices.3.name",
                "Implemented",
                localize=True,
            ),
            lightbulb.Choice(
                "commands.resolve.options.resolution.menu.choices.4.name",
                "Duplicate",
                localize=True,
            ),
        ],
    )
    response = lightbulb.string(
        "commands.resolve.options.response.name",
        "commands.resolve.options.response.description",
        localize=True,
        default=None,
        max_length=MAX_CONTENT_LENGTH,
    )
    anonymously = lightbulb.boolean(
        "commands.resolve.options.anonymously.name",
        "commands.resolve.options.anonymously.description",
        default=False,
        localize=True,
    )

    @lightbulb.invoke
    async def invoke(
        self,
        ctx: lightbulb.Context,
        guild_config: GuildConfigs,
        user_config: UserConfigs,
        localisations: Localisation,
    ) -> None:
        sent_setup_message = await guild_config.ensure_config_is_setup(
            ctx=ctx, locale=user_config.primary_language
        )
        if sent_setup_message:
            return

        await CommandInvokes.create(
            user_config=user_config,
            guild_config=guild_config,
            action="/resolve",
            command_type=CommandTypes.SLASH_COMMAND,
        )
        note: str | None = (
            self.response.replace("\\n", "\n") if self.response is not None else None
        )
        state: SuggestionStateEnum = SuggestionStateEnum(self.resolution_state_raw)
        suggestion: Suggestions | None = await Suggestions.fetch_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if suggestion:
            await resolve_suggestion(
                suggestion,
                note,
                self.anonymously,
                state,
                ctx,
                user_config,
                localisations,
            )
            return

        qs: QueuedSuggestions | None = await QueuedSuggestions.fetch_queued_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if qs:
            await notify_of_new_queue_resolution(
                ctx=ctx,
                reason=note,
                user_config=user_config,
                localisations=localisations,
            )
            return

        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.suggestion_not_found",
                user_config.primary_language,
            ),
            ephemeral=True,
        )


@loader.command
class ApproveCmd(
    lightbulb.SlashCommand,
    name="commands.approve.name",
    description="commands.approve.description",
    localize=True,
    contexts=[hikari.ApplicationContextType.GUILD],
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    hooks=[early_ephemeral_defer],
):
    suggestion_id = lightbulb.string(
        "commands.approve.options.suggestion_id.name",
        "commands.approve.options.suggestion_id.description",
        localize=True,
        autocomplete=autocomplete_callback,
    )
    response = lightbulb.string(
        "commands.approve.options.response.name",
        "commands.approve.options.response.description",
        localize=True,
        default=None,
        max_length=MAX_CONTENT_LENGTH,
    )
    anonymously = lightbulb.boolean(
        "commands.approve.options.anonymously.name",
        "commands.approve.options.anonymously.description",
        default=False,
        localize=True,
    )

    @lightbulb.invoke
    async def invoke(
        self,
        ctx: lightbulb.Context,
        guild_config: GuildConfigs,
        user_config: UserConfigs,
        localisations: Localisation,
    ) -> None:
        sent_setup_message = await guild_config.ensure_config_is_setup(
            ctx=ctx, locale=user_config.primary_language
        )
        if sent_setup_message:
            return

        await CommandInvokes.create(
            user_config=user_config,
            guild_config=guild_config,
            action="/approve",
            command_type=CommandTypes.SLASH_COMMAND,
        )
        note: str | None = (
            self.response.replace("\\n", "\n") if self.response is not None else None
        )
        suggestion: Suggestions | None = await Suggestions.fetch_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if suggestion:
            await resolve_suggestion(
                suggestion,
                note,
                self.anonymously,
                SuggestionStateEnum.APPROVED,
                ctx,
                user_config,
                localisations,
                apply_message_addon=True,
            )
            return

        qs: QueuedSuggestions | None = await QueuedSuggestions.fetch_queued_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if qs:
            await notify_of_new_queue_resolution(
                ctx=ctx,
                reason=note,
                user_config=user_config,
                localisations=localisations,
            )
            return

        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.suggestion_not_found",
                user_config.primary_language,
            ),
            ephemeral=True,
        )


@loader.command
class RejectCmd(
    lightbulb.SlashCommand,
    name="commands.reject.name",
    description="commands.reject.description",
    localize=True,
    contexts=[hikari.ApplicationContextType.GUILD],
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    hooks=[early_ephemeral_defer],
):
    suggestion_id = lightbulb.string(
        "commands.reject.options.suggestion_id.name",
        "commands.reject.options.suggestion_id.description",
        localize=True,
        autocomplete=autocomplete_callback,
    )
    response = lightbulb.string(
        "commands.reject.options.response.name",
        "commands.reject.options.response.description",
        localize=True,
        default=None,
        max_length=MAX_CONTENT_LENGTH,
    )
    anonymously = lightbulb.boolean(
        "commands.reject.options.anonymously.name",
        "commands.reject.options.anonymously.description",
        default=False,
        localize=True,
    )

    @lightbulb.invoke
    async def invoke(
        self,
        ctx: lightbulb.Context,
        guild_config: GuildConfigs,
        user_config: UserConfigs,
        localisations: Localisation,
    ) -> None:
        sent_setup_message = await guild_config.ensure_config_is_setup(
            ctx=ctx, locale=user_config.primary_language
        )
        if sent_setup_message:
            return

        await CommandInvokes.create(
            user_config=user_config,
            guild_config=guild_config,
            action="/reject",
            command_type=CommandTypes.SLASH_COMMAND,
        )
        note: str | None = (
            self.response.replace("\\n", "\n") if self.response is not None else None
        )
        suggestion: Suggestions | None = await Suggestions.fetch_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if suggestion:
            await resolve_suggestion(
                suggestion,
                note,
                self.anonymously,
                SuggestionStateEnum.REJECTED,
                ctx,
                user_config,
                localisations,
                apply_message_addon=True,
            )
            return

        qs: QueuedSuggestions | None = await QueuedSuggestions.fetch_queued_suggestion(
            self.suggestion_id,
            guild_config.guild_id,
        )
        if qs:
            await notify_of_new_queue_resolution(
                ctx=ctx,
                reason=note,
                user_config=user_config,
                localisations=localisations,
            )
            return

        await ctx.respond(
            localisations.get_localized_string(
                "commands.resolve.responses.suggestion_not_found",
                user_config.primary_language,
            ),
            ephemeral=True,
        )


class ResolveMessageCommand(
    lightbulb.MessageCommand,
    name="message_commands.resolve.name",
    localize=True,
    contexts=[hikari.ApplicationContextType.GUILD],
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
):
    @classmethod
    async def build_resolve_modal(
        cls,
        *,
        user_configs: UserConfigs,
        guild_config: GuildConfigs,
        localisations: Localisation,
    ) -> list[hikari.impl.LabelComponentBuilder]:
        components = [
            hikari.impl.LabelComponentBuilder(
                label=localisations.get_localized_string(
                    "commands.resolve.options.resolution.name",
                    user_configs.primary_language,
                ).capitalize(),
                description=localisations.get_localized_string(
                    "commands.resolve.options.resolution.description",
                    user_configs.primary_language,
                ),
                component=hikari.impl.TextSelectMenuBuilder(
                    custom_id="resolution_state_raw",
                    parent=None,
                    options=[
                        hikari.impl.SelectOptionBuilder(
                            label=localisations.get_localized_string(
                                "commands.resolve.options.resolution.menu.choices.1.name",
                                user_configs.primary_language,
                            ),
                            value="Approved",
                        ),
                        hikari.impl.SelectOptionBuilder(
                            label=localisations.get_localized_string(
                                "commands.resolve.options.resolution.menu.choices.2.name",
                                user_configs.primary_language,
                            ),
                            value="Rejected",
                        ),
                        hikari.impl.SelectOptionBuilder(
                            label=localisations.get_localized_string(
                                "commands.resolve.options.resolution.menu.choices.3.name",
                                user_configs.primary_language,
                            ),
                            value="Implemented",
                        ),
                        hikari.impl.SelectOptionBuilder(
                            label=localisations.get_localized_string(
                                "commands.resolve.options.resolution.menu.choices.4.name",
                                user_configs.primary_language,
                            ),
                            value="Duplicate",
                        ),
                    ],
                    is_required=True,
                    min_values=1,
                    max_values=1,
                ),
            ),
            hikari.impl.LabelComponentBuilder(
                label=localisations.get_localized_string(
                    "commands.resolve.options.response.name",
                    user_configs.primary_language,
                ).capitalize(),
                description=localisations.get_localized_string(
                    "commands.resolve.options.response.description",
                    user_configs.primary_language,
                ),
                component=hikari.impl.TextInputBuilder(
                    custom_id="response",
                    style=hikari.TextInputStyle.PARAGRAPH,
                    required=False,
                    min_length=1,
                    max_length=constants.MAX_CONTENT_LENGTH,
                ),
            ),
        ]

        if guild_config.allow_anonymous_moderators:
            components.append(
                hikari.impl.LabelComponentBuilder(
                    label=localisations.get_localized_string(
                        "commands.resolve.options.anonymously.name",
                        user_configs.primary_language,
                    ).capitalize(),
                    description=localisations.get_localized_string(
                        "commands.resolve.options.anonymously.description",
                        user_configs.primary_language,
                    ),
                    component=hikari.impl.TextSelectMenuBuilder(
                        custom_id="anonymously",
                        parent=None,
                        options=[
                            hikari.impl.SelectOptionBuilder(
                                label=localisations.get_localized_string(
                                    "menus.resolve.yes",
                                    user_configs.primary_language,
                                ),
                                value="yes",
                            ),
                            hikari.impl.SelectOptionBuilder(
                                label=localisations.get_localized_string(
                                    "menus.resolve.no",
                                    user_configs.primary_language,
                                ),
                                value="no",
                                is_default=True,
                            ),
                        ],
                        min_values=1,
                        max_values=1,
                        is_required=False,
                    ),
                )
            )

        return components

    @lightbulb.invoke
    async def invoke(
        self,
        ctx: lightbulb.Context,
        user_config: UserConfigs,
        guild_config: GuildConfigs,
        localisations: Localisation,
    ) -> None:
        # 'self.target' contains the message object the command was executed on
        await CommandInvokes.create(
            user_config=user_config,
            guild_config=guild_config,
            action="Resolve Suggestion",
            command_type=CommandTypes.MESSAGE_COMMAND,
        )
        suggestion: Suggestions | None = await Suggestions.fetch_suggestion_by_message(
            channel_id=self.target.channel_id,
            message_id=self.target.id,
            guild_id=guild_config.guild_id,
        )
        if suggestion is None:
            await ctx.respond(
                localisations.get_localized_string(
                    "commands.resolve.responses.suggestion_not_found",
                    user_config.primary_language,
                ),
                ephemeral=True,
            )
            return

        components = await self.build_resolve_modal(
            localisations=localisations,
            user_configs=user_config,
            guild_config=guild_config,
        )

        link_id: str = await utils.otel.generate_trace_link_state()
        await ctx.respond_with_modal(
            localisations.get_localized_string(
                "message_commands.resolve.name",
                user_config.primary_language,
            ),
            f"resolve_modal:{link_id}:{suggestion.sID}",
            components=components,
        )
        return
