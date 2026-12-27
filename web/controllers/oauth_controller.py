import html

from web.constants import CUSTOMS_SECRET_PATH
import asyncio
import logging
import secrets
from datetime import timedelta
from typing import Annotated, Any, cast

import commons
import hikari
import httpx
import orjson
from httpx_oauth.clients.discord import DiscordOAuth2
from httpx_oauth.exceptions import GetProfileError
from litestar import Controller, get, Request, post
from litestar.enums import RequestEncodingType
from litestar.params import Parameter, Body
from litestar.response import Template, Redirect
from pydantic import BaseModel, Field, model_validator

from web import constants
from web.controllers import AuthController
from web.middleware import EnsureAuth
from web.tables import MagicLinks, Users, OAuthEntry
from web.util import html_template, alert
from web.util.table_mixins import utc_now

logger = logging.getLogger(__name__)
CACHE_TYPES = bool | dict | int | list
# Longest Discord rate limit to wait out rather than show the member an error.
MAX_RETRY_AFTER_SECONDS = 3


# noinspection PyMethodMayBeStatic
class DiscordOAuth(DiscordOAuth2):
    async def cache_set(
        self,
        cache_key: str,
        data: CACHE_TYPES,
        *,
        ex: timedelta = timedelta(minutes=5),
    ) -> None:
        await constants.REDIS_CLIENT.setex(cache_key, ex, orjson.dumps(data))

    async def cache_get(self, cache_key: str) -> CACHE_TYPES | None:
        data_raw = await constants.REDIS_CLIENT.get(cache_key)
        if data_raw is None:
            return None

        return orjson.loads(data_raw)

    async def set_tmp_bot_joining_guild(self, guild_id: int) -> None:
        """Sets a tmp key to denote that we have told the user to go
        invite the bot to the guild.

        Given it takes a few minutes for the bot to update on its side,
        this allows us to have a seamless 'you can edit the bot'.

        Notes
        -----
        Its fine to edit guilds the bot isnt in. There should
        be no harm no foul, this just helps the onboarding process
        """
        cache_key = f"oauth:guilds:directed_to_invite:{guild_id}"
        timeout = timedelta(minutes=5)  # Enough for the bot to update
        await constants.REDIS_CLIENT.set(
            cache_key, orjson.dumps(guild_id), ex=int(timeout.total_seconds())
        )

    async def clear_user_guilds(self, user_id: int) -> None:
        cache_key = f"OAuth:list_of_user_guilds:{user_id}"
        await constants.REDIS_CLIENT.delete(cache_key)

    async def is_bot_in_guild(self, guild_id: int) -> bool:
        tmp_cache_key = f"oauth:guilds:directed_to_invite:{guild_id}"
        data = await self.cache_get(tmp_cache_key)
        if data:
            # Good enough, they have been directed
            # to invite recently
            return True

        cache_key = f"bot:guilds:is_in:{guild_id}"
        data = await self.cache_get(cache_key)
        if data:
            return True

        async with constants.DISCORD_REST_CLIENT.acquire(
            constants.BOT_TOKEN, hikari.TokenType.BOT
        ) as client:
            try:
                await client.fetch_guild(guild_id)
                await self.cache_set(cache_key, guild_id, ex=timedelta(minutes=30))
            except:
                return False
            else:
                return True

        return False

    async def guilds_with_bot(self, guild_ids: list[int]) -> set[int]:
        """Which of these guilds the bot is in, in one Redis round trip.

        Reads the keys the bot keeps in Redis (bot/tasks/store_guilds_in_redis.py),
        so it makes no Discord calls, however many guilds are asked about.
        """
        if not guild_ids:
            return set()

        found = await constants.REDIS_CLIENT.mget(
            [f"bot:guilds:is_in:{guild_id}" for guild_id in guild_ids]
        )
        return {
            guild_id
            for guild_id, value in zip(guild_ids, found, strict=True)
            if value is not None
        }

    async def get_user_data_in_guild(
        self, token, *, user_id: int, guild_id: int
    ) -> dict | None:
        user_guilds = await self.get_user_guilds(token, user_id=user_id)
        for guild in user_guilds:
            if guild["id"] == str(guild_id):
                return guild

        return None

    async def get_guild_name(self, token, *, user_id: int, guild_id: int):
        result = await self.get_user_data_in_guild(
            token, user_id=user_id, guild_id=guild_id
        )
        if result is None:
            return "Unknown"

        return result["name"]

    async def is_user_in_guild(self, token, *, user_id: int, guild_id: int) -> bool:
        result = await self.get_user_data_in_guild(
            token, user_id=user_id, guild_id=guild_id
        )
        return result is not None

    # noinspection PyMethodOverriding
    async def get_profile(self, token: str, user_id: int | None = None) -> dict[str, Any]:
        if user_id is not None:
            cache_key = f"oauth:user:profile:{user_id}"
            data = await self.cache_get(cache_key)
            if data:
                return data

        try:
            result = await super().get_profile(token)
        except httpx.TransportError as e:
            # No answer at all: a timeout or dropped connection
            raise GetProfileError(response=None) from e

        if user_id is not None:
            await self.cache_set(cache_key, result)
        return result

    async def get_user_guilds(self, token, *, user_id: int) -> list[dict[str, Any]]:
        """The user's guilds from Discord, sorted by name. Cached for five minutes."""
        cache_key = f"OAuth:list_of_user_guilds:{user_id}"
        data = await self.cache_get(cache_key)
        if data:
            # Only this method writes this key, and always a list of guilds.
            return cast("list[dict[str, Any]]", data)

        async with self.get_httpx_client() as client:
            for attempt in range(2):
                try:
                    response = await client.get(
                        "https://discord.com/api/v10/users/@me/guilds",
                        headers={
                            **self.request_headers,
                            "Authorization": f"Bearer {token}",
                        },
                    )
                except httpx.TransportError as e:
                    # No answer at all: a timeout or dropped connection. Try once more
                    if attempt:
                        raise GetProfileError(response=None) from e
                    continue

                # This route allows about one request a second per user, so pages
                # loaded together can be told to wait: do, once, if it's brief.
                wait = calculate_retry_after(response)
                if attempt or wait is None:
                    break

                await asyncio.sleep(wait)

            if response.status_code >= 400:
                raise GetProfileError(response=response)

            data = response.json()
            data: list[dict[str, Any]] = sorted(
                data, key=lambda k: k["name"].capitalize()
            )
            await self.cache_set(cache_key, data)
            return data


def calculate_retry_after(response: httpx.Response) -> float | None:
    """Seconds Discord asks us to wait before retrying, if a brief rate limit."""
    if response.status_code != 429:  # noqa: PLR2004 -- Too Many Requests
        return None

    try:
        wait = float(response.json()["retry_after"])
    except (ValueError, KeyError, TypeError):  # not Discord's JSON: Cloudflare's, say
        return None

    return wait if 0 <= wait <= MAX_RETRY_AFTER_SECONDS else None


DISCORD_OAUTH = DiscordOAuth(
    client_id=constants.get_secret(
        "OAUTH_DISCORD_CLIENT_ID",
        constants.infisical_client,
        secret_path=CUSTOMS_SECRET_PATH,
    ),
    client_secret=constants.get_secret(
        "OAUTH_DISCORD_CLIENT_SECRET",
        constants.infisical_client,
        secret_path=CUSTOMS_SECRET_PATH,
    ),
    scopes=[
        "identify",
        "email",
        "guilds",
    ],
)

# For a full list of providers supported natively please see
# https://frankie567.github.io/httpx-oauth/reference/httpx_oauth.clients/


class OAuth2Result(BaseModel):
    id: str
    email: str
    profile: dict


class LinkOAuthProvidersIn(BaseModel):
    providers: Annotated[
        dict[int, bool],
        Field(
            description="A mapping of OAuthEntry to if they should be allowed to auth",
            examples=[
                "provider-1=on&_csrf_token=aasfghjkl",
            ],
        ),
    ]

    @model_validator(mode="before")
    @classmethod
    def cast_to_expected(cls, data: Any) -> Any:
        # We assume here it is coming from multi-part forms
        # and therefore in the wack HTML format
        providers: dict[int, bool] = {}
        for k, v in data.items():
            k = cast(str, k)
            if k.startswith("provider-"):
                providers[int(k.removeprefix("provider-"))] = v.lower() == "allowed"

        return {"providers": providers}


class OAuthController(Controller):
    # The default implementation explicitly does not
    # store access tokens or refresh tokens outside of auth
    #
    # Also email is used as username for new users
    path = "/auth/oauth"
    include_in_schema = False
    tags = ["Authentication", "OAuth"]

    @classmethod
    async def get_user_from_oauth(
        cls,
        request: Request,
        provider: str,
        oauth_id: str,
        email: str | None,
        *,
        name: str = None,
    ) -> tuple[Users | None, Redirect | None, OAuthEntry | None]:
        oauth_id: int = int(oauth_id)  # Discord is ints and we only use discord
        oauth_entry: OAuthEntry | None = (
            await OAuthEntry.objects()
            .where(OAuthEntry.provider == provider)  # type: ignore
            .where(OAuthEntry.oauth_id == oauth_id)
            .first()
        )
        user_already_exists: bool = await Users.exists().where(Users.email == email)  # type: ignore
        if user_already_exists and oauth_entry is not None and oauth_entry.user is None:
            alert(
                request,
                "Looks like that user already exists and authenticates via "
                "other means. Please sign in and allow usage of this provider.",
                level="error",
            )
            return None, Redirect(request.url_for("link_oauth_accounts")), None

        if email is None and (oauth_entry is None or oauth_entry.user is None):
            # None if Discord has no email for them, or it is unverified
            alert(
                request,
                "Your Discord account needs a verified email address to sign in. "
                "Add or verify one in Discord, then try again.",
                level="error",
            )
            return None, Redirect(request.url_for("select_oauth_provider")), None

        if oauth_entry is None:
            oauth_entry = OAuthEntry(
                provider=provider, oauth_id=oauth_id, oauth_email=email
            )
            await oauth_entry.save()
            if user_already_exists:
                # Existing account,
                #   This helps mitigate account takeover from platforms
                #   that don't verify email ownership
                alert(
                    request,
                    "Looks like that user already exists and authenticates via "
                    "other means. Please sign in and allow usage of this provider.",
                    level="error",
                )
                return None, Redirect(request.url_for("link_oauth_accounts")), None

            if not constants.ALLOW_REGISTRATION:
                alert(
                    request,
                    "Sorry, we are not currently accepting new users",
                    level="error",
                )
                return None, Redirect("/"), None

            user = Users(
                username=email,
                name=name,
                email=email,
                password=secrets.token_hex(64),
                active=True,
                auths_without_password=True,
            )
            await user.save()
            oauth_entry.user = user

        ETHAN_ID = 271612318947868673  # noqa: N806
        user = await Users.objects().get(Users.id == oauth_entry.user)
        user = cast("Users", user)
        if oauth_id == ETHAN_ID and not user.admin:
            # Should be admin, save manually editing postgres
            user.admin = True
            await user.save()

        # It may have updated
        #   If so, update the link email but not our sites one
        oauth_entry.oauth_email = email or oauth_entry.oauth_email
        oauth_entry.last_login = utc_now()
        await oauth_entry.save()
        return (
            await Users.objects().get(Users.id == oauth_entry.user),
            None,
            oauth_entry,
        )

    @get("/select_provider", name="select_oauth_provider")
    async def get_select_provider(
        self, request: Request, next_route: str = "/"
    ) -> Template:
        next_route = html.escape(next_route)
        return html_template(
            "oauth/select_provider.jinja",
            {
                "next_route": next_route,
                "providers": [
                    (
                        k.name,
                        request.url_for("discord_sign_in", next_route=next_route),
                    )
                    for k in [DISCORD_OAUTH]
                ],
            },
        )

    @get("/link_providers", name="link_oauth_accounts", middleware=[EnsureAuth])
    async def get_link_oauth_accounts(self, request: Request) -> Template:
        providers = await OAuthEntry.objects().where(  # type: ignore
            OAuthEntry.oauth_email == request.user.email  # type: ignore
        )
        return html_template(
            "oauth/link_providers.jinja",
            {
                "providers": providers,
            },
        )

    @post("/link_providers", middleware=[EnsureAuth])
    async def post_link_oauth_accounts(
        self,
        request: Request,
        data: LinkOAuthProvidersIn = Body(media_type=RequestEncodingType.MULTI_PART),
    ) -> Template:
        for provider_id, value in data.providers.items():
            oauth_entry: OAuthEntry | None = (
                await OAuthEntry.objects()
                .where(OAuthEntry.id == provider_id)
                .where(OAuthEntry.oauth_email == request.user.email)  # type: ignore
                .first()
            )
            if oauth_entry is None:
                alert(
                    request,
                    f"Something went wrong linking {provider_id} to you. Please retry.",
                    level="error",
                )
                continue

            if value:
                oauth_entry.user = request.user
            else:
                oauth_entry.user = None
            await oauth_entry.save()

        alert(
            request,
            "Thank you, changes have been saved and should be reflected below.",
            level="success",
        )
        return html_template(
            "oauth/link_providers.jinja",
            {
                "providers": await OAuthEntry.objects().where(  # type: ignore
                    OAuthEntry.oauth_email == request.user.email  # type: ignore
                ),
            },
        )

    @get(path="/discord/sign_in", name="discord_sign_in")
    async def login_via_provider(
        self, request: Request, next_route: str = "/guilds"
    ) -> Redirect | Template:
        next_route = html.escape(next_route)
        provider_client = DISCORD_OAUTH
        provider = "discord"
        redirect_uri = request.url_for(
            f"authorize_{provider}", provider=provider, next_route=next_route
        )
        state = MagicLinks.generate_token()
        auth_url = await provider_client.get_authorization_url(
            redirect_uri=redirect_uri,
            state=state,
            extras_params={"allow_signup": constants.ALLOW_REGISTRATION},
        )
        response = Redirect(path=auth_url, status_code=302)
        response.set_cookie(
            key=f"{provider}_state",
            value=state,
            httponly=True,
            secure=constants.IS_PRODUCTION,
            max_age=int(timedelta(minutes=10).total_seconds()),
            samesite="lax",
        )
        response.set_cookie(
            key="next_route",
            value=next_route,
            httponly=True,
            secure=constants.IS_PRODUCTION,
            max_age=int(timedelta(minutes=10).total_seconds()),
            samesite="lax",
        )
        return response

    @get(path="/discord/authorize", name="authorize_discord")
    async def authorize_discord(
        self,
        code: str,
        request: Request,
        callback_state: str | None = Parameter(query="state", required=False),
    ) -> Template | Redirect:
        if (
            callback_state is None
            or request.cookies.get("discord_state") != callback_state
        ):
            alert(
                request,
                "Something went wrong validating Discord made this request. Try again.",
                level="error",
            )
            return html_template(
                "oauth/select_provider.jinja",
                {
                    "providers": [
                        (
                            "Discord",
                            request.url_for(
                                "discord_sign_in",
                            ),
                        )
                    ],
                },
            )

        try:
            provider_client: DiscordOAuth = DISCORD_OAUTH
            redirect_uri = request.url_for("authorize_discord")

            # returns an OAuth2Token
            oauth2_token = await provider_client.get_access_token(
                code=code, redirect_uri=redirect_uri
            )

            access_token = oauth2_token["access_token"]
            profile = await provider_client.get_profile(access_token)
            oauth_id, email = await provider_client.get_id_email(access_token)
            oauth_id = str(oauth_id)
            user, redirect, oauth_entry = await self.get_user_from_oauth(
                request,
                "discord",
                oauth_id,
                email,
                name=profile["global_name"],
            )
            if redirect is not None:
                return redirect

            oauth_entry.access_token = access_token
            oauth_entry.refresh_token = oauth2_token["refresh_token"]
            await oauth_entry.save()

        except Exception as e:
            if not constants.IS_PRODUCTION:
                raise

            alert(request, "Something went wrong, please try again.", level="error")
            logger.error(
                "OAuth route ran into issues",
                extra={"traceback": commons.exception_as_string(e)},
            )
            return html_template(
                "oauth/select_provider.jinja",
                {
                    "providers": [
                        (
                            k.name,
                            request.url_for(
                                "discord_sign_in",
                            ),
                        )
                        for k in [DISCORD_OAUTH]
                    ],
                },
            )

        next_route = AuthController.validate_next_route(
            request.cookies.get("next_route", "/")
        )
        response: Redirect = Redirect(next_route)
        user.last_login = utc_now()
        await user.save()
        cookie = await AuthController.create_session_for_user(user)
        response.set_cookie(
            key=AuthController.cookie_name,
            value=cookie,
            httponly=True,
            secure=constants.IS_PRODUCTION,
            max_age=int(AuthController.max_session_expiry.total_seconds()),
            samesite="lax",
        )
        response.delete_cookie("discord_state")
        response.delete_cookie("next_route")
        return response
