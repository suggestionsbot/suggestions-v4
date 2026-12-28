import datetime

import httpx
from litestar import Controller, get, Request
from litestar.response import Template

from web import constants
from web.controllers.oauth_controller import DISCORD_OAUTH
from web.middleware import EnsureAdmin
from web.tables import OAuthEntry
from web.util import html_template, alert


class DebugController(Controller):
    middleware = [EnsureAdmin]
    include_in_schema = False
    path = "/debug"

    @get(path="/stripe/thanks", name="debug_stripe_thanks")
    async def debug_stripe_thanks(self, request: Request) -> Template:
        alert(
            request,
            "Purchase successful! You may now redeem premium in guilds.",
            level="success",
        )
        return html_template("stripe/thanks.jinja")

    @get(path="/stripe/customs/thanks", name="debug_stripe_custom_thanks")
    async def debug_custom_stripe_thanks(self, request: Request) -> Template:
        return html_template("stripe/customs/thanks.jinja")

    @get(path="/stripe/users/thanks", name="debug_stripe_user_thanks")
    async def debug_stripe_user_thanks(self, request: Request) -> Template:
        return html_template("stripe/users/thanks.jinja")

    @get(path="/oauth/data", name="debug_oauth_data")
    async def list_oauth(self, request: Request) -> Template:
        """List all oauth raw data"""
        oauth_entry: OAuthEntry = await request.user.get_oauth_entry()
        profile = await DISCORD_OAUTH.get_profile(
            oauth_entry.access_token, oauth_entry.oauth_id
        )
        cache_key = f"OAUTH:GUILDS:{oauth_entry.oauth_id}"
        guild_cache_hit = await constants.REDIS_CLIENT.exists(cache_key)
        guilds = await DISCORD_OAUTH.get_user_guilds(
            oauth_entry.access_token, user_id=oauth_entry.oauth_id
        )
        return html_template(
            "debug/oauth_data.jinja",
            {
                "title": "OAuth Data",
                "profile": profile,
                "guilds": guilds,
                "guild_cache_hit": guild_cache_hit,
            },
        )
