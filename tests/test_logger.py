"""Application logs must not also be printed by root handlers."""

import io
import logging

import pytest

from aniworld.logger import get_logger, log_level_from_env


@pytest.mark.parametrize(
    ("debug", "level", "expected"),
    [
        ("0", "", logging.WARNING),
        ("0", "info", logging.INFO),
        ("0", "ERROR", logging.ERROR),
        ("0", "verbose", logging.WARNING),
        ("1", "ERROR", logging.DEBUG),
    ],
)
def test_log_level_comes_from_the_environment(monkeypatch, debug, level, expected):
    monkeypatch.setenv("ANIWORLD_DEBUG_MODE", debug)
    monkeypatch.setenv("ANIWORLD_LOG_LEVEL", level)
    assert log_level_from_env() == expected


def test_app_warning_is_not_duplicated_by_root_logging():
    app_output = io.StringIO()
    root_output = io.StringIO()
    app_handler = logging.StreamHandler(app_output)
    root_handler = logging.StreamHandler(root_output)
    logger = get_logger()
    root = logging.getLogger()
    logger.addHandler(app_handler)
    root.addHandler(root_handler)
    try:
        logger.warning("browse fetch failed")
        assert app_output.getvalue() == "browse fetch failed\n"
        assert root_output.getvalue() == ""
    finally:
        logger.removeHandler(app_handler)
        root.removeHandler(root_handler)
