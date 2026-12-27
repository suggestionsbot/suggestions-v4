# ruff: noqa: ANN001, ANN002
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

import asyncio
import contextlib
import datetime
import os
from collections.abc import Sequence, AsyncIterator
from pathlib import Path
from typing import TypeVar, Any, Self, cast
from unittest import mock
from unittest.mock import AsyncMock, Mock

import asyncpg
import fakeredis
import hikari
import httpx
import lightbulb
import orjson
import pytest
import redis.asyncio as aioredis
from litestar import Litestar
from litestar.testing import AsyncTestClient
from piccolo.apps.tester.commands.run import set_env_var, refresh_db
from piccolo.conf.apps import Finder
from piccolo.table import create_db_tables, drop_db_tables
from piccolo.testing import ModelBuilder
from piccolo.utils.sync import run_sync

from bot.localisation import Localisation
from shared.saq.worker import SAQ_QUEUE
from web import constants as w_constants
from web.controllers import AuthController, oauth_controller
from web.tables import APIToken, Users, OAuthEntry, GuildTokens, UserTokens
from web.util.table_mixins import utc_now

T = TypeVar("T")


def pytest_configure(config) -> None:  # noqa: ARG001
    """Create this xdist worker's database, see piccolo_conf_test.py."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker is not None:
        asyncio.run(_create_database(f"tests_{worker}"))


async def _create_database(name: str) -> None:
    # Connect to the shared "tests" database to issue CREATE DATABASE. Not via
    # piccolo_conf_test: constructing its engine checks the server version,
    # which warns that this worker's database doesn't exist yet.
    conn = await asyncpg.connect(
        database="tests",
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    try:
        # Workers starting together can trip over each other copying template1.
        for attempt in range(10):
            try:
                await conn.execute(f'CREATE DATABASE "{name}"')
            except asyncpg.DuplicateDatabaseError:
                return
            except asyncpg.ObjectInUseError:
                await asyncio.sleep(0.2 * (attempt + 1))
            else:
                return
        msg = f"Could not create test database {name}"
        raise RuntimeError(msg)
    finally:
        await conn.close()


@pytest.fixture(autouse=True)
def change_test_dir(request, monkeypatch):
    """Ensure all tests run from the base project directory"""
    base_dir = Path(request.fspath).parent.parent
    if base_dir.name == "tests":
        # Handle double nested
        base_dir = base_dir.parent

    monkeypatch.chdir(base_dir)


@pytest.fixture(autouse=True)
def discord_rest(monkeypatch) -> AsyncMock:
    """No test talks to Discord: the bot's REST client hands out this mock.

    Every hikari REST call made through ``DISCORD_REST_CLIENT.acquire(...)``, by the
    web app or the SAQ jobs, gets an AsyncMock. The spec keeps calls to methods the
    real client doesn't have an error. Tests that care set return values on it.
    """
    rest = AsyncMock(spec=hikari.api.RESTClient)

    @contextlib.asynccontextmanager
    async def acquire(*_args: object, **_kwargs: object) -> AsyncIterator[AsyncMock]:
        yield rest

    for client in ("DISCORD_REST_CLIENT", "DISCORD_EDIT_REST_CLIENT"):
        monkeypatch.setattr(
            w_constants,
            client,
            Mock(acquire=acquire, start=AsyncMock(), close=AsyncMock()),
        )

    return rest


@pytest.fixture(scope="function", autouse=True)
async def configure_testing(monkeypatch):
    # Due to the complexity of tables,
    #   tests can only run with a postgres db present
    monkeypatch.setattr("shared.utils.ntfy.notify_ethan_of_something", AsyncMock())

    # Setup DB per test
    with set_env_var(var_name="PICCOLO_CONF", temp_value="piccolo_conf_test"):
        refresh_db()
        tables = Finder().get_table_classes()
        # Ensure DB is cleared from any prior hanging tests
        await drop_db_tables(*tables)

        # Set up DB
        await create_db_tables(*tables)
        # `create_db_tables` builds from the table classes, so constraints only
        # added by raw migrations are missing. Mirror them here, otherwise any
        # `on_conflict` relying on them blows up.
        # See shared/piccolo_migrations/shared_2026_06_14t15_10_03_742933.py
        from shared.tables import SuggestionVotes

        await SuggestionVotes.raw(
            "alter table suggestion_votes "
            "add constraint unique_votes UNIQUE (user_id, suggestion)"
        )


@pytest.fixture
def context() -> lightbulb.Context:
    client: lightbulb.Client = mock.AsyncMock()
    ctx: lightbulb.Context = mock.AsyncMock(spec=lightbulb.Context, client=client)
    ctx.interaction.locale = "en-GB"
    return ctx


@pytest.fixture(scope="module")
def localisation(request) -> Localisation:
    base_dir = Path(request.fspath).parent
    if base_dir.name != "tests":
        base_dir = base_dir.parent
    if base_dir.name != "tests":
        base_dir = base_dir.parent
    return Localisation(base_dir / "../bot")


class CustomFakedRedis:
    """Because Async FakeRedis played SO badly."""

    def __init__(self):
        self._redis_client = fakeredis.FakeRedis()

    async def setex(self, name, time, value):
        return self._redis_client.setex(name, time, value)

    async def get(self, name):
        return self._redis_client.get(name)

    async def mget(self, keys, *args):
        return self._redis_client.mget(keys, *args)

    async def getdel(self, name):
        return self._redis_client.getdel(name)

    async def set(self, name, value, ex=None, nx=False):
        return self._redis_client.set(name, value, ex=ex, nx=nx)

    async def delete(self, *names):
        return self._redis_client.delete(*names)

    async def exists(self, *names):
        return self._redis_client.exists(*names)

    async def incr(self, name, amount=1):
        return self._redis_client.incr(name, amount)

    async def expire(self, name, time):
        return self._redis_client.expire(name, time)

    async def flushdb(self, asynchronous: bool = False):
        return self._redis_client.flushdb(asynchronous=asynchronous)


@pytest.fixture(scope="function")
async def redis_client(monkeypatch) -> aioredis.Redis:
    redis_client = CustomFakedRedis()
    await redis_client.flushdb()
    monkeypatch.setattr(w_constants, "REDIS_CLIENT", redis_client)
    return cast("aioredis.Redis", cast("object", redis_client))


@pytest.fixture(scope="function")
def patch_saq(monkeypatch, redis_client) -> AsyncMock:  # noqa: ARG001
    saq_enqueue = AsyncMock()
    monkeypatch.setattr(SAQ_QUEUE, "enqueue", saq_enqueue)
    return saq_enqueue


class AsyncContextManagerMock:
    """Mock for async context managers with nested mocking capabilities."""

    # https://dzone.com/articles/mastering-async-context-manager-mocking-in-python

    def __init__(self, mock):
        """Initialize with a mock that will be returned from __aenter__."""
        self.mock = mock

    async def __aenter__(self):
        """Enter async context manager."""
        return self.mock

    async def __aexit__(self, exc_type, exc, tb):
        """Exit async context manager."""

    def request(self, *args, **kwargs):
        """Return mock to support chaining."""
        return self.mock


@pytest.fixture(scope="function")
def patch_discord_get(monkeypatch, redis_client) -> AsyncMock:
    client = AsyncMock(spec=httpx.AsyncClient)
    get_httpx_client_mock = AsyncContextManagerMock(client)
    monkeypatch.setattr(
        oauth_controller.DISCORD_OAUTH,
        "get_httpx_client",
        lambda: get_httpx_client_mock,
    )
    # client.get = BaseWhen._patched_discord_get
    return client


@pytest.fixture(scope="function")
async def test_client() -> AsyncIterator[AsyncTestClient[Litestar]]:
    from app import app, rate_limit_config, session_config

    # Every test shares this app, and so its rate limit (10 requests a second):
    # start each test with none of it used, as a fresh client would.
    await rate_limit_config.get_store_from_app(app).delete_all()
    async with AsyncTestClient(app=app, session_config=session_config) as client:
        yield client


async def prepare_command(
    cls: type[T],
    localisations: Localisation,
    options: Sequence[hikari.CommandInteractionOption] = None,
) -> (T, lightbulb.Context):
    await cls.as_command_builder(hikari.Locale.EN_GB, localisations.lightbulb_provider)
    client: lightbulb.Client = mock.AsyncMock()
    ctx: lightbulb.Context = mock.AsyncMock(spec=lightbulb.Context, client=client)
    ctx.interaction.locale = "en-GB"
    if options is not None:
        ctx.options = options

    cls_instance: T = cls()
    cls_instance._set_context(ctx)
    await cls_instance._resolve_options()

    return cls_instance, ctx


class GuildTokenT(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    subscription_id: str
    subscription_item_id: str
    used_for_guild: int | None = None
    user: Users
    expires_at: datetime.datetime = utc_now()


class UserTokenT(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    subscription_id: str
    subscription_item_id: str
    user_id: int
    user: Users
    expires_at: datetime.datetime = utc_now()


class BaseGiven:
    data: dict[str, Any] = {}

    def user(
        self,
        email: str,
        *,
        admin: bool = False,
        superuser: bool = False,
        active: bool = True,
    ) -> Self:
        if not Users.objects().get(Users.email == email).run_sync():
            self.data["user"] = run_sync(
                ModelBuilder.build(
                    Users,
                    {
                        Users.username: email,
                        Users.email: email,
                        Users.admin: admin,
                        Users.active: active,
                        Users.superuser: superuser,
                    },
                )
            )
            run_sync(
                ModelBuilder.build(
                    OAuthEntry,
                    {
                        OAuthEntry.user: self.data["user"],
                        OAuthEntry.provider: "discord",
                        OAuthEntry.last_login: None,
                        OAuthEntry.access_token_raw: w_constants.ENCRYPTION_PROVIDER.encrypt(
                            "fake-access-token"
                        ),
                        OAuthEntry.refresh_token_raw: w_constants.ENCRYPTION_PROVIDER.encrypt(
                            "fake-refresh-token"
                        ),
                        OAuthEntry.oauth_email: email,
                    },
                )
            )
        else:
            self.data["user"] = Users.objects().get(Users.email == email).run_sync()
        return self

    def x_guild_tokens_exist(self, *ids: GuildTokenT) -> Self:
        for gtt in ids:
            gt = GuildTokens(
                subscription_id=gtt.subscription_id,
                user=gtt.user,
                used_for_guild=gtt.used_for_guild,
                expires_at=gtt.expires_at,
                subscription_item_id=gtt.subscription_item_id,
            )
            gt.save().run_sync()
        return self

    def user_tokens_exist(self, *ids: UserTokenT) -> Self:
        for utt in ids:
            ut = UserTokens(
                subscription_id=utt.subscription_id,
                user=utt.user,
                user_id=utt.user_id,
                expires_at=utt.expires_at,
                subscription_item_id=utt.subscription_item_id,
            )
            ut.save().run_sync()
        return self

    @property
    def object(self) -> Users:
        return self.data["user"]

    @property
    def session_cookie(self) -> str:
        assert "user" in self.data, "Given must have called user first"
        return run_sync(AuthController.create_session_for_user(self.data["user"]))

    @property
    def api_token(self) -> APIToken:
        return run_sync(
            APIToken.create_api_token(
                self.data["user"],
                datetime.timedelta(hours=2),
                datetime.timedelta(days=1),
            )
        )

    def csrf_token(self, test_client: AsyncTestClient[Litestar]) -> str:
        resp = run_sync(test_client.get("/"))
        return resp.cookies["csrf_token"]


class BaseWhen:
    data: dict[str, Any] = {}

    def __init__(self):
        self.data = {}

    @property
    def db(self) -> Self:
        return self

    @property
    def user_discord_oauth(self) -> Self:
        return self

    def bot_is_in_guild(self, guild_id: int, redis: aioredis.Redis) -> Self:
        run_sync(redis.set(f"bot:guilds:is_in:{guild_id}", orjson.dumps(guild_id)))
        return self

    async def _patched_discord_get(self, url: str, **kwargs: Any) -> Mock:
        data = Mock()
        if url == "https://discord.com/api/v10/users/@me/guilds":
            data.status_code = 200
            data.json.return_value = self.data.get("users/@me/guilds", [])
            return data

        if url == "https://discord.com/api/users/@me":
            data.status_code = 200
            data.json.return_value = self.data["users/@me"]
            return data

        raise ValueError("Missing mocked route")

    def patches_discord_get_requests(self, client):
        client.get = self._patched_discord_get

    def has_profile(
        self,
        _id: int = 271612318947868673,
        *,
        username: str = "skelmis",
        global_name: str = "Skelmis",
        email: str = "testing@suggestions.gg",
    ) -> Self:
        self.data["users/@me"] = {
            "id": str(_id),
            "username": username,
            "avatar": "dfec0a7fbdd5028c7cb617ae738fb9cd",
            "discriminator": "0",
            "public_flags": 256,
            "flags": 256,
            "banner": None,
            "accent_color": 0,
            "global_name": global_name,
            "avatar_decoration_data": None,
            "collectibles": None,
            "display_name_styles": None,
            "banner_color": "#000000",
            "clan": None,
            "primary_guild": None,
            "mfa_enabled": True,
            "locale": "en-GB",
            "premium_type": 0,
            "email": email,
            "verified": True,
        }
        return self

    def contains_guild(
        self, guild_id: int, *, permissions: int = 1095564657024577
    ) -> Self:
        if "users/@me/guilds" not in self.data:
            self.data["users/@me/guilds"] = []

        # Stripped back to only the data we actually care about
        self.data["users/@me/guilds"].append(
            {
                "id": str(guild_id),
                "name": "10tons",
                "icon": "6fd4fd4e2825077ea5a62bfea88b4098",
                "banner": "48a0dca9a28cff6b3badc213b1329053",
                "owner": False,
                # Unsure on perms but it aint admin or manage server thats for sure
                "permissions": f"{permissions}",
            }
        )

        return self
