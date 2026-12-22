"""The log of an error shows where it happened and never shows a local variable or a secret."""

import json
import logging
import re

import cloudwright.logging as cw_logging
import pytest
import structlog


@pytest.fixture
def start_logging(monkeypatch):
    def start(log_format):
        root = logging.getLogger()
        monkeypatch.setattr(root, "handlers", [])
        monkeypatch.setattr(root, "level", root.level)
        monkeypatch.setattr(cw_logging, "_configured", False)
        monkeypatch.setenv("CLOUDWRIGHT_LOG_FORMAT", log_format)
        cw_logging.configure_logging()

    return start


@pytest.mark.parametrize("log_format", ["console", "json"])
def test_a_logged_error_has_its_stack_and_no_local_variables(monkeypatch, capsys, start_logging, log_format):
    start_logging(log_format)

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

    # The model library repeats a key or a password in its own error text.
    monkeypatch.setenv("OPENAI_API_KEY", "made-up-model-key\nsecond-half\r\n")
    proxy = 'http://user:made#up-password"with-é-and\\slash@127.0.0.1:9'
    monkeypatch.setenv("https_proxy", proxy)
    error = OSError(f"Cannot reach {proxy} or {proxy!r}")
    error.__cause__ = ValueError("Illegal header b'made-up-model-key\\nsecond-half', invalid port 'made'")
    logging.getLogger("cloudwright.test").error("Request failed: %s", error, exc_info=error)
    log = capsys.readouterr().err
    assert "invalid port '[removed]'" in log and "@127.0.0.1:9" in log
    assert not re.search("made|second-half|up-password|with-|-and|slash", log)


@pytest.mark.parametrize("log_format", ["console", "json"])
@pytest.mark.parametrize(
    ("name", "value"),
    [("HTTPS_PROXY", "user:made-up-password@127.0.0.1:9"), ("Https_Proxy", "http://user:made-up-password@127.0.0.1:9")],
)
def test_the_log_hides_the_password_of_each_form_of_a_proxy(
    monkeypatch, capsys, start_logging, log_format, name, value
):
    start_logging(log_format)
    monkeypatch.setenv(name, value)
    logging.getLogger("cloudwright.test").error("Cannot reach %s", value)

    log = capsys.readouterr().err
    assert "user:[removed]@127.0.0.1:9" in log
    assert "made-up-password" not in log


def test_a_json_log_line_stays_json_and_hides_a_key_that_json_writes_in_another_form(
    monkeypatch, capsys, start_logging
):
    start_logging("json")
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "a\\b\\é")
    structlog.get_logger("cloudwright.test").error("Refused a\\b\\é", ready=True, keys=[{"a\\b\\é": "true"}])

    line = json.loads(capsys.readouterr().err)
    assert line["event"] == "Refused [removed]"
    assert line["ready"] is True
    assert line["keys"] == [{"[removed]": "[removed]"}]
