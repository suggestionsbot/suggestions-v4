import logging

import orjson
import hikari
from datetime import timedelta

from shared.utils.versions import parse_version

logger = logging.getLogger(__name__)


async def get_accurate_guild_count() -> int:
    """Returns a count of how many guilds are present.

    Notes
    -----
    While this doesn't block Redis, it takes
    awhile to return results. 15-45 seconds it seems.
    """
    from web.constants import REDIS_CLIENT

    total_guilds: int = 0
    async for _ in REDIS_CLIENT.scan_iter("bot:guilds:is_in:*", count=1000):
        total_guilds += 1

    return total_guilds


async def cache_guild_queue_info(guild: hikari.Guild | hikari.RESTGuild) -> dict:
    from web.constants import REDIS_CLIENT

    icon = guild.make_icon_url()
    if icon is not None:
        icon = icon.url

    data = {
        "name": guild.name,
        "icon": icon,
    }

    await REDIS_CLIENT.set(
        f"guild_queue:{guild.id}",
        orjson.dumps(data),
        ex=timedelta(minutes=15),
    )
    return data


async def get_guild_queue_info(guild_id: int) -> dict | None:
    from web.constants import REDIS_CLIENT

    data = await REDIS_CLIENT.get(f"guild_queue:{guild_id}")
    return orjson.loads(data) if data else None


async def set_cached_interaction_id(link_id: str, interaction_id: int) -> None:
    from web.constants import REDIS_CLIENT

    await REDIS_CLIENT.set(
        f"interaction_id:{link_id}",
        interaction_id,
        ex=timedelta(minutes=20),
    )


async def get_cached_interaction_id(link_id: str) -> int | None:
    from web.constants import REDIS_CLIENT

    data = await REDIS_CLIENT.get(f"interaction_id:{link_id}")
    return int(data) if data else None


async def record_cluster_heartbeat(cluster_id: int, total_clusters: int) -> None:
    from bot.constants import VERSION
    from web.constants import REDIS_CLIENT

    await REDIS_CLIENT.set("bot:heartbeat:total_clusters", total_clusters)
    await REDIS_CLIENT.set(
        f"bot:heartbeat:cluster:{cluster_id}",
        VERSION,
        ex=timedelta(minutes=3),
    )


async def fetch_cluster_versions() -> dict[int, str | None]:
    """The version each cluster is running, or None for any that has gone quiet."""
    from web.constants import REDIS_CLIENT

    total_clusters = await REDIS_CLIENT.get("bot:heartbeat:total_clusters")
    if total_clusters is None:
        return {}

    cluster_ids = range(1, int(total_clusters) + 1)
    heartbeats = await REDIS_CLIENT.mget(
        [f"bot:heartbeat:cluster:{cluster_id}" for cluster_id in cluster_ids]
    )
    return {
        cluster_id: heartbeat and heartbeat.decode()
        for cluster_id, heartbeat in zip(cluster_ids, heartbeats, strict=True)
    }


async def are_all_clusters_up() -> bool:
    versions = await fetch_cluster_versions()
    missing = [cluster_id for cluster_id, version in versions.items() if version is None]
    if missing:
        logger.error("No recent heartbeat from clusters %s", missing)

    return bool(versions) and not missing


async def fetch_oldest_version() -> str:
    """The oldest version running, as the bot and dashboard can be updated separately."""
    from bot.constants import VERSION

    versions = (await fetch_cluster_versions()).values()
    return min([VERSION, *filter(None, versions)], key=parse_version)
