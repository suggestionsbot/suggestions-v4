from hikari.api import TextDisplayComponentBuilder
import contextlib
import io
import logging
import time
import typing
from dataclasses import dataclass
from enum import Enum
from typing import cast

import hikari
from hikari.impl import ContainerComponentBuilder, MessageActionRowBuilder
from piccolo.columns import (
    Serial,
    Varchar,
    Text,
    ForeignKey,
    BigInt,
    Timestamptz,
    Array,
    Where,
    And,
    OnDelete,
)
from piccolo.columns.indexes import IndexMethod
from piccolo.columns.operators import Equal
from piccolo.query.functions.aggregate import Count
from piccolo.table import Table

from bot import constants, utils
from web.constants import SERVING_DOMAIN, IS_PRODUCTION
from bot.constants import (
    REJECTED_COLOR,
    APPROVED_COLOR,
    PENDING_COLOR,
    IMPLEMENTED_COLOR,
    DUPLICATE_COLOR,
)
from bot.localisation import Localisation
from shared.saq.worker import SAQ_QUEUE, enqueue_traced
from shared.tables import (
    GuildConfigs,
    UserConfigs,
)
from shared.tables.mixins import AuditMixin
from shared.tables.mixins.audit import utc_now
from bot.utils import generate_id

logger = logging.getLogger(__name__)


class SuggestionStateEnum(Enum):
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"
    CLEARED = "Cleared"
    IMPLEMENTED = "Implemented"
    DUPLICATE = "Duplicate"

    @classmethod
    def get_resolved_states(cls):
        return frozenset(SuggestionStateEnum) - {
            SuggestionStateEnum.PENDING,
            SuggestionStateEnum.CLEARED,
        }


class ResolveOutcome(Enum):
    NOT_ALLOWED_ANONYMOUS = "not_allowed_anonymous"
    """The guild doesn't allow anonymous moderators. Nothing was changed."""
    KEPT_LOGS = "kept_logs"
    """Resolved; the message is edited in place shortly (the guild keeps logs, or
    this changed an existing resolution)."""
    NO_LOG_CHANNEL = "no_log_channel"
    """The guild doesn't keep logs and has no log channel to move it to. Nothing
    was changed."""
    CANT_GET_LOG_CHANNEL = "cant_get_log_channel"
    """Resolved in the database, but the log channel couldn't be used."""
    MOVED_TO_LOG = "moved_to_log"
    """Resolved and posted in the log channel."""


@dataclass(slots=True)
class ResolveResult:
    outcome: ResolveOutcome
    missing_suggestion_channel_perms: bool = False
    """Couldn't delete the original message from the suggestions channel."""


class Suggestions(Table, AuditMixin):
    id = Serial(
        primary_key=True,
        unique=True,
        index=True,
    )
    sID = Varchar(
        default=generate_id,
        unique=True,
        index=True,
        index_method=IndexMethod.hash,
        help_text="The user facing id. This should be used everywhere.",
    )
    suggestion = Text(help_text="The actual content of this suggestion")
    guild_configuration = ForeignKey(
        GuildConfigs, index=True, on_delete=OnDelete.restrict
    )
    # Secret as if anon we don't want to reveal
    user_configuration = ForeignKey(
        UserConfigs, index=True, secret=True, on_delete=OnDelete.restrict
    )
    state_raw = Varchar(
        help_text="The current state of this suggestion",
        choices=SuggestionStateEnum,
        null=False,
        required=True,
    )
    moderator_note = Text(
        null=True,
        required=False,
        help_text="An optional note that was added by a moderator",
    )
    moderator_note_added_by = BigInt(
        null=True,
        default=None,
        required=False,
        secret=True,
        help_text="Who added the note to this user?",
    )
    moderator_note_added_by_display_text = Text(
        null=True,
        default=None,
        required=False,
        help_text="How should we display the moderator who added the note? "
        "Either name or <Anonymous>",
    )
    channel_id = BigInt(
        null=True,
        default=None,
        required=False,
        index=True,
        help_text="If this suggestion has been sent to discord, what channel is it in?",
    )
    message_id = BigInt(
        null=True,
        default=None,
        required=False,
        index=True,
        help_text="If this suggestion has been sent to discord, what is it's message id?",
    )
    thread_id = BigInt(
        null=True,
        default=None,
        required=False,
        help_text="If a thread was automatically created for this suggestion, what was it?",  # noqa: E501
    )
    # BigInt vs ForeignKey as we moderators dont need configs
    # Secret as if anon we don't want to reveal
    resolved_by = BigInt(
        null=True,
        default=None,
        required=False,
        secret=True,
        help_text="If the state is approved or rejected, who made that call?",
    )
    resolved_by_display_text = Text(
        null=True,
        default=None,
        required=False,
        help_text="How should we display the approver? Either name or <Anonymous>",
    )
    resolved_note = Text(
        null=True,
        default=None,
        required=False,
        help_text="If the state is approved or rejected, did they add a "
        "message to the closing state?",
    )
    resolved_at = Timestamptz(
        null=True,
        default=None,
        required=False,
        help_text="When this suggestion resolved?",
    )
    image_urls = Array(
        base_column=Text(),
        default=[],
        help_text="Optional image URLs to include in the suggestion embed. "
        "Will usually be a bot managed CF R2 link.",
        null=True,
        required=False,
    )
    author_display_name = Text(
        help_text="How should we display the author? Either name or <Anonymous>",
    )

    @property
    def footer_sid(self) -> str:
        return f"[{self.sID}]({self.dashboard_link})"
        # return f"`{self.sID}`"

    @property
    def dashboard_link(self) -> str:
        protocol = "https" if IS_PRODUCTION else "http"
        return (
            f"{protocol}://{SERVING_DOMAIN}/guilds/{self.guild_id}/suggestions/{self.sID}"
        )

    @property
    def message_jump_link(self) -> str:
        return (
            f"https://discord.com/channels/"
            f"{self.guild_id}/{self.channel_id}/{self.message_id}"
        )

    @property
    def thread_jump_link(self) -> str | None:
        if self.thread_id is None:
            return None
        return f"https://discord.com/channels/{self.guild_id}/{self.thread_id}"

    @property
    def state(self) -> SuggestionStateEnum:
        return SuggestionStateEnum(self.state_raw)

    @state.setter
    def state(self, value: SuggestionStateEnum) -> None:
        self.state_raw = value.value

    async def vote_counts(self) -> tuple[int, int, int]:
        """(up votes, down votes, neutral votes) in one query."""
        counts = await Suggestions.vote_counts_for([self.id])
        return counts[self.id]

    @classmethod
    async def vote_counts_for(
        cls, suggestion_ids: list[int]
    ) -> dict[int, tuple[int, int, int]]:
        """(up votes, down votes, neutral votes) for each suggestion id, in one query.

        Every id is in the result, with (0, 0, 0) when it has no votes.
        """
        from shared.tables import SuggestionVotes, SuggestionsVoteTypeEnum

        if not suggestion_ids:
            return {}

        order = (
            SuggestionsVoteTypeEnum.UpVote.value,
            SuggestionsVoteTypeEnum.DownVote.value,
            SuggestionsVoteTypeEnum.NeutralVote.value,
        )
        counts: dict[int, list[int]] = {sid: [0, 0, 0] for sid in suggestion_ids}
        rows = await (
            SuggestionVotes.select(
                SuggestionVotes.suggestion, SuggestionVotes.vote_type, Count()
            )
            .where(SuggestionVotes.suggestion.is_in(suggestion_ids))
            .group_by(SuggestionVotes.suggestion, SuggestionVotes.vote_type)
        )
        for row in rows:
            if row["vote_type"] in order:
                counts[row["suggestion"]][order.index(row["vote_type"])] = row["count"]

        return {sid: (up, down, neutral) for sid, (up, down, neutral) in counts.items()}

    @property
    def color(self) -> hikari.Color:
        if self.state is SuggestionStateEnum.REJECTED:
            return REJECTED_COLOR

        if self.state is SuggestionStateEnum.APPROVED:
            return APPROVED_COLOR

        if self.state is SuggestionStateEnum.IMPLEMENTED:
            return IMPLEMENTED_COLOR

        if self.state is SuggestionStateEnum.DUPLICATE:
            return DUPLICATE_COLOR

        return PENDING_COLOR

    @classmethod
    async def fetch_suggestion_by_message(
        cls, *, channel_id: int, message_id: int, guild_id: int
    ) -> typing.Self | None:
        """Simple helper method to also ensure configurations are prefetched."""
        query = (
            cls.objects(
                Suggestions.user_configuration,
                Suggestions.guild_configuration,
                Suggestions.guild_configuration.premium,  # ty: ignore[invalid-argument-type]
            )
            .where(
                And(
                    Where(Suggestions.channel_id, channel_id, operator=Equal),
                    And(
                        Where(Suggestions.message_id, message_id, operator=Equal),
                        Where(
                            Suggestions.guild_configuration.guild_id,
                            guild_id,
                            operator=Equal,
                        ),
                    ),
                )
            )
            .first()
        )

        return await query

    # noinspection PyPep8Naming
    @classmethod
    async def fetch_suggestion(
        cls, sID: str, guild_id: int, *, state: SuggestionStateEnum | None = None
    ) -> typing.Self | None:
        """Simple helper method to also ensure configurations are prefetched."""
        query = (
            cls.objects(
                Suggestions.user_configuration,
                Suggestions.guild_configuration,
                Suggestions.guild_configuration.premium,  # ty: ignore[invalid-argument-type]
            )
            .where(
                And(
                    Where(Suggestions.sID, sID, operator=Equal),
                    Where(
                        Suggestions.guild_configuration.guild_id, guild_id, operator=Equal
                    ),
                )
            )
            .first()
        )

        if state is not None:
            query = query.where(Suggestions.state_raw == state)

        return await query

    @property
    def guild_id(self) -> int:
        if self.guild_configuration is None:
            raise ValueError(
                "Suggestion must be fetched with foreign keys to use .guild_id"
            )
        return self.guild_configuration.guild_id

    @property
    def author_id(self) -> int:
        return self.user_configuration.user_id

    @property
    def is_anonymous(self) -> bool:
        return self.author_display_name == "Anonymous"

    async def queue_message_edit(
        self, *, exclude_buttons: bool = False, as_resolved: bool = False
    ) -> None:
        """Helper to queue the update of the message in discord."""
        from shared.saq.suggestions import queue_suggestion_edit

        await queue_suggestion_edit(
            suggestion_id=self.sID,
            guild_id=self.guild_id,
            exclude_buttons=exclude_buttons,
            as_resolved=as_resolved,
        )

    async def notify_users_of_new_suggestion(self) -> None:
        """Helper to queue user creation notifications."""
        await enqueue_traced(
            SAQ_QUEUE,
            "notify_users_of_new_suggestion",
            suggestion_id=self.sID,
            guild_id=self.guild_id,
            scheduled=time.time() + 5,
        )

    async def notify_users_of_resolution(self) -> None:
        """Helper to queue user resolution notifications."""
        await enqueue_traced(
            SAQ_QUEUE,
            "suggestion_resolved_notifications",
            suggestion_id=self.sID,
            guild_id=self.guild_id,
            scheduled=time.time() + 5,
        )

    async def resolve(  # noqa: PLR0912, PLR0915, C901 - ported from the bot
        self,
        *,
        state: SuggestionStateEnum,
        note: str | None,
        anonymously: bool,
        resolver_id: int,
        resolver_display_name: str | None,
        rest: hikari.api.RESTClient,
        localisations: Localisation,
    ) -> ResolveResult:
        """Resolve (or re-resolve) this suggestion and update Discord to match.

        Shared by the bot's commands and the web dashboard. It never responds to
        anyone: it reports what happened, for each caller to word in its own way.

        Uses the guild config that fetch_suggestion() loads with it so must be set.
        """
        if self.guild_configuration is None:
            raise ValueError("Suggestion must be fetched with foreign keys to resolve")

        logger.debug(
            "Attempting to resolve suggestion %s",
            self.sID,
            extra={
                "suggestion.id": self.sID,
                "interaction.guild.id": self.guild_configuration.guild_id,
            },
        )
        if anonymously and not self.guild_configuration.allow_anonymous_moderators:
            return ResolveResult(ResolveOutcome.NOT_ALLOWED_ANONYMOUS)

        # Changing an existing resolution: its message has already been resolved (moved
        # to the log channel, or kept in place), so edit it rather than posting again.
        already_resolved = (
            self.state is not SuggestionStateEnum.PENDING
            and self.channel_id is not None
            and self.message_id is not None
        )
        # Otherwise it moves to the log channel, which needs one: refuse before
        # changing anything, as the bot's reply asks for one to be set first.
        moves_to_log = not (self.guild_configuration.keep_logs or already_resolved)
        if moves_to_log and self.guild_configuration.log_channel_id is None:
            return ResolveResult(ResolveOutcome.NO_LOG_CHANNEL)

        self.state = state
        self.resolved_at = utc_now()
        self.resolved_note = note
        self.resolved_by = resolver_id
        self.resolved_by_display_text = utils.generate_author_text(
            resolver_display_name, resolver_id, is_anonymous=anonymously
        )
        await self.save()

        # Archive thread if required
        if self.guild_configuration.auto_archive_threads and self.thread_id:
            try:
                thread = await rest.fetch_channel(self.thread_id)
                thread = cast("hikari.GuildThreadChannel", thread)
            except (hikari.NotFoundError, hikari.ForbiddenError):
                # Failing to archive a thread isn't worth stopping the resolution for.
                pass

            else:
                if not thread.is_archived and not thread.is_locked:
                    with contextlib.suppress(hikari.NotFoundError, hikari.ForbiddenError):
                        await thread.send(
                            localisations.get_localized_string(
                                "commands.resolve.responses.locking_thread",
                                self.guild_configuration.primary_language,
                            ),
                        )

                    with contextlib.suppress(hikari.NotFoundError, hikari.ForbiddenError):
                        await thread.edit(locked=True, archived=True)
                        logger.debug(
                            "Locked thread for suggestion %s",
                            self.sID,
                            extra={
                                "suggestion.id": self.sID,
                                "interaction.guild.id": self.guild_configuration.guild_id,
                            },
                        )

        # Edit message inline with guild configuration, or (a changed resolution)
        # where it already is.
        if not moves_to_log:
            await self.queue_message_edit(exclude_buttons=True, as_resolved=True)
            await self.notify_users_of_resolution()
            return ResolveResult(ResolveOutcome.KEPT_LOGS)

        # Need to delete from the original channel and move to new one
        try:
            log_channel = await rest.fetch_channel(
                self.guild_configuration.log_channel_id
            )
            log_channel = cast("hikari.GuildTextChannel", log_channel)
        except (hikari.NotFoundError, hikari.ForbiddenError):
            return ResolveResult(ResolveOutcome.CANT_GET_LOG_CHANNEL)

        try:
            components = await self.as_components(
                guild_config=self.guild_configuration,
                locale=self.guild_configuration.primary_language,
                rest=rest,
                localisations=localisations,
                exclude_buttons=True,
                as_resolved=True,
            )
            log_message = await log_channel.send(components=components)
        except (hikari.NotFoundError, hikari.ForbiddenError):
            return ResolveResult(ResolveOutcome.CANT_GET_LOG_CHANNEL)

        missing_perms = False
        try:
            original_suggestion_message: hikari.Message | None = None
            if self.channel_id is not None and self.message_id is not None:
                original_suggestion_message = await rest.fetch_message(
                    self.channel_id,
                    self.message_id,
                )
        except (hikari.NotFoundError, hikari.ForbiddenError):
            # The original was deleted, which is fine: we've made the log anyway.
            pass
        else:
            try:
                if original_suggestion_message is not None:
                    await original_suggestion_message.delete()
            except hikari.ForbiddenError:
                missing_perms = True

        self.channel_id = log_message.channel_id
        self.message_id = log_message.id
        await self.guild_configuration.queue_sticky_button_edit(log_message.channel_id)
        # Only where the message now is: Discord may have taken a while, and a full save
        # would undo anything changed meanwhile (a note added from the bot, say).
        await self.save([Suggestions.channel_id, Suggestions.message_id])
        await self.notify_users_of_resolution()
        return ResolveResult(
            ResolveOutcome.MOVED_TO_LOG, missing_suggestion_channel_perms=missing_perms
        )

    async def set_moderator_note(
        self,
        *,
        note: str | None,
        moderator_id: int,
        moderator_display_name: str | None,
        anonymously: bool = False,
    ) -> None:
        """Add, replace or (with ``note=None``) remove the moderator note.

        Saves and queues the Discord message edit. Call
        ``bot.extensions.notes.notify_user_of_change`` afterwards to DM the author.
        """
        if note is None:
            self.moderator_note = None
            self.moderator_note_added_by = None
            self.moderator_note_added_by_display_text = None

        else:
            self.moderator_note = note
            self.moderator_note_added_by = moderator_id
            self.moderator_note_added_by_display_text = utils.generate_author_text(
                moderator_display_name, moderator_id, is_anonymous=anonymously
            )

        await self.save()
        # A resolved suggestion's message stays resolved: no vote buttons coming back.
        resolved = self.state in SuggestionStateEnum.get_resolved_states()
        await self.queue_message_edit(exclude_buttons=resolved, as_resolved=resolved)

    async def as_components(
        self,
        rest: hikari.api.RESTClient,
        locale: hikari.Locale | str,
        localisations: Localisation,
        *,
        guild_config: GuildConfigs,
        as_resolved: bool = False,
        exclude_buttons: bool = False,
        exclude_votes: bool = False,
        prefix: str | None = None,
    ) -> list[
        ContainerComponentBuilder | MessageActionRowBuilder | TextDisplayComponentBuilder
    ]:
        rough_content_length = len(self.suggestion)
        if self.resolved_note:
            rough_content_length += len(self.resolved_note)
        if self.moderator_note:
            rough_content_length += len(self.moderator_note)
        if prefix:
            rough_content_length += len(prefix)

        # Discord caps total CV2 text at 4000; leave ~1000 for localised
        # headings, footer link, display names, emojis and the thread link
        is_probs_over_max_length = rough_content_length >= 3000  # noqa: PLR2004

        components: list = [
            hikari.impl.TextDisplayComponentBuilder(
                content=localisations.get_localized_string(
                    "components.suggestions.suggestion",
                    locale,
                    extras={"SUGGESTION": self.suggestion},
                    guild_config=guild_config,
                )
            )
        ]
        if self.image_urls:
            items: list[hikari.api.special_endpoints.MediaGalleryItemBuilder] = [
                hikari.impl.MediaGalleryItemBuilder(
                    media=entry,
                )
                for entry in self.image_urls
            ]
            components.append(hikari.impl.MediaGalleryComponentBuilder(items=items))

        components.append(
            hikari.impl.SeparatorComponentBuilder(
                divider=True,
                spacing=hikari.SpacingType.SMALL,
            )
        )
        await utils.insert_user_segment(
            user_id=self.author_id,
            components=components,
            rest=rest,
            locale=locale,
            data=self,
            locale_key="components.suggestions.submitter",
        )

        if self.moderator_note:
            to_write = self.moderator_note
            if is_probs_over_max_length:
                to_write = localisations.get_localized_string(
                    "components.suggestions.too_much_content",
                    locale,
                    extras={
                        "LINK": self.dashboard_link,
                    },
                    guild_config=guild_config,
                )
            components.append(
                hikari.impl.SeparatorComponentBuilder(
                    divider=True,
                    spacing=hikari.SpacingType.SMALL,
                )
            )
            content = localisations.get_localized_string(
                "components.suggestions.moderator_note",
                locale,
                extras={
                    "MODERATOR_NOTE_BY_DISPLAY": self.moderator_note_added_by_display_text,  # noqa: E501
                    "MODERATOR_NOTE": to_write,
                },
                guild_config=guild_config,
            )
            components.append(hikari.impl.TextDisplayComponentBuilder(content=content))

        if self.state is not SuggestionStateEnum.PENDING:
            components.append(
                hikari.impl.SeparatorComponentBuilder(
                    divider=True,
                    spacing=hikari.SpacingType.SMALL,
                )
            )
            content = io.StringIO()
            if self.resolved_note is not None and self.resolved_note:
                to_write = self.resolved_note
                if is_probs_over_max_length:
                    to_write = localisations.get_localized_string(
                        "components.suggestions.too_much_content",
                        locale,
                        extras={
                            "LINK": self.dashboard_link,
                        },
                        guild_config=guild_config,
                    )

                content.write(
                    localisations.get_localized_string(
                        "components.suggestions.resolved_note",
                        locale,
                        extras={
                            "RESOLVED_BY_NOTE": to_write,
                        },
                        guild_config=guild_config,
                    )
                )

            content.write(
                localisations.get_localized_string(
                    "components.suggestions.resolved_type",
                    locale,
                    extras={
                        "RESOLVED_TYPE": localisations.get_localized_string(
                            f"values.state.{self.state.value.lower()}",
                            locale,
                        ),
                    },
                    guild_config=guild_config,
                )
            )
            content.write(
                localisations.get_localized_string(
                    "components.suggestions.resolved",
                    locale,
                    extras={
                        "RESOLVED_BY_DISPLAY": self.resolved_by_display_text,
                    },
                    guild_config=guild_config,
                )
            )

            components.append(
                hikari.impl.TextDisplayComponentBuilder(content=content.getvalue())
            )

        (
            up_vote_emoji,
            down_vote_emoji,
            neutral_vote_emoji,
        ) = await guild_config.get_voting_emojis()
        if not exclude_votes:
            components.append(
                hikari.impl.SeparatorComponentBuilder(
                    divider=True,
                    spacing=hikari.SpacingType.SMALL,
                )
            )
            votes = io.StringIO()
            up_votes, down_votes, neutral_votes = await self.vote_counts()
            votes.write(f"{up_vote_emoji.mention}: **{up_votes}**\n")
            if guild_config.allow_neutral_votes:
                votes.write(f"{neutral_vote_emoji.mention}: **{neutral_votes}**\n")

            votes.write(f"{down_vote_emoji.mention}: **{down_votes}**")

            components.append(
                hikari.impl.TextDisplayComponentBuilder(
                    content=localisations.get_localized_string(
                        (
                            "components.suggestions.results_resolved"
                            if as_resolved
                            else "components.suggestions.results"
                        ),
                        locale,
                        extras={
                            "VOTES": votes.getvalue(),
                        },
                        guild_config=guild_config,
                    )
                )
            )
            if as_resolved and self.thread_jump_link is not None:
                components.append(
                    hikari.impl.TextDisplayComponentBuilder(
                        content=localisations.get_localized_string(
                            "components.suggestions.thread_link",
                            locale,
                            extras={
                                "JUMP_LINK": self.thread_jump_link,
                            },
                        )
                    )
                )

        extras = {
            "SID": self.footer_sid,
            "CREATED": (int(self.created_at.timestamp())),
        }
        if self.resolved_at is not None:
            extras["RESOLVED"] = int(self.resolved_at.timestamp())

        components.append(
            hikari.impl.TextDisplayComponentBuilder(
                content=localisations.get_localized_string(
                    (
                        "components.suggestions.footer_resolved"
                        if as_resolved
                        else "components.suggestions.footer"
                    ),
                    locale,
                    extras=extras,
                    guild_config=guild_config,
                ),
            )
        )

        result = []
        if prefix is not None:
            result.append(hikari.impl.TextDisplayComponentBuilder(content=prefix))

        result.append(
            hikari.impl.ContainerComponentBuilder(
                accent_color=self.color,
                components=components,
            )
        )
        if not exclude_buttons:
            vote_components = [
                hikari.impl.InteractiveButtonBuilder(
                    style=hikari.ButtonStyle.SECONDARY,
                    emoji=up_vote_emoji,
                    custom_id=f"v4_suggestions_up_vote:{self.sID}",
                )
            ]
            if guild_config.allow_neutral_votes:
                vote_components.append(
                    hikari.impl.InteractiveButtonBuilder(
                        style=hikari.ButtonStyle.SECONDARY,
                        emoji=neutral_vote_emoji,
                        custom_id=f"v4_suggestions_neutral_vote:{self.sID}",
                    )
                )

            vote_components.append(
                hikari.impl.InteractiveButtonBuilder(
                    style=hikari.ButtonStyle.SECONDARY,
                    emoji=down_vote_emoji,
                    custom_id=f"v4_suggestions_down_vote:{self.sID}",
                )
            )
            result.append(hikari.impl.MessageActionRowBuilder(components=vote_components))

        return result
