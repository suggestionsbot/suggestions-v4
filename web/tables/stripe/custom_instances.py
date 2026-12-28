from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING

from piccolo.columns import (
    Array,
    Text,
    ForeignKey,
    LazyTableReference,
    Serial,
    Timestamptz,
    BigInt,
    Boolean,
    UUID,
)
from piccolo.columns.indexes import IndexMethod
from piccolo.table import Table

from bot.utils.id import generate_dashboard_subdomain
from web.constants import BOT_INVITE_URL, SERVING_DOMAIN
from web.util import AuditMixin
from web.util.table_mixins import utc_now

ADMIN_URL = f"https://{SERVING_DOMAIN}/stripe/custom_instances/admin"
# How long after a renewal is due that we wait before expiring something
RENEWAL_GRACE = timedelta(days=5)


class InstanceStatus(Enum):
    NEEDS_CONFIGURATION = "Needs configuration"
    SETTING_UP = "Setting up"
    LIVE = "Live"
    EXPIRED = "Expired"
    ENDED = "Ended"


class CustomInstances(AuditMixin, Table):
    if TYPE_CHECKING:
        id: Serial

    # Use this over id for anything people see, such as URLs
    public_id = UUID(
        unique=True,
        help_text="How this instance is referred to outside of the database",
    )
    subscription_id = Text(
        required=True,
        null=False,
        index=True,
        index_method=IndexMethod.hash,
        help_text="The Stripe id of the underlying subscription",
    )
    subscription_item_id = Text(
        required=True,
        null=False,
        index=True,
        index_method=IndexMethod.hash,
        help_text="The Stripe id of the underlying subscription item id from the invoice",
    )
    user = ForeignKey(
        LazyTableReference("Users", module_path="web.tables"),
        index=True,
        help_text="The user who owns this instance",
    )
    # Subscription length + 5 days
    expires_at = Timestamptz(
        null=False,
        help_text="When this token expires according to the underlying subscription.",
    )

    # Items required to run the instance
    bot_id = BigInt(
        default=None,
        null=True,
        help_text="The bot ID to sub into invite urls etc. Found from the token",
    )
    bot_name = Text(
        default=None,
        null=True,
        help_text="The bot's username when its token was saved",
    )
    # Set by default, can be changed by user on first config
    dashboard_subdomain = Text(
        default=generate_dashboard_subdomain,
        unique=True,
        help_text="The subdomain of suggestions.bot chosen by the user or the generated default",
    )
    # Set even if they keep the default, so we know when to show the OAuth redirect
    has_saved_subdomain = Boolean(
        default=False,
        help_text="Has the user saved their dashboard address yet?",
    )
    # These fields are all encrypted with CUSTOM_INSTANCE_PUBLIC_KEY.
    # Only Ethan holds the private key, so they can't be read back here
    bot_token = Text(
        null=True,
        default=None,
        help_text="The users bot token to run",
    )
    oauth_client_id = Text(
        null=True,
        default=None,
        help_text="The OAuth2 client ID for dashboard callbacks",
    )
    oauth_client_secret = Text(
        null=True,
        default=None,
        help_text="The OAuth2 client secret for dashboard callbacks",
    )

    guild_ids_to_export = Array(
        BigInt(),
        default=list,
        help_text="The guilds the user wants their settings copied over for",
    )

    # The user can only make changes while this is null
    submitted_at = Timestamptz(
        default=None,
        null=True,
        help_text="When the user submitted their configuration. Null to reopen it",
    )
    # Never cleared, unlike submitted_at, as setup may have begun by the time
    # it is reopened. Only what was never submitted is safe to forget about
    has_been_submitted = Boolean(
        default=False,
        help_text="Has this ever been submitted, even if it was since reopened?",
    )
    # Cleared on submission, as new details need deploying again
    deployed_at = Timestamptz(
        default=None,
        null=True,
        help_text="When the submitted configuration was deployed",
    )
    # Kept through reopening and submission, as the old copy is still running
    deployed_subdomain = Text(
        default=None,
        null=True,
        help_text="The subdomain a copy is running at. Null if nothing is running",
    )
    ended_at = Timestamptz(
        default=None,
        null=True,
        help_text="When the subscription ended, meaning this needs taking down",
    )

    @property
    def dashboard_url(self) -> str:
        return f"https://{self.dashboard_subdomain}.suggestions.bot"

    @property
    def admin_url(self) -> str:
        """The admin page, showing only this instance."""
        return f"{ADMIN_URL}?q={self.public_id}"

    @property
    def running_url(self) -> str | None:
        """Where a copy is running now, which may not be the address chosen since."""
        if self.deployed_subdomain is None:
            return None

        return f"https://{self.deployed_subdomain}.suggestions.bot"

    @property
    def oauth_callback_url(self) -> str:
        """The OAuth callback URL for this instance for the user to configure"""
        return f"{self.dashboard_url}/auth/oauth/discord/authorize"

    @property
    def invite_url(self) -> str:
        """Invites their bot to a guild. Only works once we have its token."""
        return f"{BOT_INVITE_URL}&client_id={self.bot_id}"

    @property
    def display_name(self) -> str:
        return self.bot_name or "New custom instance"

    @property
    def status(self) -> InstanceStatus:
        if self.ended_at is not None:
            return InstanceStatus.ENDED

        if self.expires_at <= utc_now():
            return InstanceStatus.EXPIRED

        if self.submitted_at is None:
            return InstanceStatus.NEEDS_CONFIGURATION

        if self.deployed_at is None:
            return InstanceStatus.SETTING_UP

        return InstanceStatus.LIVE

    @property
    def is_paid_for(self) -> bool:
        return self.status not in (InstanceStatus.EXPIRED, InstanceStatus.ENDED)

    @property
    def is_running(self) -> bool:
        """True if a copy is up for people to use, even if it's since been reopened."""
        return self.is_paid_for and self.deployed_subdomain is not None

    @property
    def renews_at(self) -> datetime:
        return self.expires_at - RENEWAL_GRACE

    @property
    def can_be_submitted(self) -> bool:
        return self.has_saved_subdomain and not self.missing_fields

    @property
    def missing_fields(self) -> list[str]:
        """The required columns the user hasn't given us yet."""
        required = ("bot_token", "oauth_client_id", "oauth_client_secret")
        return [column for column in required if getattr(self, column) is None]
