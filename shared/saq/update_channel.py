import asyncio

import hikari
from piccolo.columns import Where
from piccolo.columns.operators import IsNotNull
from saq.types import Context

from bot.tables import InternalErrors
from shared.saq.worker import traced_task
from shared.tables import GuildConfigs
from shared.utils import query_helpers
from shared.utils.ntfy import notify_ethan_of_something
from web import constants


@traced_task
async def send_out_updates(ctx: Context, content: str) -> None:
    await ctx["job"].update()
    success = 0
    failed = 0
    async with constants.DISCORD_REST_CLIENT.acquire(
        constants.BOT_TOKEN, hikari.TokenType.BOT
    ) as client:
        async for row in query_helpers.iterate_over_table(
            GuildConfigs,
            where_clause=Where(GuildConfigs.update_channel_id, operator=IsNotNull),
        ):
            try:
                await client.create_message(
                    channel=row.update_channel_id, content=content
                )
            except hikari.NotFoundError:
                row.update_channel_id = None
                await row.save()
                failed += 1

            except (
                hikari.ForbiddenError,
                hikari.InternalServerError,
                hikari.RateLimitTooLongError,
                asyncio.TimeoutError,
            ):
                # Try again next time
                failed += 1

            except Exception as exc:
                internal_error: InternalErrors = await InternalErrors.persist_error(
                    exc,
                    command_name="send_out_updates",
                )
                await notify_ethan_of_something(
                    title="Send update went wrong",
                    message="Something went wrong while sending out updates and it was unexpected",
                    internal_error_reference=internal_error,
                    tags="warning",
                )
                failed += 1

            else:
                success += 1

            finally:
                await ctx["job"].update()
                await asyncio.sleep(0.5)

    await notify_ethan_of_something(
        title="Send update finished",
        message=f"The bot finished sending out updates. {success} were successful and {failed} failed.",
    )
