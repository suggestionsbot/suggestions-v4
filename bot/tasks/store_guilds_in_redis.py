import datetime
import logging
import math

import hikari
import lightbulb
import orjson

from bot.constants import CLUSTER_ID, CLUSTER_NAME, TOTAL_SHARDS, SHARDS_PER_CLUSTER
from shared.utils.redis import record_cluster_heartbeat
from web import constants

loader = lightbulb.Loader()
logger = logging.getLogger(__name__)


# This is set to 15 minutes to handle
# bot restarts and the fact thats about how
# long it takes to get the bot running and repopulate redis
#
# We also don't mind if edits occur in a short period
# after the bot leaves as thats basically a noop
time_to_cache = datetime.timedelta(minutes=30)


@loader.task(lightbulb.uniformtrigger(minutes=15, wait_first=False), max_failures=-1)
async def update_redis(bot: hikari.GatewayBot) -> None:
    """Updates redis with bot specific info such as guilds."""
    guilds = bot.cache.get_guilds_view()
    guild_count = len(guilds.keys())
    for guild_id in guilds:
        await constants.REDIS_CLIENT.set(
            f"bot:guilds:is_in:{guild_id}",
            orjson.dumps(guild_id),
            ex=int(time_to_cache.total_seconds()),
        )

    logger.info(
        "Updated redis with current guilds for cluster %s",
        CLUSTER_NAME,
        extra={"cluster.id": CLUSTER_NAME, "cluster.guilds.count": guild_count},
    )


# Lightbulb stops a task for good after one failure by default
@loader.task(lightbulb.uniformtrigger(seconds=30), max_failures=-1)
async def send_heartbeat(bot: hikari.GatewayBot) -> None:
    """Lets the dashboard's /health know this cluster is connected."""
    shards = bot.shards.values()
    if not shards or not all(shard.is_connected for shard in shards):
        return

    await record_cluster_heartbeat(
        CLUSTER_ID, math.ceil(TOTAL_SHARDS / SHARDS_PER_CLUSTER)
    )
