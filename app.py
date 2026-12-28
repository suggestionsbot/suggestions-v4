from typing import Any

from bot.constants import IS_CUSTOM_BOT
import os
from urllib.parse import quote_plus

import humanize
import jinja2
import litestar_saq
from dotenv import load_dotenv
from httpx_oauth.exceptions import GetProfileError
from litestar import Litestar, asgi, Request
from litestar.config.cors import CORSConfig
from litestar.config.csrf import CSRFConfig
from litestar.contrib.jinja import JinjaTemplateEngine
from litestar.contrib.opentelemetry import OpenTelemetryPlugin, OpenTelemetryConfig
from litestar.datastructures import ResponseHeader, State
from litestar.exceptions import NotFoundException, PermissionDeniedException
from litestar.middleware.rate_limit import RateLimitConfig
from litestar.middleware.session.client_side import CookieBackendConfig
from litestar.openapi import OpenAPIConfig
from litestar.openapi.plugins import (
    ScalarRenderPlugin,
)
from litestar.openapi.spec import SecurityScheme, Components
from litestar.plugins.flash import FlashPlugin, FlashConfig
from litestar.static_files import StaticFilesConfig
from litestar.status_codes import HTTP_500_INTERNAL_SERVER_ERROR
from litestar.template import TemplateConfig
from litestar.types import Receive, Scope, Send, Empty
from litestar_saq import SAQPlugin, SAQConfig, QueueConfig, CronJob
from opentelemetry import trace
from piccolo.engine import engine_finder
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from web import constants, guards
from shared.saq import worker as saq_worker
from shared.saq import suggestions as suggestions_worker
from shared.saq import user_notifications as suggestions_user_notifications_worker
from shared.saq import error_propagation as error_propagation_worker
from shared.saq import aggregate_command_invokes as aggregate_command_invokes_worker
from shared.saq import update_channel as update_channel_worker
from shared.saq import custom_instances as custom_instances_worker
from web.admin_portal import configure_piccolo_admin
from web.constants import IS_PRODUCTION
from web.custom_instances import ensure_public_key_is_set
from web.controllers import (
    AuthController,
    CustomInstanceController,
    DebugController,
    GuildController,
    GuildSettingsImportController,
    StripeController,
    ErrorController,
    StatsController,
    GiftController,
    SuggestionController,
    OAuthController,
)
from web.discord_markdown import render as render_markdown
from web.controllers.api import APIAuthTokenController
from web.endpoints import (
    favicon,
    home,
    send_update,
    send_update_test,
    send_update_for_real,
    health,
)
from web.exception_handlers import (
    redirect_for_auth,
    RedirectForAuth,
    handle_500,
    handle_404,
    handle_403,
    handle_discord_being_unavailable,
)
from web.filters import format_datetime, precise_delta, safe_get_flashes
from web.middleware import EnsureAuth, EnsureAdmin
from web.tables import (
    APIToken,
    Users,
)
from web.util.flash import inject_alerts

load_dotenv()


@asgi("/admin/", is_mount=True, copy_scope=True)
async def admin(scope: "Scope", receive: "Receive", send: "Send") -> None:
    request = Request(scope, receive, send)
    user: Users | None = await EnsureAuth.get_user_from_connection(
        request, possible_redirect="/admin/"
    )
    if not user or user and not user.admin:
        await AuthController.logout_current_user(request)
        raise RedirectForAuth("/admin/")

    await configure_piccolo_admin()(scope, receive, send)


async def ensure_custom_instances_can_be_sold() -> None:
    if "PYTEST_CURRENT_TEST" not in os.environ and constants.SERVICE_ROLE == "dashboard":
        # Only the dashboard saves customers' details, so SAQ can run without it
        ensure_public_key_is_set()


async def configure_rest_client_start():
    if "PYTEST_CURRENT_TEST" not in os.environ:
        await constants.DISCORD_REST_CLIENT.start()


async def configure_rest_client_close():
    if "PYTEST_CURRENT_TEST" not in os.environ:
        await constants.DISCORD_REST_CLIENT.close()


async def open_database_connection_pool():
    # Under pytest-xdist every worker runs its own app, and asyncpg pools hold
    # 10 connections by default: keep test pools small so a parallel run stays
    # under Postgres' connection limit (100 by default).
    pool_size = (
        {"min_size": 1, "max_size": 2} if "PYTEST_CURRENT_TEST" in os.environ else {}
    )
    try:
        engine = engine_finder()
        await engine.start_connection_pool(**pool_size)
    except Exception:
        print("Unable to connect to the database")


async def close_database_connection_pool():
    try:
        engine = engine_finder()
        await engine.close_connection_pool()
    except Exception:
        print("Unable to connect to the database")


async def before_request(request: Request) -> dict[str, str] | None:
    # Name the span after the route, not the URL, so IDs don't each get their own name in otel
    if path := request.scope.get("path_template"):
        trace.get_current_span().update_name(f"{request.method} {path}")

    await inject_alerts_on_ui_view(request)
    await inject_user_into_trace(request)
    return None


async def inject_user_into_trace(
    request: Request[Users, APIToken | None, State],
) -> None:
    if "user" not in request.scope or ("user" in request.scope and not request.user):
        # No user on request
        return None

    current_span = trace.get_current_span()
    if not current_span:
        return None

    current_span.set_attribute("user.id", request.user.id)

    if "auth" in request.scope and isinstance(request.scope["auth"], APIToken):
        current_span.set_attribute("user.api_token.id", request.auth.id)  # type: ignore

    return None


async def inject_alerts_on_ui_view(request: Request) -> dict[str, str] | None:
    if "user" not in request.scope:
        # Try to ensure we always have a user present
        # even if the route doesn't explicitly want one
        if (
            "X-API-KEY" in request.headers
            and hasattr(request, "route_handler")
            and "is_api_route" in request.route_handler.opt
            and request.route_handler.opt["is_api_route"] is True
        ):
            raw_token = request.headers["X-API-KEY"]
            if await APIToken.validate_token_is_valid(raw_token):
                api_token = await APIToken.get_instance_from_token(raw_token)
                request.scope["user"] = api_token.user
                request.scope["auth"] = api_token

        else:
            user = await EnsureAuth.get_user_from_connection(
                request, fail_on_not_set=False
            )
            request.scope["user"] = user

    if "user" in request.scope and request.scope["user"] is not None:
        # We have an authed user
        if "auth" in request.scope and isinstance(request.scope["auth"], APIToken):
            # It's an API client, no point in showing alerts
            pass
        else:
            await inject_alerts(request, request.scope["user"])

    return None


from litestar_saq.controllers import build_controller as bc


def hook_build_controller(*args, **kwargs):
    result = bc(*args, **kwargs)
    result.middleware = [EnsureAdmin]
    return result


litestar_saq.controllers.build_controller = hook_build_controller

saq = SAQPlugin(
    config=SAQConfig(
        use_server_lifespan=True,
        enable_otel=True,
        web_enabled=True,
        queue_configs=[
            QueueConfig(
                name="shared",
                dsn=os.environ.get("REDIS_URL"),
                concurrency=10,
                startup=saq_worker.startup,
                shutdown=saq_worker.shutdown,
                before_process=saq_worker.before_process,
                after_process=saq_worker.after_process,
                tasks=[
                    saq_worker.tick,
                    saq_worker.log_current_api_tokens,
                    saq_worker.log_current_valid_sessions,
                    suggestions_worker.queue_suggestion_edit,
                    suggestions_worker.edit_suggestion_message,
                    suggestions_worker.populate_sid_autocomplete,
                    suggestions_worker.queue_sticky_button_edit,
                    suggestions_worker.sticky_button_edit,
                    suggestions_worker.test_message_send,
                    update_channel_worker.send_out_updates,
                    suggestions_user_notifications_worker.suggestion_resolved_notifications,
                    suggestions_user_notifications_worker.notify_users_of_new_suggestion,
                    suggestions_user_notifications_worker.notify_voters_of_suggestion_resolution,
                    suggestions_user_notifications_worker.queued_suggestion_resolved_notifications,
                    error_propagation_worker.notify_guild_of_missing_suggestion_permissions,
                    aggregate_command_invokes_worker.compute_aggregate_command_invokes,
                    custom_instances_worker.check_custom_instance_health,
                ],
                # https://crontab.guru
                scheduled_tasks=[
                    # run every 30 seconds
                    # CronJob(tick, cron="* * * * * */30"),
                    # Once per day, at the top of the day
                    CronJob(
                        saq_worker.tick,
                        cron="0 0 * * */1",
                        timeout=saq_worker.SAQ_TIMEOUT,
                        retries=1,
                    ),
                    CronJob(
                        aggregate_command_invokes_worker.compute_aggregate_command_invokes,
                        cron="0 0 * * */1",
                        timeout=saq_worker.SAQ_TIMEOUT,
                        retries=1,
                    ),
                    # CronJob(
                    #     saq_worker.log_current_valid_sessions,
                    #     cron="*/5 * * * *",
                    #     timeout=saq_worker.SAQ_TIMEOUT,
                    #     retries=1,
                    # ),
                    # CronJob(
                    #     saq_worker.log_current_api_tokens,
                    #     cron="*/5 * * * *",
                    #     timeout=saq_worker.SAQ_TIMEOUT,
                    #     retries=1,
                    # ),
                    CronJob(
                        suggestions_worker.populate_sid_autocomplete,
                        cron="0 */6 * * *",  # Every six hours
                        timeout=saq_worker.SAQ_TIMEOUT,
                        retries=1,
                    ),
                    CronJob(
                        custom_instances_worker.check_custom_instance_health,
                        cron="*/5 * * * *",  # Every five minutes
                        timeout=saq_worker.SAQ_TIMEOUT,
                        retries=1,
                    ),
                ],
            )
        ],
    )
)

logging_config = None
if constants.IS_PRODUCTION:
    constants.configure_otel(constants.DASHBOARD_SERVICE_NAME)

elif constants.ENFORCE_OTEL:
    constants.configure_otel(constants.DASHBOARD_SERVICE_NAME)

else:
    # Just print logs locally during dev
    logging_config = Empty

open_telemetry_config = OpenTelemetryConfig()
cors_config = CORSConfig(
    allow_origins=[],
    allow_headers=[],
    allow_methods=[],
    allow_credentials=False,
)
# Litestar searches for these anywhere in the path, so each is one regex that
# starts at the path's beginning and ends at a segment boundary. Unanchored,
# "/api" would also match /guilds/1/suggestions/api12-x/resolve (suggestion ids
# are random letters and digits) and skip CSRF there.
CSRF_EXCLUDE = (
    r"^/(?:"
    r"admin(?:/|$)"  # Piccolo admin handles its own
    r"|auth(?:/|$)"  # Piccolo auth handles its own
    r"|stripe/webhook/?$"  # We check the webhook secret
    r"|api(?:/|$)"  # It's managed via tokens, not cookies, so is fine
    r")"
)
RATE_LIMIT_EXCLUDE = r"^/(?:docs|admin|api)(?:/|$)|^/stripe/webhook/?$"

csrf_config = CSRFConfig(
    secret=constants.CSRF_TOKEN,
    # Aptly named so it doesnt clash
    # with piccolo 'csrftoken' cookies
    cookie_name="csrf_token",
    cookie_secure=constants.IS_PRODUCTION,
    cookie_httponly=constants.IS_PRODUCTION,
    exclude=CSRF_EXCLUDE,
)
# noinspection PyTypeChecker
rate_limit_config = RateLimitConfig(
    rate_limit=("second", 10),
    exclude=RATE_LIMIT_EXCLUDE,
)

ENVIRONMENT = jinja2.Environment(
    loader=jinja2.FileSystemLoader(
        searchpath=[
            os.path.join(os.path.dirname(__file__), "web", "templates"),
        ]
    ),
    autoescape=True,
)

ENVIRONMENT.filters["quote_plus"] = lambda u: quote_plus(u)
ENVIRONMENT.filters["fmt"] = format_datetime
ENVIRONMENT.filters["precise_delta"] = precise_delta
ENVIRONMENT.filters["intcomma"] = humanize.intcomma
ENVIRONMENT.filters["markdown"] = render_markdown


def register_template_callables(engine: JinjaTemplateEngine) -> None:
    engine.register_template_callable(
        key="safe_get_flashes",
        template_callable=safe_get_flashes,
    )


template_config = TemplateConfig(
    directory="web/templates",
    engine=JinjaTemplateEngine.from_environment(ENVIRONMENT),
    engine_callback=register_template_callables,
)
flash_plugin = FlashPlugin(
    config=FlashConfig(template_config=template_config),
)
session_config = CookieBackendConfig(secret=constants.SESSION_KEY)
exception_handlers: dict[Any, Any] = {
    RedirectForAuth: redirect_for_auth,
    NotFoundException: handle_404,
    PermissionDeniedException: handle_403,
    GetProfileError: handle_discord_being_unavailable,
}
if IS_PRODUCTION:
    exception_handlers[HTTP_500_INTERNAL_SERVER_ERROR] = handle_500

routes = [
    admin,
    health,
    home,
    favicon,
    send_update,
    send_update_test,
    send_update_for_real,
    AuthController,
    APIAuthTokenController,
    OAuthController,
    GuildController,
    StripeController,
    CustomInstanceController,
    ErrorController,
    StatsController,
    SuggestionController,
]
if (not IS_CUSTOM_BOT and constants.IS_PRODUCTION) or not constants.IS_PRODUCTION:
    routes.append(GiftController)  # ty:ignore[invalid-argument-type]

if IS_CUSTOM_BOT or not constants.IS_PRODUCTION:
    routes.append(GuildSettingsImportController)  # ty:ignore[invalid-argument-type]

if not constants.IS_PRODUCTION:
    routes.append(DebugController)  # ty:ignore[invalid-argument-type]

middleware = [
    rate_limit_config.middleware,
    session_config.middleware,
]
if constants.TRUSTED_PROXIES:
    middleware.append(ProxyHeadersMiddleware)

app = Litestar(
    route_handlers=routes,
    template_config=template_config,
    static_files_config=[
        StaticFilesConfig(directories=["web/static"], path="/static/"),
    ],
    on_startup=[
        open_database_connection_pool,
        configure_rest_client_start,
        ensure_custom_instances_can_be_sold,
    ],
    on_shutdown=[close_database_connection_pool, configure_rest_client_close],
    debug=not IS_PRODUCTION,
    openapi_config=OpenAPIConfig(
        title=constants.SITE_NAME.rstrip() + " API",
        version="0.0.0",
        render_plugins=[
            ScalarRenderPlugin(
                options={
                    "hideClientButton": True,
                    "showSidebar": True,
                    "showToolbar": "never",
                    "operationTitleSource": "summary",
                    "theme": "default",
                    "persistAuth": False,
                    "telemetry": False,
                    "layout": "modern",
                    "isEditable": False,
                    "isLoading": False,
                    "hideModels": False,
                    "documentDownloadType": "both",
                    "hideTestRequestButton": False,
                    "hideSearch": False,
                    "showOperationId": False,
                    "hideDarkModeToggle": False,
                    "withDefaultFonts": True,
                    "defaultOpenAllTags": False,
                    "expandAllModelSections": False,
                    "expandAllResponses": False,
                    "orderSchemaPropertiesBy": "alpha",
                    "orderRequiredPropertiesFirst": True,
                    "_integration": "html",
                    "default": False,
                }
            )
        ],
        path="/docs",
        components=Components(
            security_schemes={
                "session": SecurityScheme(
                    type="apiKey",
                    name="id",
                    security_scheme_in="cookie",
                    description="Session based authentication.",
                ),
                "adminSession": SecurityScheme(
                    type="apiKey",
                    name="id",
                    security_scheme_in="cookie",
                    description="An Admin users session.",
                ),
                "apiKey": SecurityScheme(
                    type="apiKey",
                    name="X-API-KEY",
                    security_scheme_in="header",
                    description="A valid API token.",
                ),
            }
        ),
    ),
    cors_config=cors_config,
    csrf_config=csrf_config,
    logging_config=logging_config,
    middleware=middleware,
    plugins=[flash_plugin, OpenTelemetryPlugin(open_telemetry_config), saq],
    response_headers=[
        ResponseHeader(
            name="x-frame-options",
            value="SAMEORIGIN",
            description="Security header",
        ),
        ResponseHeader(
            name="x-content-type-options",
            value="nosniff",
            description="Security header",
        ),
        ResponseHeader(
            name="referrer-policy",
            value="strict-origin",
            description="Security header",
        ),
        ResponseHeader(
            name="permissions-policy",
            value="microphone=(); geolocation=(); fullscreen=();",
            description="Security header",
        ),
        ResponseHeader(
            name="content-security-policy",
            value="default-src 'none'; frame-ancestors 'none'; object-src 'none';"
            " base-uri 'none'; script-src 'nonce-{}' 'strict-dynamic'; style-src "
            "'nonce-{}' 'strict-dynamic'; require-trusted-types-for 'script'",
            description="Security header",
            documentation_only=True,
        ),
    ],
    exception_handlers=exception_handlers,
    before_request=before_request,
)
