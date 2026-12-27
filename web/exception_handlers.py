import html
import logging

import commons
from litestar.exceptions import (
    InternalServerException,
    NotFoundException,
    PermissionDeniedException,
)
from httpx_oauth.exceptions import GetProfileError
from litestar.response import Redirect, Response
from opentelemetry.trace import StatusCode, Status
from pydantic import BaseModel, Field
from starlette.requests import Request

from bot.constants import OTEL_TRACER
from web.util import html_template

logger = logging.getLogger(__name__)


class RedirectForAuth(Exception):
    """Mark this authentication failure as a request to receive it"""

    def __init__(self, next_route: str):
        self.next_route = html.escape(next_route)


class APIRedirectForAuth(BaseModel):
    status_code: int = 401
    message: str = (
        "You are attempting to access an authenticated "
        "resource without providing authentication."
    )
    redirect_uri: str = Field(description="Where to send a UI user for authentication")


class APIErrorModel(BaseModel):
    status_code: int = Field(description="The status code of this event")
    detail: str = Field(description="A descriptive error message")
    extra: dict = Field(description="Extra details")


def is_api_route(request: Request) -> bool:
    """Returns True if this occurred on an API route"""
    if (
        "route_handler" in request.scope
        and "is_api_route" in request.scope["route_handler"].opt
        and request.scope["route_handler"].opt["is_api_route"] is True
    ):
        return True
    return False


def redirect_for_auth(
    request: Request, exc: RedirectForAuth
) -> Response[Redirect] | Response[APIRedirectForAuth]:
    """Where auth is required, redirect for it. If its an API just dump an error"""
    next_url = (
        str(request.url_for("discord_sign_in")).rstrip("?")
        + f"?next_route={exc.next_route}"
    )
    if is_api_route(request):
        return Response(APIRedirectForAuth(redirect_uri=next_url), status_code=401)

    return Redirect(next_url)


def handle_500(request: Request, exc: InternalServerException) -> Response:
    with OTEL_TRACER.start_as_current_span("500 status code handler") as child:
        child.set_attribute("error.name", exc.__class__.__name__)
        child.set_status(Status(StatusCode.ERROR))
        child.record_exception(exc)
        logger.error(
            "Internal Server Error",
            extra={"traceback": commons.exception_as_string(exc)},
        )
        if is_api_route(request):
            return Response(
                APIErrorModel(
                    status_code=500, detail="Internal Server Error", extra={}
                ).model_dump_json(),
                status_code=500,
            )

        if "user" not in request.scope:
            request.scope["user"] = None  # Needs something

    return html_template("codes/500.jinja", status_code=500)


def handle_discord_being_unavailable(request: Request, exc: GetProfileError) -> Response:
    """Discord refused or failed a call for the user's data, rate limits included."""
    status = exc.response.status_code if exc.response is not None else None
    logger.warning(
        "Discord answered %s for a request",
        status,
        extra={"discord.status_code": status, "discord.request.url": str(request.url)},
    )
    if is_api_route(request):
        return Response(
            APIErrorModel(
                status_code=503, detail="Discord didn't respond", extra={}
            ).model_dump_json(),
            status_code=503,
        )

    if "user" not in request.scope:
        request.scope["user"] = None  # Needs something

    return html_template("codes/discord_503.jinja", status_code=503)


def handle_404(request: Request, exc: NotFoundException) -> Response:
    if is_api_route(request):
        return Response(
            APIErrorModel(
                status_code=404,
                detail="Route not found",
                extra={"requested_url": str(request.url)},
            ).model_dump_json(),
            status_code=404,
        )

    if "user" not in request.scope:
        request.scope["user"] = None  # Needs something

    return html_template("codes/404.jinja", status_code=404)


def handle_403(request: Request, exc: PermissionDeniedException) -> Response:
    if is_api_route(request):
        return Response(
            APIErrorModel(
                status_code=403,
                detail="Permission Denied",
                extra={"requested_url": str(request.url)},
            ).model_dump_json(),
            status_code=403,
        )

    if "user" not in request.scope:
        request.scope["user"] = None  # Needs something

    return html_template("codes/403.jinja", status_code=403)
