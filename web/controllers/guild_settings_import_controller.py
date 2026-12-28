from litestar import Controller, Request, get, post
from litestar.datastructures import UploadFile
from litestar.response import Redirect, Template
from pydantic import ValidationError

from web.guild_settings_export import GuildSettingsExport
from web.middleware import EnsureAdmin
from web.util import alert, html_template


class GuildSettingsImportController(Controller):
    """Only for custom instances, as it replaces whatever settings are here."""

    path = "/import_guild_settings"
    include_in_schema = False
    middleware = [EnsureAdmin]  # noqa: RUF012

    @get("/", name="import_guild_settings")
    async def view_import(self) -> Template:
        return html_template("stripe/customs/import.jinja")

    @post("/")
    async def import_settings(self, request: Request) -> Redirect:
        page = Redirect(request.url_for("import_guild_settings"))
        form = await request.form()
        file = form.get("export")
        if not isinstance(file, UploadFile) or not file.filename:
            alert(request, "Please choose the exported file first.", level="error")
            return page

        try:
            export = GuildSettingsExport.model_validate_json(await file.read())

        except ValidationError as e:
            error = e.errors()[0]
            where = ".".join(str(part) for part in error["loc"]) or "the file"
            alert(
                request,
                f"Nothing was imported. Problem with {where}: {error['msg']}",
                level="error",
            )
            return page

        await export.load()
        alert(
            request,
            f"Imported settings for {len(export.guilds)} guild(s).",
            level="success",
        )
        return page
