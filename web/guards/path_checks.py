from litestar.connection import ASGIConnection
from litestar.exceptions import NotFoundException
from litestar.handlers import BaseRouteHandler

from web.util import alert

GUILD_ID_SEGMENT = "{guild_id}"


async def ensure_guild_id_is_digits(
    connection: ASGIConnection, _: BaseRouteHandler
) -> None:
    """A ``guild_id`` in the path is plain digits, as Discord writes ids, or 404.

    Litestar reads ``{guild_id:int}`` with ``int()``, which also takes "-1",
    "+1", "1_0" and non-ASCII digits like "١٢". By the time a guard runs only
    the number is left, so this checks the path segment as it was sent: the
    route's template (``/guilds/{guild_id}/...``) says which segment it is.
    """
    template = connection.scope.get("path_template", "").split("/")
    if GUILD_ID_SEGMENT not in template:  # a route without one, such as the list
        return

    segments = connection.scope["path"].split("/")
    index = template.index(GUILD_ID_SEGMENT)
    guild_id = segments[index] if index < len(segments) else ""
    if not (guild_id.isascii() and guild_id.isdecimal()):
        alert(connection, "That isn't a valid guild ID.", level="error")
        raise NotFoundException


async def ensure_sid_has_no_nul(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    """A suggestion ``sid`` in the path has no NUL character, or 404.

    Postgres refuses NUL in text, so the lookup would raise instead of finding
    nothing. Routes without a ``sid`` pass.
    """
    sid = connection.path_params.get("sid")
    if sid is not None and "\x00" in sid:
        raise NotFoundException
