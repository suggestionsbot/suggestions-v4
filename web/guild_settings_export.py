"""Moving guilds' settings from the main bot to a custom instance, as a file."""

from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from shared.tables import GuildConfigs, PremiumGuildConfigs
from shared.utils import configs

MAX_BIGINT: Final = 2**63 - 1

DiscordId = Annotated[int, Field(gt=0, le=MAX_BIGINT)]
Emoji = Annotated[str, Field(max_length=65)]
# Postgres refuses NUL in text
SavedText = Annotated[str, Field(pattern=r"^[^\x00]*$", max_length=4000)]


class ExportModel(BaseModel):
    # Strict so "false" isn't quietly read as a setting being on
    model_config = ConfigDict(extra="forbid", strict=True)


class GuildSettings(ExportModel):
    """Every GuildConfigs setting. A test checks new columns aren't forgotten."""

    keep_logs: bool
    generic_dm_messages_disabled: bool
    log_channel_id: DiscordId | None
    queued_suggestion_channel_id: DiscordId | None
    queued_suggestion_log_channel_id: DiscordId | None
    threads_for_suggestions: bool
    suggestions_channel_id: DiscordId | None
    update_channel_id: DiscordId | None
    can_have_anonymous_suggestions: bool
    auto_archive_threads: bool
    uses_suggestion_queue: bool
    virtual_suggestions_queue: bool
    can_have_images_in_suggestions: bool
    allow_anonymous_moderators: bool
    allow_neutral_votes: bool
    blocked_users: list[DiscordId]
    ping_on_thread_creation: bool
    primary_language_raw: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{2,10}$")]
    suggestion_button_sticky_message: bool | None


class PremiumSettings(ExportModel):
    """Every PremiumGuildConfigs setting."""

    suggestions_prefix: SavedText | None
    queued_suggestions_prefix: SavedText | None
    suggestion_button_message_prefix: SavedText | None
    suggestion_button_hide_message: bool | None
    suggestion_button_message: SavedText | None
    cooldown_period: Literal["Hour", "Day", "Week", "Fortnight", "Month"]
    cooldown_amount: Annotated[int, Field(ge=0, lt=2**31)] | None
    up_vote_emoji: Emoji | None
    neutral_vote_emoji: Emoji | None
    down_vote_emoji: Emoji | None


class ExportedGuild(ExportModel):
    guild_id: DiscordId
    settings: GuildSettings
    premium: PremiumSettings


class GuildSettingsExport(ExportModel):
    version: Literal[1] = 1
    guilds: list[ExportedGuild]

    @classmethod
    async def for_guilds(cls, guild_ids: list[int]) -> Self:
        """Export these guilds, skipping any the bot was never set up in."""
        if not guild_ids:
            return cls(guilds=[])

        rows = await GuildConfigs.select().where(GuildConfigs.guild_id.is_in(guild_ids))
        premium_rows = await PremiumGuildConfigs.select().where(
            PremiumGuildConfigs.guild_id.is_in(guild_ids)
        )
        premium = {row["guild_id"]: row for row in premium_rows}
        return cls(
            guilds=[
                ExportedGuild(
                    guild_id=row["guild_id"],
                    settings=pick(GuildSettings, row),
                    premium=pick(PremiumSettings, premium[row["guild_id"]]),
                )
                for row in rows
                if row["guild_id"] in premium
            ]
        )

    async def load(self) -> None:
        """Replace the settings of every guild in this export, or none of them."""
        # noinspection protected-member
        async with GuildConfigs._meta.db.transaction():
            for guild in self.guilds:
                await configs.ensure_guild_config(guild.guild_id)
                await GuildConfigs.update(
                    columns_to_update(GuildConfigs, guild.settings)
                ).where(GuildConfigs.guild_id == guild.guild_id)
                await PremiumGuildConfigs.update(
                    columns_to_update(PremiumGuildConfigs, guild.premium)
                ).where(PremiumGuildConfigs.guild_id == guild.guild_id)


def pick[T: ExportModel](model: type[T], row: dict[str, Any]) -> T:
    return model(**{name: row[name] for name in model.model_fields})


def columns_to_update(
    table: type[GuildConfigs | PremiumGuildConfigs], settings: ExportModel
) -> dict[Any, Any]:
    return {getattr(table, name): value for name, value in settings}
