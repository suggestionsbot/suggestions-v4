"""Turning stored suggestion fields into what the dashboard templates show."""

import datetime as dt
import re
from typing import TypedDict, overload

# generate_author_text() (bot/utils/embeds.py) stores "Name (<@123>)" or "Anonymous".
# Rows migrated from v3 store just "<@123>".
_AUTHOR_TEXT = re.compile(
    r"^(?:(?P<name>.*?)\s*\(<@!?(?P<paren_id>\d+)>\)|<@!?(?P<user_id>\d+)>)\s*$",
    re.DOTALL,
)


def person(display_text: str | None) -> dict:
    """'Vixen (<@123>)' -> {"name": "Vixen", "mention": "Vixen", "user_id": 123}.

    Missing text is "Unknown". Anonymous (or unparseable) text gets no mention,
    which the template shows as just the name. Discord would show the account's
    username in the mention; we only store the display name, so it's used for both.
    With no stored name ("<@123>", or "None (<@123>)" when Discord gave none) we
    have nothing better than the id: name None, mention "123".
    """
    if not display_text:
        return {"name": "Unknown", "mention": None, "user_id": None}

    match = _AUTHOR_TEXT.match(display_text)
    if match is None:
        return {"name": display_text, "mention": None, "user_id": None}

    user_id = match["paren_id"] or match["user_id"]
    name = match["name"] if match["name"] not in (None, "", "None") else None
    return {"name": name, "mention": name or user_id, "user_id": int(user_id)}


class Timestamp(TypedDict):
    unix: float
    iso: str
    text: str


@overload
def timestamp(value: dt.datetime) -> Timestamp: ...
@overload
def timestamp(value: None) -> None: ...
@overload
def timestamp(value: dt.datetime | None) -> Timestamp | None: ...
def timestamp(value: dt.datetime | None) -> Timestamp | None:
    """What dc.time() needs: unix for the script, readable UTC text without JS."""
    if value is None:
        return None

    value = value.astimezone(dt.UTC)
    return {
        "unix": value.timestamp(),
        "iso": value.isoformat(),
        "text": value.strftime("%d %b %Y, %H:%M UTC"),
    }
