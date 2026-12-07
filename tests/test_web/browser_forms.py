"""Read forms out of rendered HTML the way a browser submits them.

Tests use this instead of rebuilding a form by hand, so a template and the
code that reads it back can't drift apart unnoticed.
"""

from __future__ import annotations

from html.parser import HTMLParser

from multidict import MultiDict

# Litestar's form data is a MultiDict too: get() gives the first value,
# getall() every value, as a browser sends one per ticked checkbox.
FormData = MultiDict[str]


def replace(form: FormData, key: str, *values: str) -> None:
    """Set ``key`` to exactly ``values`` (none: the field isn't sent)."""
    form.popall(key, None)
    for value in values:
        form.add(key, value)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: dict[str, FormData] = {}
        self._form: FormData | None = None
        self._disabled_depth = 0  # inside <fieldset disabled>
        self._select: tuple[str, bool] | None = None
        self._options: list[list] = []
        self._textarea: list[str] | None = None

    def _send(self, name: str | None, value: str) -> None:
        if self._form is not None and name and not self._disabled_depth:
            self._form.add(name, value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form":
            self._form = self.forms.setdefault(a.get("action") or "", FormData())
        elif tag == "fieldset" and ("disabled" in a or self._disabled_depth):
            self._disabled_depth += 1
        elif "disabled" in a:
            return
        elif tag == "input":
            self._input(a)
        elif tag == "select":
            self._select, self._options = (a.get("name") or "", "multiple" in a), []
        elif tag == "option" and self._select:
            self._options.append([a.get("value"), "selected" in a, ""])
        elif tag == "textarea":
            self._textarea = [a.get("name") or "", ""]

    def _input(self, a: dict[str, str | None]) -> None:
        kind = a.get("type") or "text"
        if kind in {"checkbox", "radio"}:
            if "checked" in a:
                self._send(a.get("name"), a.get("value") or "on")
        elif kind not in {"submit", "reset", "button", "image"}:
            value = a.get("value") or ""
            if kind in {"text", "search", "tel", "url", "email", "password"}:
                # Browsers strip line breaks from one-line inputs.
                value = value.replace("\r", "").replace("\n", "")

            self._send(a.get("name"), value)

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._textarea[1] += data
        elif self._select and self._options:
            self._options[-1][2] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "fieldset" and self._disabled_depth:
            self._disabled_depth -= 1
        elif tag == "textarea" and self._textarea is not None:
            name, text = self._textarea
            # Browsers send a textarea's line breaks as CRLF.
            self._send(name, text.removeprefix("\n").replace("\n", "\r\n"))
            self._textarea = None
        elif tag == "select" and self._select:
            name, multiple = self._select
            picked = [o for o in self._options if o[1]]
            if not multiple and not picked and self._options:
                picked = self._options[:1]  # a single select always sends one

            for value, _, text in picked:
                self._send(name, text.strip() if value is None else value)
            self._select = None


def browser_forms(html: str) -> dict[str, FormData]:
    """Every <form> in the page, keyed by its action, as a browser would send it."""
    reader = _Reader()
    reader.feed(html)
    return reader.forms
