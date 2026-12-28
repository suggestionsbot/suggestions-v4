import asyncio

from saq.types import Context

from shared.saq.worker import traced_task
from web.custom_instances import check_and_alert
from web.tables import CustomInstances
from web.util.table_mixins import utc_now


@traced_task
async def check_custom_instance_health(_: Context) -> None:
    """Checks every running custom instance, alerting when one stays down."""
    instances = (
        await CustomInstances.objects()
        .where(CustomInstances.deployed_subdomain.is_not_null())
        .where(CustomInstances.ended_at.is_null())
        .where(CustomInstances.expires_at > utc_now())
    )
    await asyncio.gather(*(check_and_alert(instance) for instance in instances))
