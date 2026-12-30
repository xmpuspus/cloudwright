"""Drive the shipped TUI entry point with real pseudo-terminal keystrokes."""

from __future__ import annotations

import errno
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cloudwright import ArchSpec

fcntl = pytest.importorskip("fcntl")
termios = pytest.importorskip("termios")

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "change-review"
CALM = EXAMPLES.parent / "calm"
PATTERN_DIGEST = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"
CONTROL_SEQUENCE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")


class TerminalRun:
    def __init__(self, args: list[str], width: int):
        entry = os.environ.get("CLOUDWRIGHT_TUI_BIN")
        argv = [entry] if entry else [sys.executable, "-m", "cloudwright_cli"]
        env = dict(os.environ)
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "NO_COLOR", "FORCE_COLOR"):
            env.pop(name, None)
        env["TERM"] = "xterm-256color"
        self.raw = bytearray()
        self.events: list[dict] = []
        self.master, slave = os.openpty()
        self._set_width(width)
        try:
            self.process = subprocess.Popen(
                [*argv, "tui", *args], stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True
            )
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def _set_width(self, width: int) -> None:
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", 28, width, 0, 0))
        self.events.append({"width": width, "height": 28})

    def resize(self, width: int) -> None:
        self._set_width(width)
        self.process.send_signal(signal.SIGWINCH)

    def _read(self, seconds: float) -> bool:
        ready, _, _ = select.select([self.master], [], [], seconds)
        if not ready:
            return False
        try:
            result = os.read(self.master, 65_536)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            return False
        self.raw.extend(result)
        return bool(result)

    def expect(self, text: str, *, after: int = 0, allow_wrap: bool = False) -> None:
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            plain = CONTROL_SEQUENCE.sub(b"", self.raw[after:]).decode(errors="replace")
            visible = " ".join(plain.split()) if allow_wrap else plain
            if text in visible:
                self.events.append({"screen_text": text})
                return
            if not self._read(0.15) and self.process.poll() is not None:
                break
        raise AssertionError(f"Missing {text!r} from PTY output:\n{plain[-2500:]}")

    def send(self, keys: bytes) -> int:
        after = len(self.raw)
        os.write(self.master, keys)
        self.events.append({"keys": keys.hex()})
        return after

    def wait_for_exit(self, seconds: float = 10) -> int:
        deadline = time.monotonic() + seconds
        while self.process.poll() is None and time.monotonic() < deadline:
            self._read(0.1)
        while self._read(0):
            pass
        assert self.process.poll() is not None, "The PTY process failed to exit."
        return self.process.returncode

    def record(self, name: str) -> None:
        output = os.environ.get("CLOUDWRIGHT_TUI_EVIDENCE")
        if output:
            target = Path(output)
            target.mkdir(parents=True, exist_ok=True)
            (target / (name + ".ansi")).write_bytes(self.raw)
            (target / (name + ".json")).write_text(json.dumps(self.events, indent=2) + "\n", encoding="utf-8")

    def close(self) -> None:
        try:
            if self.process.poll() is None:
                self.process.terminate()
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            os.close(self.master)


def test_required_calm_without_validator_preserves_offline_review_and_exits_unsatisfied(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_CALM_BIN", str(tmp_path / "missing-calm"))
    terminal = TerminalRun([str(EXAMPLES / "base.yaml"), "--require", "calm-pattern", "--no-color"], 80)
    try:
        terminal.expect("Policy result: missing-evidence.", allow_wrap=True)
        cost = terminal.send(b"3")
        terminal.expect("Monthly total: Unknown", after=cost)
        terminal.expect("Priced subtotal: $575.59", after=cost)
        policy = terminal.send(b"7")
        terminal.expect("Approved pattern", after=policy)
        terminal.expect("unavailable", after=policy)
        terminal.send(b"q")
        assert terminal.wait_for_exit() == 1
        terminal.record("calm-validator-unavailable")
    finally:
        terminal.close()


def test_calm_relationship_round_trip_from_keyboard(tmp_path):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned FINOS CALM validator is required for the edge inspection")
    proposal = ArchSpec.from_file(EXAMPLES / "base.yaml")
    proposal.connections[-1].source = "alb"
    path = tmp_path / "redirected.yaml"
    path.write_text(proposal.to_yaml(), encoding="utf-8")
    terminal = TerminalRun(
        [
            str(path),
            "--base",
            str(EXAMPLES / "base.yaml"),
            "--require",
            "calm-pattern",
            "--calm-pattern",
            str(CALM / "by-id.pattern.json"),
            "--calm-sha256",
            PATTERN_DIGEST,
            "--calm-map",
            str(CALM / "by-id.relationships.json"),
            "--no-color",
        ],
        120,
    )
    try:
        terminal.expect("Policy result: violated.", allow_wrap=True)
        terminal.send(b"7")
        terminal.expect("Relationship database-access")
        search = terminal.send(b"/")
        terminal.expect("Search rows", after=search)
        terminal.send(b"database-access\r")
        terminal.expect("Expected: web → db")
        terminal.expect("Observed: alb → db")
        back = terminal.send(b"\x1b")
        terminal.expect("Selected Relationship database-access", after=back)
        terminal.send(b"q")
        assert terminal.wait_for_exit() == 1
        terminal.record("calm-redirected-edge-review")
    finally:
        terminal.close()


def test_terminal_corrections_respect_an_edited_demand_floor():
    terminal = TerminalRun(
        [str(EXAMPLES / "head-saved.yaml"), "--base", str(EXAMPLES / "base.yaml"), "--no-color"], 120
    )

    def enter_fields(*keys: bytes) -> None:
        for key in keys:
            terminal.send(key)
            time.sleep(0.15)  # Give the modal time to move focus between fields.

    try:
        terminal.expect("140.16 USD/month")
        terminal.send(b"8o")
        terminal.expect("Correction assumptions")
        enter_fields(b"600", b"\t", b"web=2", b"\t", b" ", b"\t", b"\r")
        terminal.expect("Preferred correction resize:web:count:2")
        search = terminal.send(b"/")
        terminal.expect("Search rows", after=search)
        terminal.send(b"resize:web\r")
        terminal.expect("Zero for 3 unmeasured connections")
        terminal.expect("$575.59/month")
        back = terminal.send(b"\x1b")
        terminal.expect("Selected Preferred resize:web:count:2", after=back)

        modal = terminal.send(b"o")
        terminal.expect("Correction assumptions", after=modal)
        enter_fields(b"\t", b"\x1b[F", b"\x7f", b"4", b"\t", b"\t", b"\r")
        terminal.expect("No eligible corrections.", after=modal)
        terminal.send(b"\r")
        terminal.expect("count 2 is below the demand floor of 4.", after=modal)
        back = terminal.send(b"\x1b")
        terminal.expect("Selected Rejected resize:web:count:2", after=back)
        terminal.send(b"q")
        assert terminal.wait_for_exit() == 0
        terminal.record("corrections-floors-and-return")
    finally:
        terminal.close()


@pytest.mark.parametrize("width", [80, 120])
def test_tui_at_real_terminal_width(width, tmp_path):
    saved = tmp_path / "saved-review.yaml"
    terminal = TerminalRun(
        [str(EXAMPLES / "head-saved.yaml"), "--base", str(EXAMPLES / "base.yaml"), "--no-color"], width
    )
    try:
        terminal.expect("140.16 USD/month")
        cost = terminal.send(b"3")
        terminal.expect("Priced subtotal: $715.75", after=cost)
        terminal.expect("Priced subtotal change: $140.16", after=terminal.send(b"\r"))
        terminal.expect("Selected Monthly total: Unknown", after=terminal.send(b"\x1b"))
        terminal.expect("[1 Changes]", after=terminal.send(b"1"))
        terminal.expect("Search rows", after=terminal.send(b"/"))
        terminal.expect("Before: 2", after=terminal.send(b"web.config.count\r"))
        terminal.expect("After: 4")
        resize_to = 120 if width == 80 else 80
        resize_start = len(terminal.raw)
        terminal.resize(resize_to)
        terminal.expect("Resource web", after=resize_start)
        terminal.expect("Selected web.config.count", after=terminal.send(b"\x1b"))
        last_keys = terminal.send(b"5")
        terminal.expect("No preview evidence was supplied.", after=last_keys)
        if width == 120:
            terminal.expect("Save architecture as", after=terminal.send(b"s"))
            terminal.expect("Saved saved-review.yaml", after=terminal.send(os.fsencode(saved) + b"\r"))
            assert ArchSpec.from_file(saved) == ArchSpec.from_file(EXAMPLES / "head-saved.yaml")
        terminal.expect("Chat unavailable.", after=terminal.send(b"6"))
        terminal.send(b"q")
        assert terminal.wait_for_exit() == 0
        assert b"\x1b[38;" not in terminal.raw
        assert b"\x1b[48;" not in terminal.raw
    finally:
        terminal.record(f"terminal-{width}-columns")
        terminal.close()
    if width == 120:
        reopened = TerminalRun([str(saved)], width)
        try:
            reopened.expect("No comparison baseline was supplied.")
            reopened.send(b"q")
            assert reopened.wait_for_exit() == 0
        finally:
            reopened.record("terminal-open-saved-copy")
            reopened.close()


def test_missing_current_and_baseline_fail_at_entry_point(tmp_path):
    for args, message in [
        ([str(tmp_path / "missing.yaml")], "Current architecture file was not found."),
        ([str(EXAMPLES / "head-saved.yaml"), "--base", str(tmp_path / "missing.yaml")], "Baseline file was not found."),
    ]:
        terminal = TerminalRun(args, 80)
        try:
            terminal.expect(message)
            assert terminal.wait_for_exit() == 2
        finally:
            terminal.close()


def test_calm_import_view_shows_retained_deployment_relationship():
    fixtures = EXAMPLES.parents[0].parent / "packages/core/tests/fixtures/calm-import"
    terminal = TerminalRun(
        [
            "--import-calm",
            str(fixtures / "signup.filled.json"),
            "--schema-map",
            str(fixtures / "mapping.json"),
            "--mapping",
            str(fixtures / "sku-map.json"),
            "--no-color",
        ],
        120,
    )
    try:
        terminal.expect("9 CALM import")
        report = terminal.send(b"9")
        terminal.expect("5 source nodes · 4 source relationships", after=report)
        terminal.expect("deployed-in-k8s-cluster · deployed-in", after=report)
        terminal.send(b"q")
        assert terminal.wait_for_exit() in (0, 1)
        terminal.record("calm-import-deployment")
    finally:
        terminal.close()
