import hikari
from litestar import get, post
from litestar.response import Template, Redirect
from starlette.requests import Request

from shared.saq.worker import SAQ_QUEUE
from web import constants
from web.middleware import EnsureAdmin
from web.util import html_template, alert


@get(path="/", include_in_schema=False)
async def home(request: Request) -> Template:
    return html_template("home.jinja", {"title": "Landing page"})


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
