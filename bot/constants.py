from __future__ import annotations
import arrow
import commons

import os
import datetime
from datetime import timedelta
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast

import hikari
import lightbulb
from commons import value_to_bool
from commons.caching import TimedCache
from cooldowns import Cooldown
from dotenv import load_dotenv
from hikari import Color
from opentelemetry import trace

from bot.localisation import Localisation

if TYPE_CHECKING:
    from bot.utils import QueuedSuggestionsPaginator, ViewVotersPaginator

load_dotenv()

VERSION = "4.8"
MAX_CONTENT_LENGTH = 2000
ERROR_COLOR = Color.of((214, 48, 49))
REJECTED_COLOR = Color.of((207, 0, 15))
APPROVED_COLOR = Color.of((0, 230, 64))
IMPLEMENTED_COLOR = Color.of((133, 222, 255))
DUPLICATE_COLOR = Color.of((200, 89, 255))
PENDING_COLOR = Color.of((255, 214, 99))
EMBED_COLOR = Color.of((255, 214, 99))
OTEL_TRACER = trace.get_tracer(__name__)
LOADED_AT = datetime.datetime.now(datetime.UTC)  # Uptime calc
IS_MIGRATION_DATA_PRIOR_TO = arrow.get("2026-07-04 10:00:00.151313+00:00")
"""Creation dates prior to this can be considered as coming from v3"""
_HERE = Path(__file__).parent
LOCALISATIONS = Localisation(base_path=_HERE)
PAGINATOR_OBJECTS: TimedCache[str, QueuedSuggestionsPaginator | ViewVotersPaginator] = (
    TimedCache(
        global_ttl=timedelta(minutes=15),
        lazy_eviction=False,
        ttl_from_last_access=True,
    )
)
CONFIGURE_GROUP = lightbulb.Group(
    name="commands.configure.name",
    description="commands.configure.description",
    localize=True,
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    contexts=[hikari.ApplicationContextType.GUILD],
)
NOTES_GROUP = lightbulb.Group(
    name="commands.note.name",
    description="commands.note.description",
    localize=True,
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    contexts=[hikari.ApplicationContextType.GUILD],
)
USER_GROUP = lightbulb.Group(
    name="commands.user.name",
    description="commands.user.description",
    localize=True,
)
BLOCKLIST_GROUP = lightbulb.Group(
    name="commands.blocklist.name",
    description="commands.blocklist.description",
    localize=True,
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    contexts=[hikari.ApplicationContextType.GUILD],
)
QUEUE_GROUP = lightbulb.Group(
    name="commands.queue.name",
    description="commands.queue.description",
    localize=True,
    default_member_permissions=hikari.Permissions.MANAGE_GUILD,
    contexts=[hikari.ApplicationContextType.GUILD],
)
VIEW_GROUP = lightbulb.Group(
    name="commands.view.name",
    description="commands.view.description",
    localize=True,
    contexts=[hikari.ApplicationContextType.GUILD],
)


async def user_cooldown_bucket(interaction: hikari.CommandInteraction) -> tuple[int, int]:
    return cast("int", interaction.user.id), cast("int", interaction.guild_id)


GLOBAL_COMMAND_COOLDOWN = Cooldown(
    1,
    time_period=timedelta(seconds=3),
    bucket=user_cooldown_bucket,
)

DEFAULT_UP_VOTE = hikari.CustomEmoji(
    id=(
        hikari.Snowflake(1470358301555294320)
        if value_to_bool(os.environ.get("DEBUG"))
        else hikari.Snowflake(1478974500057124864)
    ),
    name="nerdSuccess",
    is_animated=False,
)
DEFAULT_DOWN_VOTE = hikari.CustomEmoji(
    id=(
        hikari.Snowflake(1470358346879209503)
        if value_to_bool(os.environ.get("DEBUG"))
        else hikari.Snowflake(1478974532839800932)
    ),
    name="nerdError",
    is_animated=False,
)
DEFAULT_NEUTRAL_VOTE = hikari.CustomEmoji(
    id=(
        hikari.Snowflake(1569234606169788436)
        if value_to_bool(os.environ.get("DEBUG"))
        else hikari.Snowflake(1569229772394070026)
    ),
    name="nerdNeutral",
    is_animated=False,
)

# Clustering stuff
CLUSTER_NAME: str | None = os.environ.get("CLUSTER_NAME")
CLUSTER_ID: int = int(os.environ.get("CLUSTER_ID", "1"))
if CLUSTER_NAME is None:
    CLUSTER_NAME = str(CLUSTER_ID)
TOTAL_SHARDS = int(os.environ.get("TOTAL_SHARDS", "1"))
SHARDS_PER_CLUSTER = int(os.environ.get("SHARDS_PER_CLUSTER", "10"))

# Command sync so only one cluster syncs
SYNC_APPLICATION_COMMANDS: bool = commons.value_to_bool(
    os.environ.get("SYNC_APPLICATION_COMMANDS", "1")
)

# Premium overrides that can be set for testing or custom instance
ENABLE_FREE_USER_PREMIUM: bool = commons.value_to_bool(
    os.environ.get("ENABLE_FREE_USER_PREMIUM", "0")
)
ENABLE_FREE_GUILD_PREMIUM: bool = commons.value_to_bool(
    os.environ.get("ENABLE_FREE_GUILD_PREMIUM", "0")
)
ENABLE_CUSTOM_NAME_AND_AVATARS: bool = commons.value_to_bool(
    os.environ.get("ENABLE_CUSTOM_NAME_AND_AVATARS", "0")
)
IS_CUSTOM_BOT: bool = commons.value_to_bool(os.environ.get("IS_CUSTOM_BOT", "0"))

if IS_CUSTOM_BOT:
    # Emojis uploaded for the main bot can't be used by other bots
    DEFAULT_UP_VOTE = hikari.UnicodeEmoji("👍")
    DEFAULT_DOWN_VOTE = hikari.UnicodeEmoji("👎")
    DEFAULT_NEUTRAL_VOTE = hikari.UnicodeEmoji("🤷")


class ErrorCode(IntEnum):
    SUGGESTION_MESSAGE_DELETED = 1
    MISSING_PERMISSIONS = 2
    MISSING_SUGGESTIONS_CHANNEL = 3
    MISSING_LOG_CHANNEL = 4
    SUGGESTION_NOT_FOUND = 5
    OWNER_ONLY = 6
    SUGGESTION_CONTENT_TOO_LONG = 7
    INVALID_GUILD_CONFIG_CHOICE = 8
    COMMAND_ON_COOLDOWN = 9
    GENERIC_FORBIDDEN = 10
    UNHANDLED_ERROR = 11
    GENERIC_NOT_FOUND = 12
    CONFIGURED_CHANNEL_NO_LONGER_EXISTS = 13
    MISSING_FETCH_PERMISSIONS_IN_SUGGESTIONS_CHANNEL = 14
    MISSING_FETCH_PERMISSIONS_IN_LOGS_CHANNEL = 15
    MISSING_TRANSLATION = 16
    SUGGESTION_RESOLUTION_ERROR = 17
    MISSING_SEND_PERMISSIONS_IN_SUGGESTION_CHANNEL = 18
    MISSING_THREAD_CREATE_PERMISSIONS = 19
    QUEUE_IMBALANCE = 20
    MISSING_QUEUE_CHANNEL = 21
    BLOCKLISTED_USER = 22
    MISSING_QUEUE_LOG_CHANNEL = 23
    MISSING_PERMISSIONS_IN_QUEUE_CHANNEL = 24
    INVALID_FILE_TYPE = 25
    BOT_NOT_CONFIGURED = 26

    @classmethod
    def from_value(cls, value: int) -> ErrorCode:
        return ErrorCode(value)
