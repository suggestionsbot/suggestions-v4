"""Configuring, checking and announcing custom instances."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

import asyncpg
import hikari
import httpx
import orjson
from nacl.public import PublicKey, SealedBox
from redis.exceptions import RedisError

from bot.constants import IS_CUSTOM_BOT, LOCALISATIONS, VERSION
from bot.utils.users import fetch_user_dm_channel_id
from shared.utils import configs, ntfy
from shared.utils.versions import VERSION_REGEX, parse_version
from web import constants
from web.tables import CustomInstances, OAuthEntry

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

HEALTH_SERVICES: Final = ("postgres", "redis", "saq", "bot")


@dataclass(frozen=True)
class InstanceHealth:
    # The HEALTH_SERVICES which are down
    problems: list[str] = field(default_factory=list)
    # Why we couldn't ask, in which case we know nothing else
    unreachable_reason: str | None = None
    # None if it couldn't tell us, or is from before /health gave one
    version: str | None = None
    # Up, but from before /health existed, so it can't say how each part is
    predates_health: bool = False
    # False for the first few failures, as it's most likely just restarting
    is_ongoing: bool = False

    @property
    def is_healthy(self) -> bool:
        return not self.problems and self.unreachable_reason is None

    @property
    def is_offline(self) -> bool:
        """True when people can't use it, rather than only part of it being down."""
        return self.unreachable_reason is not None or "bot" in self.problems

    @property
    def is_outdated(self) -> bool:
        """True if it needs updating to match the main bot."""
        if self.unreachable_reason is not None:
            return False

        return self.version is None or parse_version(self.version) < parse_version(
            VERSION
        )

    def describe_problems(self) -> str:
        if self.unreachable_reason is not None:
            return f"can't reach /health, {self.unreachable_reason}"

        return f"{', '.join(self.problems)} down"


RESERVED_SUBDOMAINS: Final = frozenset(
    {
        "account",
        "accounts",
        "admin",
        "api",
        "app",
        "assets",
        "auth",
        "autodiscover",
        "billing",
        "blog",
        "bot",
        "cdn",
        "checkout",
        "dashboard",
        "dev",
        "discord",
        "docs",
        "ftp",
        "gateway",
        "health",
        "help",
        "imap",
        "invite",
        "login",
        "mail",
        "media",
        "ns",
        "oauth",
        "official",
        "pay",
        "payment",
        "payments",
        "portal",
        "premium",
        "root",
        "secure",
        "security",
        "signin",
        "smtp",
        "staff",
        "staging",
        "static",
        "status",
        "stripe",
        "suggestion",
        "suggestions",
        "suggestionsbot",
        "support",
        "test",
        "verify",
        "webhook",
        "webmail",
        "www",
    }
)
BRAND_WORDS: Final = ("suggestions", "suggestion", "dashboard", "discord")
# Say nothing about whose dashboard it is, unlike acme-suggestions
FILLER_WORDS: Final = ("my", "our", "the", "your", "web")
# Others are too close to ordinary words, such as "discord" and "discard"
TYPO_CHECKED_SUBDOMAINS: Final = (
    "dashboard",
    "suggestion",
    "suggestions",
    "suggestionsbot",
)
SUBDOMAIN_REGEX: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])")
BOT_TOKEN_REGEX: Final = re.compile(r"[\w-]{18,}\.[\w-]{5,}\.[\w-]{20,}", re.ASCII)
CLIENT_ID_REGEX: Final = re.compile(r"[0-9]{17,20}")
CLIENT_SECRET_REGEX: Final = re.compile(r"(?![0-9]+$)[\w-]{20,50}", re.ASCII)
LOOKALIKES: Final = str.maketrans("0134578", "oleastb")

# The job runs every five minutes, so this outlives a slow or missed run
HEALTH_CACHE_TIME: Final = timedelta(minutes=15)
FAILURES_BEFORE_ALERT: Final = 3
FAILURE_MEMORY: Final = timedelta(hours=1)


class InvalidValueError(ValueError):
    """A value we can't accept. The message is shown to the user."""


def normalise_lookalikes(value: str) -> str:
    """Reduce a name to what it looks like, so d0cs and do-cs both match docs."""
    value = value.replace("-", "").translate(LOOKALIKES)
    return value.replace("rn", "m").replace("vv", "w").replace("i", "l")


def is_one_typo_away(value: str, target: str) -> bool:
    """True if one added, missing, wrong or swapped letter separates the two."""
    if abs(len(value) - len(target)) > 1:
        return False

    start = 0
    while start < min(len(value), len(target)) and value[start] == target[start]:
        start += 1

    value, target = value[start:], target[start:]
    return (
        value[1:] == target[1:]
        or value[1:] == target
        or value == target[1:]
        or (value[:2] == target[:2][::-1] and value[2:] == target[2:])
    )


OUR_WORDS_REGEX: Final = re.compile(
    "(?:"
    + "|".join(
        sorted(
            {normalise_lookalikes(word) for word in (*RESERVED_SUBDOMAINS, *FILLER_WORDS)}
        )
    )
    + ")+"
)


def is_only_our_words(name: str) -> bool:
    """True for the likes of suggestionsbot and my-dashboard, once normalised."""
    return any(normalise_lookalikes(word) in name for word in BRAND_WORDS) and bool(
        OUR_WORDS_REGEX.fullmatch(name)
    )


def is_reserved_subdomain(subdomain: str) -> bool:
    parts = subdomain.split("-")
    if len(parts) > 1 and all(is_reserved_subdomain(part) for part in parts):
        # Such as admin-login. A name of their own, like acme-support, is fine
        return True

    # docs2 and dashboard-1 are as misleading as the names themselves
    candidates = {
        normalise_lookalikes(subdomain),
        normalise_lookalikes(subdomain.rstrip("0123456789-")),
    }
    if any(is_only_our_words(candidate) for candidate in candidates):
        return True

    for reserved in RESERVED_SUBDOMAINS:
        target = normalise_lookalikes(reserved)
        if target in candidates:
            return True

        if reserved in TYPO_CHECKED_SUBDOMAINS and any(
            is_one_typo_away(candidate, target) for candidate in candidates
        ):
            return True

    return False


def validate_subdomain(value: str) -> str:
    if not SUBDOMAIN_REGEX.fullmatch(value) or "--" in value:
        msg = (
            "Use 3 to 32 lowercase letters, numbers and single hyphens, "
            "starting and ending with a letter or number."
        )
        raise InvalidValueError(msg)

    if is_reserved_subdomain(value):
        msg = "That address is reserved, or too close to one of ours."
        raise InvalidValueError(msg)

    return value


def get_public_key() -> PublicKey | None:
    """Fetch the key to encrypt with, or None if it's missing or malformed."""
    try:
        return PublicKey(bytes.fromhex(constants.CUSTOM_INSTANCE_PUBLIC_KEY or ""))

    except ValueError:
        logger.error("CUSTOM_INSTANCE_PUBLIC_KEY is missing or isn't a valid key")
        return None


def ensure_public_key_is_set() -> None:
    """Raise if customers couldn't save their details. Custom instances don't sell any."""
    if IS_CUSTOM_BOT or get_public_key() is not None:
        return

    msg = (
        "CUSTOM_INSTANCE_PUBLIC_KEY is missing or isn't a valid key. "
        "Make one with: uv run python custom_instance_secrets.py generate private.key"
    )
    raise RuntimeError(msg)


def encrypt(value: str) -> str:
    """Encrypt so only the holder of the private key, not this server, can read it."""
    public_key = get_public_key()
    if public_key is None:
        msg = "We can't store this at the moment. Please try again later."
        raise InvalidValueError(msg)

    return base64.b64encode(SealedBox(public_key).encrypt(value.encode())).decode()


async def fetch_bot_from_token(token: str) -> hikari.OwnUser:
    if not BOT_TOKEN_REGEX.fullmatch(token):
        msg = "That doesn't look like a bot token. Copy it from the Bot page."
        raise InvalidValueError(msg)

    try:
        async with constants.DISCORD_REST_CLIENT.acquire(
            token, hikari.TokenType.BOT
        ) as client:
            return await client.fetch_my_user()

    except hikari.UnauthorizedError as e:
        msg = "Discord didn't accept that token. Reset it on the Bot page and try again."
        raise InvalidValueError(msg) from e

    except hikari.HTTPError as e:
        logger.warning("Could not check a custom instance token with Discord")
        msg = "Discord didn't respond, so we couldn't check that token. Please try again."
        raise InvalidValueError(msg) from e


async def read_subdomain(instance: CustomInstances, value: str) -> dict[Any, Any]:
    value = value.lower()
    if value == instance.dashboard_subdomain:
        if instance.has_saved_subdomain:
            return {}

        return {CustomInstances.has_saved_subdomain: True}

    validate_subdomain(value)
    # An address given up since is still taken until whatever runs there has moved
    already_used = (
        await CustomInstances.exists()
        .where(CustomInstances.id != instance.id)
        .where(
            (CustomInstances.dashboard_subdomain == value)
            | (CustomInstances.deployed_subdomain == value)
        )
    )
    if already_used:
        msg = "That address is already taken."
        raise InvalidValueError(msg)

    return {
        CustomInstances.dashboard_subdomain: value,
        CustomInstances.has_saved_subdomain: True,
    }


async def read_bot_token(instance: CustomInstances, value: str) -> dict[Any, Any]:
    bot = await fetch_bot_from_token(value)
    already_used = (
        await CustomInstances.exists()
        .where(CustomInstances.bot_id == int(bot.id))
        .where(CustomInstances.id != instance.id)
        .where(CustomInstances.ended_at.is_null())
    )
    if already_used:
        msg = "That bot is already used by another custom instance."
        raise InvalidValueError(msg)

    return {
        CustomInstances.bot_token: encrypt(value),
        CustomInstances.bot_id: int(bot.id),
        CustomInstances.bot_name: bot.username,
    }


async def read_client_id(_: CustomInstances, value: str) -> dict[Any, Any]:
    if not CLIENT_ID_REGEX.fullmatch(value):
        msg = "The client ID is a long number, found on the OAuth2 page."
        raise InvalidValueError(msg)

    return {CustomInstances.oauth_client_id: encrypt(value)}


async def read_client_secret(_: CustomInstances, value: str) -> dict[Any, Any]:
    if not CLIENT_SECRET_REGEX.fullmatch(value):
        msg = "That doesn't look like a client secret. Copy it from the OAuth2 page."
        raise InvalidValueError(msg)

    return {CustomInstances.oauth_client_secret: encrypt(value)}


FIELD_READERS: Final = {
    "dashboard_subdomain": read_subdomain,
    "bot_token": read_bot_token,
    "oauth_client_id": read_client_id,
    "oauth_client_secret": read_client_secret,
}


async def save_configuration(
    instance: CustomInstances, form: Mapping[str, Any]
) -> tuple[bool, dict[str, str]]:
    """Save every valid value given. Returns if anything saved, and errors by field.

    Blank fields keep whatever is already stored.
    """
    changes: dict[Any, Any] = {}
    errors: dict[str, str] = {}
    for name, reader in FIELD_READERS.items():
        value = str(form.get(name) or "").strip()
        if not value:
            continue

        try:
            changes.update(await reader(instance, value))

        except InvalidValueError as e:
            errors[name] = str(e)

    if CustomInstances.bot_id in changes and CustomInstances.oauth_client_id in changes:
        client_id = str(form["oauth_client_id"]).strip()
        if client_id != str(changes[CustomInstances.bot_id]):
            errors["oauth_client_id"] = "That's for a different application to your bot."
            del changes[CustomInstances.oauth_client_id]

    if not changes:
        return False, errors

    try:
        saved = await update_unsubmitted(instance, changes)

    except asyncpg.UniqueViolationError:
        # Someone else took the address since we checked
        errors["dashboard_subdomain"] = "That address is already taken."
        changes.pop(CustomInstances.dashboard_subdomain, None)
        changes.pop(CustomInstances.has_saved_subdomain, None)
        saved = bool(changes) and await update_unsubmitted(instance, changes)

    return saved, errors


async def update_unsubmitted(instance: CustomInstances, changes: dict[Any, Any]) -> bool:
    """Update the row unless it was submitted, say in another tab, in the meantime."""
    updated = (
        await CustomInstances.update(changes)
        .where(CustomInstances.id == instance.id)
        .where(CustomInstances.submitted_at.is_null())
        .where(CustomInstances.ended_at.is_null())
        .returning(CustomInstances.id)
    )
    return bool(updated)


async def fetch_health(url: str) -> InstanceHealth:
    """Ask an instance's own /health how it is doing."""
    try:
        # Its checks can take two seconds themselves
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{url}/health")
            if resp.status_code == 404:  # noqa: PLR2004
                home = await client.get(f"{url}/")
                if home.status_code == 200:  # noqa: PLR2004
                    return InstanceHealth(predates_health=True)

    except httpx.TimeoutException:
        return InstanceHealth(unreachable_reason="it didn't answer in time")

    except httpx.HTTPError as e:
        return InstanceHealth(unreachable_reason=e.__class__.__name__)

    try:
        # Not the status code, as a parked page would also answer with a 200
        data = resp.json()
        problems = [name for name in HEALTH_SERVICES if data[name] != "ok"]

    except (ValueError, KeyError, TypeError):
        # Something else answered, such as Cloudflare
        return InstanceHealth(
            unreachable_reason=f"got HTTP {resp.status_code} from something else"
        )

    version = str(data.get("version"))
    return InstanceHealth(
        problems, version=version if VERSION_REGEX.fullmatch(version) else None
    )


async def check(url: str) -> InstanceHealth:
    """Check an address now, caching the result for pages to show."""
    health = await fetch_health(url)
    try:
        await constants.REDIS_CLIENT.set(
            f"custom_instances:health:{url}",
            orjson.dumps(asdict(health)),
            ex=int(HEALTH_CACHE_TIME.total_seconds()),
        )

    except RedisError:
        logger.exception("Could not cache a custom instance's health")

    return health


async def get_cached_health(
    instances: list[CustomInstances],
) -> dict[int, InstanceHealth | None]:
    """What the SAQ job last found for each running instance, by instance id.

    None if it hasn't checked lately. Instances which aren't running are left out.
    """
    running = [i for i in instances if i.is_running]
    if not running:
        return {}

    try:
        cached = await constants.REDIS_CLIENT.mget(
            [f"custom_instances:health:{i.running_url}" for i in running]
        )
        failures = await constants.REDIS_CLIENT.mget(
            [f"custom_instances:failures:{i.id}" for i in running]
        )

    except RedisError:
        logger.exception("Could not read custom instances' cached health")
        return dict.fromkeys((i.id for i in running), None)

    health: dict[int, InstanceHealth | None] = {}
    for instance, data, failed in zip(running, cached, failures, strict=True):
        health[instance.id] = data and replace(
            InstanceHealth(**orjson.loads(data)),
            is_ongoing=int(failed or 0) >= FAILURES_BEFORE_ALERT,
        )

    return health


async def forget_failures(instance: CustomInstances) -> None:
    """Start afresh, as any failures were from whatever was running before."""
    try:
        await constants.REDIS_CLIENT.delete(f"custom_instances:failures:{instance.id}")

    except RedisError:
        logger.exception("Could not clear a custom instance's failures")


async def check_and_alert(instance: CustomInstances) -> None:
    """Check a running one, telling Ethan once if it fails a few times in a row."""
    running_url = instance.running_url
    assert running_url is not None
    health = await check(running_url)
    key = f"custom_instances:failures:{instance.id}"
    if health.is_healthy:
        await constants.REDIS_CLIENT.delete(key)
        return

    failures = await constants.REDIS_CLIENT.incr(key)
    await constants.REDIS_CLIENT.expire(key, int(FAILURE_MEMORY.total_seconds()))
    if failures == FAILURES_BEFORE_ALERT:
        await ntfy.notify_ethan_of_something(
            title="Custom Instance Down",
            message=f"{instance.display_name} ({instance.deployed_subdomain}) "
            f"has failed {failures} health checks in a row.\n\n"
            f"Problem: {health.describe_problems()}",
            priority=4,
            tags="rotating_light",
            buttons={
                "Open dashboard": running_url,
                "Manage": instance.admin_url,
            },
        )


async def dm_owner_about_deployment(instance: CustomInstances) -> bool:
    """Tell the owner their instance is ready. Returns False if they weren't told."""
    oauth_entry = await OAuthEntry.objects().get(OAuthEntry.user == instance.user)
    if oauth_entry is None:
        return False

    # Sent even if they turned DMs off, as it's about something they bought
    user_config = await configs.ensure_user_config(oauth_entry.oauth_id)
    content = LOCALISATIONS.get_localized_string(
        "web.custom_instances.responses.deployed",
        user_config.primary_language,
        extras={
            "BOT_NAME": instance.bot_name,
            "INSTANCE_URL": instance.dashboard_url,
            "INVITE_URL": instance.invite_url,
        },
    )
    try:
        async with constants.DISCORD_REST_CLIENT.acquire(
            constants.BOT_TOKEN, hikari.TokenType.BOT
        ) as client:
            dm_channel = await fetch_user_dm_channel_id(user_config, rest=client)
            await client.create_message(dm_channel, content)

    except hikari.HTTPError:
        logger.warning(
            "Could not DM a user about their custom instance",
            extra={"custom_instance.id": instance.id},
        )
        return False

    return True
