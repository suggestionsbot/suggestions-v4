import string

from fastnanoid import generate

ALPHABET = string.ascii_lowercase + string.digits


def generate_id(
    unique_length: int = 10,
    *,
    include_sep: bool = True,
    alphabet: str = ALPHABET,
) -> str:
    """Returns a unique ID."""
    if include_sep:
        return (
            generate(alphabet, unique_length // 2)
            + "-"
            + generate(alphabet, unique_length // 2)
        )

    return generate(alphabet, unique_length)


def generate_dashboard_subdomain() -> str:
    """Returns a default address for a custom instance, such as x1y2z-dashboard."""
    return f"{generate_id(5, include_sep=False)}-dashboard"
