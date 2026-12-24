"""Teaches fakeredis the autocomplete commands we use, as it has none of its own.

Only covers what shared/utils/autocomplete.py sends: no scores or fuzzy matching.
"""

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Int
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._socket import FakeSocket


class SuggestionDict(set):
    """What an autocomplete key holds."""


@command(name="FT.SUGADD", fixed=(Key(SuggestionDict), bytes, bytes))
def ft_sugadd(_: FakeSocket, key: CommandItem, string: bytes, score: bytes) -> int:  # noqa: ARG001
    key.value.add(string)
    key.updated()
    return len(key.value)


@command(
    name="FT.SUGDEL",
    fixed=(Key(SuggestionDict), bytes),
    flags=msgs.FLAG_DO_NOT_CREATE,
)
def ft_sugdel(_: FakeSocket, key: CommandItem, string: bytes) -> int:
    if not key or string not in key.value:
        return 0
    key.value.remove(string)
    key.updated()
    return 1


@command(
    name="FT.SUGGET",
    fixed=(Key(SuggestionDict), bytes, bytes, Int),
    flags=msgs.FLAG_DO_NOT_CREATE,
)
def ft_sugget(
    _: FakeSocket,
    key: CommandItem,
    prefix: bytes,
    max_: bytes,  # noqa: ARG001
    num: int,
) -> list[bytes]:
    if not key:
        return []
    return sorted(string for string in key.value if string.startswith(prefix))[:num]


def install() -> None:
    """Fakeredis looks commands up by name on its socket."""
    for func in (ft_sugadd, ft_sugdel, ft_sugget):
        setattr(FakeSocket, func.__name__, func)
