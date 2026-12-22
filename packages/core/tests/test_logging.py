"""The log of an error shows where it happened and never shows a local variable."""

import logging

import cloudwright.logging as cw_logging
import pytest


@pytest.mark.parametrize("log_format", ["console", "json"])
def test_a_logged_error_has_its_stack_and_no_local_variables(monkeypatch, capsys, log_format):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(cw_logging, "_configured", False)
    monkeypatch.setenv("CLOUDWRIGHT_LOG_FORMAT", log_format)
    cw_logging.configure_logging()

    def set_up_the_client(api_key):
        raise ValueError("Invalid port")

    try:
        set_up_the_client("-".join(["made", "up", "key"]))
    except ValueError as error:
        logging.getLogger("cloudwright.test").error("Setup failed", exc_info=error)

    log = capsys.readouterr().err
    assert "Setup failed" in log and "ValueError: Invalid port" in log
    assert "in set_up_the_client" in log
    assert "made-up-key" not in log
