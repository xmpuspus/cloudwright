from __future__ import annotations

import sys

import pytest
from action_harness import ACTIONS


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.syspath_prepend(str(ACTIONS / "cloudwright-pr-comment"))
    import action_runtime

    return action_runtime


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_child_output_limit_stops_a_running_process(runtime, stream):
    code = (
        f"import sys, time; sys.{stream}.buffer.write(b'x' * {runtime.LIMIT + 1}); sys.{stream}.flush(); time.sleep(60)"
    )
    with pytest.raises(runtime.ReviewError, match="exceeded the 2 MB output limit"):
        runtime._run([sys.executable, "-c", code], timeout=4)


def test_child_reads_input_and_returns_both_outputs(runtime):
    script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write('diagnostic')"
    result = runtime._run([sys.executable, "-c", script], stdin=b"request")
    assert (result.returncode, result.stdout, result.stderr) == (0, b"request", b"diagnostic")


def test_child_timeout_stays_distinct_from_the_output_limit(runtime):
    with pytest.raises(runtime.ReviewError, match="timed out"):
        runtime._run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)
