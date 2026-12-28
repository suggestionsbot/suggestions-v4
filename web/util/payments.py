import secrets
from typing import Final
import datetime
import logging

import arrow
import stripe
from arrow import Arrow
from piccolo.custom_types import Combinable

from shared.utils import ntfy
from web import constants
from web.tables import GuildTokens, Users, UserTokens, CustomInstances
from web.tables.stripe.custom_instances import ADMIN_URL
from web.util.table_mixins import utc_now

logger = logging.getLogger(__name__)
PROVISION_STATUS_TYPES: Final = ("active", "trialing")
ENDED_STATUS_TYPES: Final = ("canceled", "incomplete_expired")


async def extract_subscription_skus(event) -> list[str]:
    data = []
    base_data = event["data"]["object"]
    if "items" in base_data:
        # Subscription object
        for item in base_data["items"]["data"]:
            data.append(item["price"]["id"])  # noqa: PERF401

    elif "lines" in base_data:
        # Invoice object
        for item in base_data["lines"]["data"]:
            data.append(item["pricing"]["price_details"]["price"])  # noqa: PERF401

    else:
        msg = "Unsure what to extract"
        raise ValueError(msg)

    return data


async def provision_new_guild_subscription(
    item, *, subscription_id: str, user: Users, subscription_status: str
) -> None:
    subscription_item_id = item["id"]
    does_exist = (
        await GuildTokens.exists()
        .where(GuildTokens.subscription_id == subscription_id)
        .where(GuildTokens.subscription_item_id == subscription_item_id)
    )
    if does_exist:
        # Already handled way in the past
        logger.debug(
            "Got asked to fulfil guild purchase for '%s' but was already handled",
            subscription_id,
            extra={
                "user.id": user.id,
                "stripe.subscription.id": subscription_id,
                "stripe.subscription.item.id": subscription_item_id,
            },
        )
        return

    sub_expires_at = await get_subscription_expiry(item, subscription_status)
    for _ in range(item["quantity"]):
        # Make one token per entry
        guild_token = GuildTokens(
            subscription_id=subscription_id,
            user=user,
            used_for_guild=None,
            expires_at=sub_expires_at.datetime,
            subscription_item_id=subscription_item_id,
        )
        await guild_token.save()

    logger.debug(
        "Created %s GuildTokens for subscription '%s' and data '%s' for user '%s'",
        item["quantity"],
        subscription_id,
        item["id"],
        user.id,
        extra={
            "user.id": user.id,
            "stripe.subscription.id": subscription_id,
        },
    )


async def provision_new_user_subscription(
    item, *, subscription_id: str, user: Users, subscription_status: str
) -> None:
    subscription_item_id = item["id"]
    does_exist = (
        await UserTokens.exists()
        .where(UserTokens.subscription_id == subscription_id)
        .where(UserTokens.subscription_item_id == subscription_item_id)
    )
    if does_exist:
        # Already handled way in the past
        logger.debug(
            "Got asked to fulfil user purchase for '%s' but was already handled",
            subscription_id,
            extra={
                "user.id": user.id,
                "stripe.subscription.id": subscription_id,
                "stripe.subscription.item.id": subscription_item_id,
            },
        )
        return

    oauth_user = await user.get_oauth_entry()
    assert oauth_user is not None
    sub_expires_at = await get_subscription_expiry(item, subscription_status)
    for _ in range(item["quantity"]):
        # Make one token per entry
        user_token = UserTokens(
            subscription_id=subscription_id,
            user=user,
            user_id=oauth_user.oauth_id,
            expires_at=sub_expires_at.datetime,
            subscription_item_id=subscription_item_id,
        )
        await user_token.save()

    if item["quantity"] != 1:
        message = (
            f"Created more then one UserToken for subscription"
            f" {subscription_id} for user {user.id}"
        )
        logger.warning(message)
        await ntfy.notify_ethan_of_something(
            title="Extra User Sub",
            message=message + ". Consider going and refunding one.",
        )

    logger.debug(
        "Created %s UserTokens for subscription '%s' and data '%s' for user '%s'",
        item["quantity"],
        subscription_id,
        item["id"],
        user.id,
        extra={
            "user.id": user.id,
            "stripe.subscription.id": subscription_id,
        },
    )


async def provision_new_custom_instance_subscription(
    item, *, subscription_id: str, user: Users, subscription_status: str
) -> None:
    if subscription_status in ENDED_STATUS_TYPES:
        # Such as reloading the checkout callback after cancelling
        return

    subscription_item_id = item["id"]
    does_exist = (
        await CustomInstances.exists()
        .where(CustomInstances.subscription_id == subscription_id)
        .where(CustomInstances.subscription_item_id == subscription_item_id)
    )
    if does_exist:
        # Already handled way in the past
        logger.debug(
            "Got asked to fulfil custom instance purchase for '%s' but was already handled",
            subscription_id,
            extra={
                "user.id": user.id,
                "stripe.subscription.id": subscription_id,
                "stripe.subscription.item.id": subscription_item_id,
            },
        )
        return

    sub_expires_at = await get_subscription_expiry(item, subscription_status)
    for _ in range(item["quantity"]):
        # Make one token per entry
        ci = CustomInstances(
            subscription_id=subscription_id,
            user=user,
            expires_at=sub_expires_at.datetime,
            subscription_item_id=subscription_item_id,
        )
        await ci.save()

    logger.debug(
        "Created %s CustomInstances for subscription '%s' and data '%s' for user '%s'",
        item["quantity"],
        subscription_id,
        item["id"],
        user.id,
        extra={
            "user.id": user.id,
            "stripe.subscription.id": subscription_id,
        },
    )


async def get_subscription_expiry(item, subscription_status: str) -> Arrow:
    # invoice.paid will also update the expiry to be more correct as required
    if subscription_status in PROVISION_STATUS_TYPES:
        sub_expires_at = arrow.get(item["current_period_end"]).shift(days=5)

    elif subscription_status == "past_due":
        # Five day grace period
        sub_expires_at = arrow.get(item["current_period_start"]).shift(days=5)

    else:
        # Create the entry but wait for invoice.paid
        # to actually enable it
        sub_expires_at = arrow.get(utc_now())

    return sub_expires_at


async def lock_subscription(subscription_id: str) -> None:
    """Make others handling this subscription wait until our transaction ends.

    The checkout callback and Stripe's webhooks arrive together, and would
    otherwise all see that nothing exists yet and each create it.
    """
    await GuildTokens.raw(
        "select pg_advisory_xact_lock(hashtextextended({}, 0))", subscription_id
    )


async def handle_customer_subscription_created(
    *, subscription_id: str, customer_id: str
) -> None:
    customer = await stripe.Customer.retrieve_async(customer_id)
    user = await Users.objects().get(Users.email == customer["email"])
    if user is None:
        user = Users(
            username=customer["email"],
            name=customer["name"],
            email=customer["email"],
            password=secrets.token_hex(64),
            active=True,
            auths_without_password=True,
        )

    # Force update to current, mainly useful
    # for when I delete customers in test envs
    # and don't want to reset test data
    user.stripe_customer_id = customer_id
    await user.save()

    # noinspection protected-member
    async with GuildTokens._meta.db.transaction():
        await lock_subscription(subscription_id)
        subscription = await stripe.Subscription.retrieve_async(subscription_id)
        for item in subscription["items"]["data"]:
            if item["price"]["id"] == constants.STRIPE_PRICE_ID_GUILDS_MONTHLY:
                await provision_new_guild_subscription(
                    item,
                    subscription_id=subscription_id,
                    user=user,
                    subscription_status=subscription["status"],
                )

            elif item["price"]["id"] == constants.STRIPE_PRICE_ID_USERS_MONTHLY:
                await provision_new_user_subscription(
                    item,
                    subscription_id=subscription_id,
                    user=user,
                    subscription_status=subscription["status"],
                )

            elif item["price"]["id"] == constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY:
                await provision_new_custom_instance_subscription(
                    item,
                    subscription_id=subscription_id,
                    user=user,
                    subscription_status=subscription["status"],
                )

            else:
                logger.warning(
                    "Observed price id '%s' needing to be "
                    "handled by handle_customer_subscription_created",
                    item["price"]["id"],
                    extra={
                        "user.id": user.id,
                        "stripe.subscription.id": subscription_id,
                    },
                )
                await ntfy.notify_ethan_of_something(
                    title="Unknown Stripe Price",
                    message="Observed a price ID not currently handled which should be",
                    tags="warning",
                )


async def update_guild_tokens_expiry_from_subscription(
    subscription_id: str, expires_at: datetime.datetime
) -> None:
    for gt in await GuildTokens.objects().where(
        GuildTokens.subscription_id == subscription_id
    ):
        gt.expires_at = expires_at
        await gt.save()


async def update_user_tokens_expiry_from_subscription(
    subscription_id: str, expires_at: datetime.datetime
) -> None:
    for ut in await UserTokens.objects().where(
        UserTokens.subscription_id == subscription_id
    ):
        ut.expires_at = expires_at
        await ut.save()


async def update_custom_instance_expiry_from_subscription(
    subscription_id: str, expires_at: datetime.datetime
) -> int:
    """Update every instance still being paid for, returning how many there were."""
    now = utc_now()
    lapsed = []
    if expires_at > now:
        lapsed = await (
            CustomInstances.select(CustomInstances.dashboard_subdomain)
            .where(CustomInstances.subscription_id == subscription_id)
            .where(CustomInstances.ended_at.is_null())
            .where(CustomInstances.submitted_at.is_not_null())
            .where(CustomInstances.deployed_at.is_null())
            .where(CustomInstances.expires_at <= now)
        )

    # Saving whole rows could undo details the user submits at the same time
    updated = (
        await CustomInstances.update({CustomInstances.expires_at: expires_at})
        .where(CustomInstances.subscription_id == subscription_id)
        .where(CustomInstances.ended_at.is_null())
        .returning(CustomInstances.id)
    )
    if lapsed:
        addresses = ", ".join(row["dashboard_subdomain"] for row in lapsed)
        await ntfy.notify_ethan_of_something(
            title="Custom Instance Needs Deploying",
            message=f"Payment has resumed for: {addresses}. "
            "Start it up, then mark it as deployed on the admin page.",
            buttons={"Manage": ADMIN_URL},
        )

    return len(updated)


async def handle_updated_guild_subscriptions(event) -> None:
    """Handles the update of guild subscriptions."""
    # Two key cases are increase or decrease quantity
    seen_item_ids: set[str] = set()
    subscription = event["data"]["object"]
    subscription_id = subscription["id"]
    for item in subscription["items"]["data"]:
        if item["price"]["id"] != constants.STRIPE_PRICE_ID_GUILDS_MONTHLY:
            continue

        subscription_item_id = item["id"]
        seen_item_ids.add(subscription_item_id)
        stripe_total = item["quantity"]
        current_total = (
            await GuildTokens.count()
            .where(GuildTokens.subscription_id == subscription_id)
            .where(GuildTokens.subscription_item_id == subscription_item_id)
        )

        expires_at = await get_subscription_expiry(item, subscription["status"])
        await update_guild_tokens_expiry_from_subscription(
            subscription_id, expires_at.datetime
        )

        if stripe_total == current_total:
            # Something else changed
            continue

        if stripe_total > current_total:
            # We need more
            logger.debug(
                "User increased guilds on current subscription",
                extra={"stripe.subscription.id": subscription_id},
            )
            customer = await stripe.Customer.retrieve_async(
                event["data"]["object"]["customer"]
            )
            user_from_session = await Users.objects().get(
                Users.email == customer["email"]
            )
            expires_at = arrow.get(item["current_period_end"]).shift(days=5).datetime
            for _ in range(stripe_total - current_total):
                guild_token = GuildTokens(
                    subscription_id=subscription_id,
                    user=user_from_session,
                    used_for_guild=None,
                    expires_at=expires_at,
                    subscription_item_id=subscription_item_id,
                )
                await guild_token.save()

        elif stripe_total < current_total:
            # we need less
            logger.debug(
                "User decreased guilds on current subscription",
                extra={"stripe.subscription.id": subscription_id},
            )
            all_gc = (
                await GuildTokens.objects()
                .where(GuildTokens.subscription_id == subscription_id)
                .where(GuildTokens.subscription_item_id == subscription_item_id)
            )
            for i in range(current_total - stripe_total):
                try:
                    gc = all_gc[i]
                except IndexError:
                    # sometimes this gets out of sync
                    # if stripe has a number that didnt get built in our db
                    break
                await gc.delete().where(GuildTokens.id == gc.id)

    all_item_ids = await GuildTokens.select(GuildTokens.subscription_item_id).where(
        GuildTokens.subscription_id == subscription_id
    )
    all_item_ids_set = {i["subscription_item_id"] for i in all_item_ids}
    removed_items = all_item_ids_set.difference(seen_item_ids)
    if removed_items:
        # Something got removed and rather then do the reasonable thing
        # and look at stripe objects we can just do this
        for removed_item_id in removed_items:
            await (
                GuildTokens.delete()
                .where(GuildTokens.subscription_id == subscription_id)
                .where(GuildTokens.subscription_item_id == removed_item_id)
            )


async def handle_updated_custom_instance_subscription(event) -> None:
    """Handles the update of custom instance subscriptions."""
    # Two key cases are increase or decrease quantity
    subscription = event["data"]["object"]
    subscription_id = subscription["id"]
    is_for_custom_instances = any(
        item["price"]["id"] == constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY
        for item in subscription["items"]["data"]
    ) or await CustomInstances.exists().where(
        CustomInstances.subscription_id == subscription_id
    )
    if not is_for_custom_instances:
        return

    # Events can arrive late or out of order, so go by how things are now
    subscription = await stripe.Subscription.retrieve_async(subscription_id)
    if subscription["status"] in ENDED_STATUS_TYPES:
        return

    seen_item_ids: set[str] = set()
    for item in subscription["items"]["data"]:
        if item["price"]["id"] != constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY:
            continue

        subscription_item_id = item["id"]
        seen_item_ids.add(subscription_item_id)
        stripe_total = item["quantity"]
        current_total = (
            await CustomInstances.count()
            .where(CustomInstances.subscription_id == subscription_id)
            .where(CustomInstances.subscription_item_id == subscription_item_id)
            .where(CustomInstances.ended_at.is_null())
        )

        expires_at = await get_subscription_expiry(item, subscription["status"])
        await update_custom_instance_expiry_from_subscription(
            subscription_id, expires_at.datetime
        )

        if stripe_total == current_total:
            # Something else changed
            continue

        if stripe_total > current_total:
            # We need more
            logger.debug(
                "User increased custom instances on current subscription",
                extra={"stripe.subscription.id": subscription_id},
            )
            customer = await stripe.Customer.retrieve_async(subscription["customer"])
            user_from_session = await Users.objects().get(
                Users.email == customer["email"]
            )
            for _ in range(stripe_total - current_total):
                ci = CustomInstances(
                    subscription_id=subscription_id,
                    user=user_from_session,
                    expires_at=expires_at.datetime,
                    subscription_item_id=subscription_item_id,
                )
                await ci.save()

        elif stripe_total < current_total:
            # we need less
            logger.debug(
                "User decreased custom instances on current subscription",
                extra={"stripe.subscription.id": subscription_id},
            )
            surplus = (
                await CustomInstances.select(CustomInstances.id)
                .where(CustomInstances.subscription_id == subscription_id)
                .where(CustomInstances.subscription_item_id == subscription_item_id)
                .where(CustomInstances.ended_at.is_null())
                .limit(current_total - stripe_total)
            )
            if surplus:
                await end_custom_instances(
                    CustomInstances.id.is_in([row["id"] for row in surplus])
                )

    all_item_ids = await CustomInstances.select(
        CustomInstances.subscription_item_id
    ).where(
        CustomInstances.subscription_id == subscription_id,
        CustomInstances.ended_at.is_null(),
    )
    all_item_ids_set = {i["subscription_item_id"] for i in all_item_ids}
    removed_items = all_item_ids_set.difference(seen_item_ids)
    if removed_items:
        # Something got removed and rather then do the reasonable thing
        # and look at stripe objects we can just do this
        for removed_item_id in removed_items:
            await end_custom_instances(
                (CustomInstances.subscription_id == subscription_id)
                & (CustomInstances.subscription_item_id == removed_item_id)
            )


async def handle_updated_user_subscriptions(event) -> None:
    """Handles the update of user subscriptions.

    We only care about users having one user sub at a time
    so I have decided to ignore quantity here.

    As a result we only update expiry dates
    """
    subscription = event["data"]["object"]
    subscription_id = subscription["id"]
    for item in subscription["items"]["data"]:
        if item["price"]["id"] != constants.STRIPE_PRICE_ID_USERS_MONTHLY:
            continue

        expires_at = await get_subscription_expiry(item, subscription["status"])
        await update_user_tokens_expiry_from_subscription(
            subscription_id, expires_at.datetime
        )


async def handle_customer_subscription_updated(event) -> None:
    """Handle changes to a subscription."""
    # noinspection protected-member
    async with GuildTokens._meta.db.transaction():
        await lock_subscription(event["data"]["object"]["id"])
        await handle_updated_guild_subscriptions(event)
        await handle_updated_user_subscriptions(event)
        await handle_updated_custom_instance_subscription(event)


async def handle_customer_subscription_deleted(event) -> None:
    """Handle the deletion of a subscription as it has ended."""
    subscription_id: str = event["data"]["object"]["id"]
    # noinspection protected-member
    async with GuildTokens._meta.db.transaction():
        await lock_subscription(subscription_id)
        await UserTokens.delete().where(UserTokens.subscription_id == subscription_id)
        await GuildTokens.delete().where(GuildTokens.subscription_id == subscription_id)
        await end_custom_instances(CustomInstances.subscription_id == subscription_id)


async def end_custom_instances(which: Combinable) -> None:
    """Remove instances nobody submitted, and list the rest to be taken down."""
    await (
        CustomInstances.delete()
        .where(which)
        .where(CustomInstances.has_been_submitted.eq(value=False))
    )
    now = utc_now()
    ended = (
        await CustomInstances.update(
            {CustomInstances.ended_at: now, CustomInstances.expires_at: now}
        )
        .where(which)
        .where(CustomInstances.ended_at.is_null())
        .returning(
            CustomInstances.deployed_subdomain, CustomInstances.dashboard_subdomain
        )
    )
    if ended:
        # Where it's running, if that's since been changed
        addresses = ", ".join(
            row["deployed_subdomain"] or row["dashboard_subdomain"] for row in ended
        )
        await ntfy.notify_ethan_of_something(
            title="Custom Instance Ended",
            message=f"No longer paid for: {addresses}. "
            "Take it down, then remove it from the admin page.",
            buttons={"Manage": ADMIN_URL},
        )


async def handle_invoice_paid(event) -> None:
    """Handle paid invoices."""
    if event["data"]["object"]["status"] != "paid":
        # I think this is unreachable?
        logger.critical("Invoice not marked as paid asked to handle pay method")
        return

    for line_item in event["data"]["object"]["lines"]["data"]:
        if (
            line_item["pricing"]["price_details"]["price"]
            == constants.STRIPE_PRICE_ID_GUILDS_MONTHLY
        ):
            subscription_id = line_item["parent"]["subscription_item_details"][
                "subscription"
            ]
            subscription = await stripe.Subscription.retrieve_async(subscription_id)
            user_items = [
                i
                for i in subscription["items"]["data"]
                if i["price"]["id"] == constants.STRIPE_PRICE_ID_GUILDS_MONTHLY
            ]
            if len(user_items) == 0:
                logger.critical("Expected at-least one guild sku, found none")
                continue

            expires_at = (
                arrow.get(user_items[0]["current_period_end"]).shift(days=5).datetime
            )
            # Try update but if they dont exist then subscription create will set
            # the correct value for us anyway
            all_objects = await GuildTokens.objects().where(
                GuildTokens.subscription_id == subscription_id
            )
            for uc in all_objects:
                uc.expires_at = expires_at
                await uc.save()

            logger.debug(
                "Updated %s GuildTokens within invoice.paid",
                len(all_objects),
                extra={"stripe.subscription.id": subscription_id},
            )

        elif (
            line_item["pricing"]["price_details"]["price"]
            == constants.STRIPE_PRICE_ID_USERS_MONTHLY
        ):
            subscription_id = line_item["parent"]["subscription_item_details"][
                "subscription"
            ]
            subscription = await stripe.Subscription.retrieve_async(subscription_id)
            user_items = [
                i
                for i in subscription["items"]["data"]
                if i["price"]["id"] == constants.STRIPE_PRICE_ID_USERS_MONTHLY
            ]
            if len(user_items) == 0:
                logger.critical("Expected at-least one user sku, found none")
                continue

            expires_at = (
                arrow.get(user_items[0]["current_period_end"]).shift(days=5).datetime
            )
            # Try update but if they dont exist then subscription create will set
            # the correct value for us anyway
            all_objects = await UserTokens.objects().where(
                UserTokens.subscription_id == subscription_id
            )
            for uc in all_objects:
                uc.expires_at = expires_at
                await uc.save()

            logger.debug(
                "Updated %s UserTokens within invoice.paid",
                len(all_objects),
                extra={"stripe.subscription.id": subscription_id},
            )

        elif (
            line_item["pricing"]["price_details"]["price"]
            == constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY
        ):
            subscription_id = line_item["parent"]["subscription_item_details"][
                "subscription"
            ]
            subscription = await stripe.Subscription.retrieve_async(subscription_id)
            user_items = [
                i
                for i in subscription["items"]["data"]
                if i["price"]["id"] == constants.STRIPE_PRICE_ID_CUSTOMS_MONTHLY
            ]
            if len(user_items) == 0:
                logger.critical("Expected at-least one custom instance sku, found none")
                continue

            expires_at = (
                arrow.get(user_items[0]["current_period_end"]).shift(days=5).datetime
            )
            # Try update but if they dont exist then subscription create will set
            # the correct value for us anyway
            total_updated = await update_custom_instance_expiry_from_subscription(
                subscription_id, expires_at
            )
            logger.debug(
                "Updated %s CustomInstances within invoice.paid",
                total_updated,
                extra={"stripe.subscription.id": subscription_id},
            )
