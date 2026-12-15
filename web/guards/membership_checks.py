import logging
from typing import cast

import hikari
from litestar import Request
from litestar.connection import ASGIConnection
from litestar.datastructures import State
from litestar.exceptions import PermissionDeniedException
from litestar.handlers import BaseRouteHandler

from web.exception_handlers import RedirectForAuth
from web.tables import OAuthEntry, Users
from web.util import alert

logger = logging.getLogger(__name__)


def can_manage_guild(guild_data: dict | None) -> bool:
    """Owner, or has MANAGE_GUILD or ADMINISTRATOR, per the user's guild list."""
    if guild_data is None:
        return False

    if guild_data["owner"] is True:
        return True

    perms = hikari.Permissions(guild_data["permissions"])
    return bool(
        perms & (hikari.Permissions.MANAGE_GUILD | hikari.Permissions.ADMINISTRATOR)
    )


async def user_can_manage_guild(connection: ASGIConnection, guild_id: int) -> bool:
    """Whether :func:`ensure_user_has_manage_permissions` would let this user in.

    For pages that only change what they show, such as the suggestion list's
    admin view. Uses the cached OAuth guild list, and has no side effects.
    """
    user = cast("Users | None", connection.scope.get("user"))  # noqa
    if user is None:
        return False

    if user.admin:
        return True

    from web.controllers.oauth_controller import DISCORD_OAUTH

    oauth_entry = await user.get_oauth_entry()
    if oauth_entry is None:  # no Discord login, so no Discord permissions
        return False

    guild_data = await DISCORD_OAUTH.get_user_data_in_guild(
        oauth_entry.access_token,
        user_id=oauth_entry.oauth_id,
        guild_id=guild_id,
    )
    return can_manage_guild(guild_data)


async def ensure_user_is_in_guild(
    request: ASGIConnection, route_handler: BaseRouteHandler
) -> None:
    request = cast(Request[Users, None, State], request)
    if not request.user or request.user is None:
        raise RedirectForAuth(str(request.url))

    from web.controllers.oauth_controller import DISCORD_OAUTH

    guild_id = request.path_params.get("guild_id")
    oauth_entry: OAuthEntry = await request.user.get_oauth_entry()
    user_is_in_guild = await DISCORD_OAUTH.is_user_in_guild(
        oauth_entry.access_token,
        user_id=oauth_entry.oauth_id,
        guild_id=guild_id,
    )
    if not user_is_in_guild:
        if request.user.admin:
            alert(
                request,
                "I am only letting you into this page because you are dashboard admin.",
                level="info",
            )
            return

        alert(request, "You must be in the guild to view it.", level="error")
        raise PermissionDeniedException

    return


async def ensure_user_has_manage_permissions(
    request: ASGIConnection, route_handler: BaseRouteHandler
) -> None:
    """Lets the following users through:
    - Dashboard admin
    - Server owner
    - Admin perms
    - Manage server perms

    """
    request = cast(Request[Users, None, State], request)
    if not request.user or request.user is None:
        raise RedirectForAuth(str(request.url))

    guild_id = request.path_params.get("guild_id")
    from web.controllers.oauth_controller import DISCORD_OAUTH

    oauth_entry: OAuthEntry = await request.user.get_oauth_entry()
    guild_data = await DISCORD_OAUTH.get_user_data_in_guild(
        oauth_entry.access_token,
        user_id=oauth_entry.oauth_id,
        guild_id=guild_id,
    )
    log_extra = {"guild.id": str(guild_id), "dashboard.user.id": request.user.id}
    if guild_data is None:
        if request.user.admin:
            logger.info(
                "Dashboard admin %s let into guild %s they aren't in",
                request.user.id,
                guild_id,
                extra=log_extra,
            )
            alert(
                request,
                "As a dashboard admin I am letting you in",
                level="info",
            )
            return

        logger.info(
            "Refused user %s for guild %s: not in it",
            request.user.id,
            guild_id,
            extra=log_extra,
        )
        alert(
            request,
            "You must be in the guild with sufficient permissions.",
            level="error",
        )
        raise PermissionDeniedException

    if can_manage_guild(guild_data):
        return

    if request.user.admin:
        logger.info(
            "Dashboard admin %s let into guild %s without Manage Server",
            request.user.id,
            guild_id,
            extra=log_extra,
        )
        alert(
            request,
            "As a dashboard admin I am letting you in",
            level="info",
        )
        return

    logger.info(
        "Refused user %s for guild %s: no Manage Server",
        request.user.id,
        guild_id,
        extra=log_extra,
    )
    alert(
        request,
        "You must have MANAGE_GUILD or ADMINISTRATOR permissions to view this page.",
        level="error",
    )
    raise PermissionDeniedException
