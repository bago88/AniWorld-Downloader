"""Which errors are worth another try."""

import pytest
import requests

from aniworld.web.net_errors import is_transient


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} Error", response=response)


@pytest.mark.parametrize(
    "error",
    [
        _http_error(502),
        _http_error(503),
        requests.ConnectionError("Connection aborted"),
        requests.ReadTimeout("read timed out"),
        TimeoutError(),
        RuntimeError("502 Server Error: Bad Gateway for url: https://aniworld.to/x"),
        RuntimeError("aniworld.to answered HTTP 503"),
    ],
)
def test_server_and_connection_errors_pass(error):
    assert is_transient(error)


@pytest.mark.parametrize(
    "error",
    [
        _http_error(403),
        _http_error(404),
        RuntimeError("The series page lists no seasons."),
        ValueError("Unsupported URL"),
    ],
)
def test_other_errors_do_not(error):
    assert not is_transient(error)


def test_a_wrapped_connection_error_counts():
    try:
        try:
            raise requests.ConnectionError("reset")
        except requests.ConnectionError as inner:
            raise RuntimeError("could not load the series") from inner
    except RuntimeError as outer:
        assert is_transient(outer)
