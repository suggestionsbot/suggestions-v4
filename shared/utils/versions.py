import re

VERSION_REGEX = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}")


def parse_version(version: str) -> tuple[int, ...]:
    """Make versions comparable, as text would put 4.10 before 4.9."""
    if not VERSION_REGEX.fullmatch(version):
        msg = "Not a version"
        raise ValueError(msg)

    return tuple(int(part) for part in version.split("."))
