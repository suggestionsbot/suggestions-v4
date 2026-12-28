import asyncio
import contextlib
import json
from typing import Any
from uuid import UUID

from httpx_oauth.exceptions import GetProfileError
from litestar import Controller, Request, Response, get, post
from litestar.exceptions import NotFoundException
from litestar.response import Redirect, Template
from piccolo.custom_types import Combinable

from bot.constants import VERSION
from shared.utils import ntfy
from web import custom_instances
from web.controllers.oauth_controller import DISCORD_OAUTH
from web.guards import can_manage_guild
from web.guild_settings import form_values
from web.guild_settings_export import MAX_BIGINT, GuildSettingsExport
from web.middleware import EnsureAdmin, EnsureAuth
from web.tables import CustomInstances, InstanceStatus, OAuthEntry, Users
from web.util import alert, html_template
from web.util.suggestion_list import _escape_like
from web.util.table_mixins import utc_now

MAX_SETTLED_INSTANCES = 50
"""How many instances that need nothing doing show on the admin page."""


async def fetch_live_health(
    instances: list[CustomInstances],
) -> dict[int, custom_instances.InstanceHealth]:
    """Health by instance id of what is waiting to be deployed, checked right now."""
    waiting = [i for i in instances if i.status is InstanceStatus.SETTING_UP]
    results = await asyncio.gather(
        *(custom_instances.check(i.dashboard_url) for i in waiting)
    )
    return dict(zip([i.id for i in waiting], results, strict=True))


async def fetch_instance(public_id: UUID, *, owner: Users | None) -> CustomInstances:
    """Fetch one instance. Owner is only None on admin routes."""
    query = CustomInstances.objects().where(CustomInstances.public_id == public_id)
    if owner is not None:
        query = query.where(CustomInstances.user == owner)

    instance = await query.first()
    if instance is None:
        raise NotFoundException

    return instance


async def fetch_exportable_guilds(user: Users) -> dict[int, str] | None:
    """Names by ID of guilds the user manages with the bot in. None if we can't tell."""
    oauth_entry = await user.get_oauth_entry()
    if oauth_entry is None:
        return {}

    try:
        guilds = await DISCORD_OAUTH.get_user_guilds(
            oauth_entry.access_token, user_id=oauth_entry.oauth_id
        )

    except GetProfileError:
        # Choosing guilds is optional, so don't lose the rest of the page
        return None

    managed = {int(g["id"]): g["name"] for g in guilds if can_manage_guild(g)}
    with_bot = await DISCORD_OAUTH.guilds_with_bot(list(managed))
    return {i: name for i, name in managed.items() if i in with_bot}


async def fetch_owners(
    instances: list[CustomInstances],
) -> dict[int, dict[str, Any]]:
    """Owner details by user id, for showing on the admin page."""
    user_ids = list({i.user for i in instances})
    if not user_ids:
        return {}

    users = await Users.select(Users.id, Users.name, Users.username).where(
        Users.id.is_in(user_ids)
    )
    entries = await OAuthEntry.select(OAuthEntry.user, OAuthEntry.oauth_id).where(
        OAuthEntry.user.is_in(user_ids)
    )
    discord_ids = {entry["user"]: entry["oauth_id"] for entry in entries}
    return {u["id"]: {**u, "discord_id": discord_ids.get(u["id"])} for u in users}


async def build_search(query: str) -> Combinable:
    """Match the bot's name, address or ID, or the owner's name, email or ID."""
    pattern = f"%{_escape_like(query)}%"
    search = CustomInstances.bot_name.ilike(
        pattern
    ) | CustomInstances.dashboard_subdomain.ilike(pattern)
    # Search only among owners, as the users table is far bigger than this one
    owners = await CustomInstances.select(CustomInstances.user).distinct()
    owner_ids = [row["user"] for row in owners if row["user"] is not None]
    matching: set[int] = set()
    if owner_ids:
        users = (
            await Users.select(Users.id)
            .where(Users.id.is_in(owner_ids))
            .where(Users.username.ilike(pattern) | Users.name.ilike(pattern))
        )
        matching.update(row["id"] for row in users)

    if query.isascii() and query.isdigit() and int(query) <= MAX_BIGINT:
        search |= CustomInstances.bot_id == int(query)
        if owner_ids:
            entries = (
                await OAuthEntry.select(OAuthEntry.user)
                .where(OAuthEntry.user.is_in(owner_ids))
                .where(OAuthEntry.oauth_id == int(query))
            )
            matching.update(row["user"] for row in entries)

    with contextlib.suppress(ValueError):
        # Our notifications link here with the whole ID
        search |= CustomInstances.public_id == UUID(query)

    if matching:
        search |= CustomInstances.user.is_in(list(matching))

    return search


def build_secrets_block(instance: CustomInstances) -> str:
    """The still encrypted details, for custom_instance_secrets.py to decrypt."""
    return json.dumps(
        {
            "id": str(instance.public_id),
            "dashboard_subdomain": instance.dashboard_subdomain,
            "bot_token": instance.bot_token,
            "oauth_client_id": instance.oauth_client_id,
            "oauth_client_secret": instance.oauth_client_secret,
        }
    )


def refuse_change(request: Request, page: Redirect) -> Redirect:
    alert(request, "This instance can no longer be changed here.", level="error")
    return page


# noinspection PyMethodMayBeStatic
class CustomInstanceController(Controller):
    path = "/stripe/custom_instances"
    include_in_schema = False
    middleware = [EnsureAuth]  # noqa: RUF012

    @get("/", name="manage_custom_instances")
    async def list_instances(self, request: Request) -> Template:
        instances = (
            await CustomInstances.objects()
            .where(CustomInstances.user == request.user)
            .order_by(CustomInstances.id)
        )
        # Whatever needs the user comes first
        instances.sort(key=lambda i: i.status is not InstanceStatus.NEEDS_CONFIGURATION)
        return html_template(
            "stripe/customs/manage.jinja",
            {
                "instances": instances,
                "health": await custom_instances.get_cached_health(instances),
                "InstanceStatus": InstanceStatus,
            },
        )

    @get("/{public_id:uuid}", name="configure_custom_instance")
    async def view_instance(self, request: Request, public_id: UUID) -> Template:
        instance = await fetch_instance(public_id, owner=request.user)
        return await self.render_instance(request, instance)

    async def render_instance(
        self,
        request: Request,
        instance: CustomInstances,
        *,
        errors: dict[str, str] | None = None,
        typed_subdomain: str | None = None,
    ) -> Template:
        guilds = None
        if instance.status is InstanceStatus.NEEDS_CONFIGURATION:
            guilds = await fetch_exportable_guilds(request.user)

        return html_template(
            "stripe/customs/configure.jinja",
            {
                "guilds": guilds,
                "instance": instance,
                "health": await custom_instances.get_cached_health([instance]),
                "InstanceStatus": InstanceStatus,
                "errors": errors or {},
                "typed_subdomain": typed_subdomain or instance.dashboard_subdomain,
            },
            status_code=400 if errors else 200,
        )

    @post("/{public_id:uuid}")
    async def save_instance(
        self, request: Request, public_id: UUID
    ) -> Template | Redirect:
        instance = await fetch_instance(public_id, owner=request.user)
        page = Redirect(request.url_for("configure_custom_instance", public_id=public_id))
        if instance.status is not InstanceStatus.NEEDS_CONFIGURATION:
            return refuse_change(request, page)

        form = await request.form()
        saved, errors = await custom_instances.save_configuration(instance, form)
        previous = instance
        instance = await fetch_instance(public_id, owner=request.user)
        if instance.status is not InstanceStatus.NEEDS_CONFIGURATION:
            # Submitted from another tab while we were checking
            return refuse_change(request, page)

        if errors:
            message = "Some details need another look."
            if saved:
                message += " Everything else has been saved."

            alert(request, message, level="error")
            return await self.render_instance(
                request,
                instance,
                errors=errors,
                typed_subdomain=(
                    form.get("dashboard_subdomain")
                    if "dashboard_subdomain" in errors
                    else None
                ),
            )

        if saved and (
            instance.dashboard_subdomain != previous.dashboard_subdomain
            or not previous.has_saved_subdomain
        ):
            alert(
                request,
                "Address saved. Now add the redirect shown on this page to your "
                "Discord application, replacing any you added before.",
                level="success",
            )

        elif saved:
            alert(request, "Thanks, I have saved those details.", level="success")

        else:
            alert(request, "There was nothing new to save.", level="info")

        return page

    @post("/{public_id:uuid}/guilds", name="save_custom_instance_guilds")
    async def save_guilds(self, request: Request, public_id: UUID) -> Redirect:
        """Choose which guilds should have their settings copied over."""
        instance = await fetch_instance(public_id, owner=request.user)
        page = Redirect(request.url_for("configure_custom_instance", public_id=public_id))
        if instance.status is not InstanceStatus.NEEDS_CONFIGURATION:
            return refuse_change(request, page)

        guilds = await fetch_exportable_guilds(request.user)
        if guilds is None:
            alert(request, "Discord didn't respond. Please try again.", level="error")
            return page

        # Matching against what they manage means nothing else can be asked for
        wanted = set(form_values(await request.form(), "guilds"))
        chosen = [guild_id for guild_id in guilds if str(guild_id) in wanted]
        saved = await custom_instances.update_unsubmitted(
            instance, {CustomInstances.guild_ids_to_export: chosen}
        )
        if not saved:
            return refuse_change(request, page)

        alert(request, "Thanks, I have saved your guilds.", level="success")
        return page

    @post("/{public_id:uuid}/submit", name="submit_custom_instance")
    async def submit_instance(self, request: Request, public_id: UUID) -> Redirect:
        instance = await fetch_instance(public_id, owner=request.user)
        page = Redirect(request.url_for("configure_custom_instance", public_id=public_id))
        if instance.status is not InstanceStatus.NEEDS_CONFIGURATION:
            alert(request, "This instance can't be submitted right now.", level="info")
            return page

        if not instance.can_be_submitted:
            alert(request, "Please provide the missing details first.", level="error")
            return page

        submitted = await custom_instances.update_unsubmitted(
            instance,
            {
                CustomInstances.submitted_at: utc_now(),
                CustomInstances.has_been_submitted: True,
                CustomInstances.deployed_at: None,
            },
        )
        if not submitted:
            return refuse_change(request, page)

        await ntfy.notify_ethan_of_something(
            title="Custom Instance Ready To Deploy",
            message=f"{instance.display_name} ({instance.dashboard_subdomain}) "
            "has been submitted.",
            buttons={"Manage": instance.admin_url},
        )
        alert(
            request,
            "Thanks! We have everything we need and will message you on Discord "
            "once your instance is ready.",
            level="success",
        )
        return Redirect(request.url_for("manage_custom_instances"))

    @get("/admin", name="admin_custom_instances", middleware=[EnsureAdmin])
    async def admin_list(self, q: str = "") -> Template:
        # Postgres can't store nul, so refuses to search for it
        search = q.replace("\x00", "").strip()
        matches = [await build_search(search)] if search else []
        now = utc_now()
        waiting = (
            await CustomInstances.objects()
            .where(
                CustomInstances.ended_at.is_not_null()
                | (
                    CustomInstances.submitted_at.is_not_null()
                    & CustomInstances.deployed_at.is_null()
                    & (CustomInstances.expires_at > now)
                )
                | (
                    # Not paid for, but still running
                    CustomInstances.deployed_subdomain.is_not_null()
                    & (CustomInstances.expires_at <= now)
                ),
                *matches,
            )
            .order_by(CustomInstances.id)
        )
        running = (
            await CustomInstances.objects()
            .where(
                CustomInstances.deployed_subdomain.is_not_null(),
                CustomInstances.ended_at.is_null(),
                CustomInstances.expires_at > now,
                *matches,
            )
            .order_by(CustomInstances.id)
        )
        running_health = await custom_instances.get_cached_health(running)
        waiting += [
            i
            for i in running
            # Those being set up again are already waiting
            if i.status is not InstanceStatus.SETTING_UP
            and (found := running_health.get(i.id))
            and found.is_outdated
        ]
        settled_query = CustomInstances.objects().where(*matches)
        if waiting:
            settled_query = settled_query.where(
                CustomInstances.id.not_in([i.id for i in waiting])
            )

        settled = await settled_query.order_by(CustomInstances.id, ascending=False).limit(
            MAX_SETTLED_INSTANCES
        )
        return html_template(
            "stripe/customs/admin.jinja",
            {
                "search": search,
                "waiting": waiting,
                "settled": settled,
                "settled_limit": MAX_SETTLED_INSTANCES,
                "owners": await fetch_owners([*waiting, *settled]),
                "health": running_health | await fetch_live_health(waiting),
                "services": custom_instances.HEALTH_SERVICES,
                "latest_version": VERSION,
                "InstanceStatus": InstanceStatus,
                "build_secrets_block": build_secrets_block,
            },
        )

    @get(
        "/admin/{public_id:uuid}/guild_settings",
        name="admin_export_guild_settings",
        middleware=[EnsureAdmin],
    )
    async def export_guild_settings(self, public_id: UUID) -> Response[str]:
        """Download the chosen guilds' settings as they are right now."""
        instance = await fetch_instance(public_id, owner=None)
        export = await GuildSettingsExport.for_guilds(instance.guild_ids_to_export)
        name = f"guild-settings-{instance.dashboard_subdomain}.json"
        return Response(
            export.model_dump_json(indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @post(
        "/admin/{public_id:uuid}/deployed",
        name="admin_deploy_custom_instance",
        middleware=[EnsureAdmin],
    )
    async def mark_deployed(self, request: Request, public_id: UUID) -> Redirect:
        instance = await fetch_instance(public_id, owner=None)
        page = Redirect(request.url_for("admin_custom_instances"))
        if instance.status is not InstanceStatus.SETTING_UP:
            alert(request, "That instance isn't waiting to be deployed.", level="error")
            return page

        health = await custom_instances.check(instance.dashboard_url)
        if health.predates_health:
            alert(
                request,
                f"I haven't marked {instance.display_name} as deployed. It's running a "
                "version without /health, so please update it first.",
                level="error",
            )
            return page

        if not health.is_healthy:
            alert(
                request,
                f"I haven't marked {instance.display_name} as deployed. "
                f"Problem: {health.describe_problems()}.",
                level="error",
            )
            return page

        updated = (
            await CustomInstances.update(
                {
                    CustomInstances.deployed_at: utc_now(),
                    CustomInstances.deployed_subdomain: instance.dashboard_subdomain,
                }
            )
            .where(CustomInstances.id == instance.id)
            .where(CustomInstances.submitted_at == instance.submitted_at)
            .where(CustomInstances.deployed_at.is_null())
            .where(CustomInstances.ended_at.is_null())
            .returning(CustomInstances.id)
        )
        if not updated:
            # A double click, or it was reopened while we were checking
            alert(request, "That instance changed, please check it again.", level="error")
            return page

        await custom_instances.forget_failures(instance)
        if await custom_instances.dm_owner_about_deployment(instance):
            alert(request, "Deployed, and I have told the owner.", level="success")

        else:
            alert(
                request,
                "Deployed, but I couldn't DM the owner. Let them know another way.",
                level="warning",
            )

        return page

    @post(
        "/admin/{public_id:uuid}/reopen",
        name="admin_reopen_custom_instance",
        middleware=[EnsureAdmin],
    )
    async def reopen(self, request: Request, public_id: UUID) -> Redirect:
        reopened = (
            await CustomInstances.update({CustomInstances.submitted_at: None})
            .where(CustomInstances.public_id == public_id)
            .where(CustomInstances.submitted_at.is_not_null())
            .where(CustomInstances.ended_at.is_null())
            .returning(CustomInstances.id)
        )
        if reopened:
            alert(request, "Reopened. The owner can now change it.", level="success")

        else:
            alert(request, "That instance can't be reopened.", level="error")

        return Redirect(request.url_for("admin_custom_instances"))

    @post(
        "/admin/{public_id:uuid}/taken_down",
        name="admin_take_down_custom_instance",
        middleware=[EnsureAdmin],
    )
    async def mark_taken_down(self, request: Request, public_id: UUID) -> Redirect:
        """For unpaid instances. If they pay again, it goes back to being set up."""
        taken_down = (
            await CustomInstances.update(
                {
                    CustomInstances.deployed_at: None,
                    CustomInstances.deployed_subdomain: None,
                }
            )
            .where(CustomInstances.public_id == public_id)
            .where(CustomInstances.deployed_subdomain.is_not_null())
            .where(CustomInstances.ended_at.is_null())
            .where(CustomInstances.expires_at <= utc_now())
            .returning(CustomInstances.id)
        )
        if taken_down:
            alert(
                request, "Noted. It needs deploying again if they pay.", level="success"
            )

        else:
            alert(request, "Only unpaid instances can be taken down.", level="error")

        return Redirect(request.url_for("admin_custom_instances"))

    @post(
        "/admin/{public_id:uuid}/remove",
        name="admin_remove_custom_instance",
        middleware=[EnsureAdmin],
    )
    async def remove(self, request: Request, public_id: UUID) -> Redirect:
        removed = (
            await CustomInstances.delete()
            .where(CustomInstances.public_id == public_id)
            .where(CustomInstances.ended_at.is_not_null())
            .returning(CustomInstances.id)
        )
        if removed:
            alert(request, "Removed, along with its stored details.", level="success")

        else:
            alert(request, "Only ended instances can be removed.", level="error")

        return Redirect(request.url_for("admin_custom_instances"))
