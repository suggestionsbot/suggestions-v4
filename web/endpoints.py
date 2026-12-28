import asyncio
import logging
from typing import Awaitable

import hikari
from litestar import get, post, Response
from litestar.response import Template, Redirect
from starlette.requests import Request

from shared.saq.worker import SAQ_QUEUE
from shared.utils.redis import are_all_clusters_up, fetch_oldest_version
from bot.constants import VERSION
from web import constants
from web.middleware import EnsureAdmin
from web.tables import Users
from web.util import html_template, alert

logger = logging.getLogger(__name__)


@get(path="/", include_in_schema=False)
async def home(request: Request) -> Template:
    return html_template("home.jinja", {"title": "Landing page"})


async def is_saq_running() -> bool:
    info = await SAQ_QUEUE.info()
    return bool(info["workers"])


async def is_healthy(name: str, check: Awaitable) -> bool:
    try:
        async with asyncio.timeout(2):
            healthy = bool(await check)

    except Exception:  # noqa: BLE001
        # Whatever went wrong, we can't use it
        logger.exception("Health check failed for %s", name)
        return False

    if not healthy:
        logger.error("Health check failed for %s", name)

    return healthy


async def fetch_version() -> str:
    try:
        async with asyncio.timeout(2):
            return await fetch_oldest_version()

    except Exception:
        # Not worth failing over, and we do at least know our own
        logger.exception("Could not fetch the bot's version")
        return VERSION


@get(path="/health", include_in_schema=False)
async def health() -> Response[dict[str, str]]:
    postgres, redis, saq, bot, version = await asyncio.gather(
        is_healthy("postgres", Users.raw("select 1")),
        is_healthy("redis", constants.REDIS_CLIENT.ping()),
        is_healthy("saq", is_saq_running()),
        is_healthy("bot", are_all_clusters_up()),
        fetch_version(),
    )
    if postgres and redis and saq and bot:
        status = "ok"

    elif postgres or redis:
        status = "degraded"

    else:
        status = "unavailable"

    # SAQ and the bot report through Redis, so we can't tell without it
    down = "down" if redis else "unknown"
    return Response(
        {
            "status": status,
            "postgres": "ok" if postgres else "down",
            "redis": "ok" if redis else "down",
            "saq": "ok" if saq else down,
            "bot": "ok" if bot else down,
            "version": version,
        },
        # Monitors only look at the code, so degraded has to fail too
        status_code=200 if status == "ok" else 503,
        headers={"Cache-Control": "no-store"},
    )


@get(path="/favicon.ico", include_in_schema=False)
async def favicon() -> Redirect:
    return Redirect("/static/favicon.ico", status_code=301)


@get(
    path="/mock/link_oauth_accounts",
    name="link_oauth_accounts",
    include_in_schema=False,
)
async def mock_oauth(request: Request) -> Redirect:
    alert(request, "OAuth is not supported on this application")
    return Redirect("/")


@get(
    path="/send-update",
    include_in_schema=False,
    name="send_update",
    middleware=[EnsureAdmin],
)
async def send_update() -> Template:
    return html_template("send-update.jinja", {"tested": False})


@post(path="/send-update", include_in_schema=False, middleware=[EnsureAdmin])
async def send_update_for_real(request: Request) -> Template:
    form = await request.form()
    content = form["content"]
    if not content:
        alert(request, "Content is required", level="error")
    else:
        await SAQ_QUEUE.enqueue("send_out_updates", content=content)
        alert(request, "The content sending has been queued.", level="success")

    return html_template("send-update.jinja", {"content": content, "tested": False})


@post(path="/send-update/test", include_in_schema=False, middleware=[EnsureAdmin])
async def send_update_test(request: Request) -> Template:
    form = await request.form()
    content = form["content"]
    if not content:
        alert(request, "Content is required", level="error")
    else:
        async with constants.DISCORD_REST_CLIENT.acquire(
            constants.BOT_TOKEN, hikari.TokenType.BOT
        ) as client:
            await client.create_message(1459693890662830102, content)  # v4-cmds

        alert(
            request, "Test update sent to Suggestions #v4-cmds channel", level="success"
        )

    return html_template("send-update.jinja", {"content": content, "tested": True})
