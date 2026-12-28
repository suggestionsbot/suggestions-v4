from __future__ import annotations

from typing import TYPE_CHECKING

from piccolo.columns import (
    Text,
    ForeignKey,
    LazyTableReference,
    Serial,
    Timestamptz,
    BigInt,
)
from piccolo.columns.indexes import IndexMethod
from piccolo.table import Table

from bot.utils import generate_id
from web.util import AuditMixin
from web.util.table_mixins import utc_now


class CustomInstances(AuditMixin, Table):
    if TYPE_CHECKING:
        id: Serial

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
        help_text="The bot ID to sub into invite urls etc. Derived from token on first view",
    )
    # Set by default, can be changed by user on first config
    dashboard_subdomain = Text(
        default=generate_id,
        unique=True,
        help_text="The subdomain of suggestions.bot chosen by the user or the generated default",
    )
    # These fields should all be PGP encrypted with Ethan's public key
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

    @property
    def oauth_callback_url(self) -> str:
        """The OAuth callback URL for this instance for the user to configure"""
        return f"https://{self.dashboard_subdomain}.suggestions.bot/auth/oauth/discord/authorize"

    async def invalidate(self):
        """Mark a token as expired and therefore not usable"""
        self.expires_at = utc_now()
        await self.save()
