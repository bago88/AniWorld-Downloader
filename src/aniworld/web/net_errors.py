"""Telling a passing network or server hiccup from a real failure."""

import re

_TRANSIENT_NAMES = ("ConnectionError", "Timeout", "ChunkedEncodingError")
_TRANSIENT_TEXT = re.compile(
    r"\b5\d\d Server Error\b|\bHTTP Error 5\d\d\b|\bBad Gateway\b"
    r"|\bHTTP 5\d\d\b|\bService Unavailable\b|\bGateway Time-?out\b",
    re.IGNORECASE,
)


def _chain(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def is_transient(exc):
    """True for a 5xx answer, a dropped connection or a timeout.

    Those usually pass within minutes, unlike a missing page or a changed
    layout, so they are worth another try.
    """
    for error in _chain(exc):
        if isinstance(error, (ConnectionError, TimeoutError)):
            return True
        status = getattr(getattr(error, "response", None), "status_code", None)
        if isinstance(status, int) and 500 <= status < 600:
            return True
        names = {cls.__name__ for cls in type(error).__mro__}
        if any(name.endswith(_TRANSIENT_NAMES) for name in names):
            return True
        if _TRANSIENT_TEXT.search(str(error)):
            return True
    return False
