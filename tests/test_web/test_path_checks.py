from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from litestar.connection import ASGIConnection
from litestar.exceptions import NotFoundException

from web.guards import ensure_guild_id_is_digits, ensure_sid_has_no_nul, path_checks

if TYPE_CHECKING:
    from litestar.handlers import BaseRouteHandler

HANDLER = cast("BaseRouteHandler", None)


def connection(path: str, template: str) -> ASGIConnection:
    """A connection holding only the scope keys the guard reads."""
    scope = {"path": path, "path_template": template}
    return cast("ASGIConnection", SimpleNamespace(scope=scope))


@pytest.fixture(autouse=True)
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The alerts shown (the stand-in connection has no session to flash to)."""
    shown: list[str] = []
    monkeypatch.setattr(
        path_checks,
        "alert",
        lambda _conn, message, level: shown.append(f"{level}: {message}"),
    )
    return shown


GUILD_PAGE = "/guilds/{guild_id}"
SETTINGS = "/guilds/{guild_id}/settings/{section_id}"


@pytest.mark.parametrize("guild_id", ["0", "1", "601219766258106399", "9" * 30])
@pytest.mark.parametrize("template", [GUILD_PAGE, SETTINGS])
async def test_plain_digits_pass(guild_id: str, template: str, alerts: list[str]) -> None:
    path = template.replace("{guild_id}", guild_id).replace("{section_id}", "queue")
    await ensure_guild_id_is_digits(connection(path, template), HANDLER)
    assert alerts == []


@pytest.mark.parametrize(
    "guild_id",
    [
        "-1",
        "+1",
        "1_0",
        " 1",
        "1 ",
        "1.0",
        "0x1",
        "١٢",
        "\N{FULLWIDTH DIGIT ONE}",
        "abc",
    ],
)
@pytest.mark.parametrize("template", [GUILD_PAGE, SETTINGS])
async def test_anything_else_is_not_found(
    guild_id: str, template: str, alerts: list[str]
) -> None:
    """int() takes most of these, so the {guild_id:int} route would match them."""
    path = template.replace("{guild_id}", guild_id).replace("{section_id}", "queue")
    with pytest.raises(NotFoundException):
        await ensure_guild_id_is_digits(connection(path, template), HANDLER)

    assert alerts == ["error: That isn't a valid guild ID."]


async def test_only_the_guild_id_segment_is_checked() -> None:
    """The section is any text: it's the handler's to refuse."""
    path = "/guilds/1/settings/not-a-number"
    await ensure_guild_id_is_digits(connection(path, SETTINGS), HANDLER)


async def test_routes_without_a_guild_id_pass() -> None:
    await ensure_guild_id_is_digits(connection("/guilds", "/guilds"), HANDLER)


def with_params(**path_params: str) -> ASGIConnection:
    """A connection holding only the path params the sid guard reads."""
    return cast("ASGIConnection", SimpleNamespace(path_params=path_params))


@pytest.mark.parametrize("sid", ["\x00", "ab\x00cd", "abcd1234\x00"])
async def test_a_sid_with_nul_is_not_found(sid: str) -> None:
    """Postgres would refuse the lookup, so it's a 404 before any query."""
    with pytest.raises(NotFoundException):
        await ensure_sid_has_no_nul(with_params(guild_id="1", sid=sid), HANDLER)


async def test_a_plain_sid_passes() -> None:
    await ensure_sid_has_no_nul(with_params(guild_id="1", sid="abcd1234"), HANDLER)


async def test_routes_without_a_sid_pass() -> None:
    await ensure_sid_has_no_nul(with_params(guild_id="1"), HANDLER)
