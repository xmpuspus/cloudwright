"""SVG/PNG rendering pipeline via D2 or Mermaid CLI binaries."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_D2_MISSING = "D2 binary not installed. Install: curl -fsSL https://d2lang.com/install.sh | sh"

_THEME_MAP = {
    "dark": "200",
    "light": "0",
    "cool": "1",
    "mixed": "3",
    "earth": "4",
    "elegant": "5",
}


def _error_comment(tool: str, stderr: str) -> str:
    # The tool repeats text from the spec, and "--" could close the comment.
    return f"<!-- {tool} render error: {re.sub('--+', '-', stderr.strip())} -->"


class D2Error(RuntimeError):
    """D2 is missing, failed or ran out of time. ``detail`` is the error text of a D2 run."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail

    @property
    def timed_out(self) -> bool:
        return isinstance(self.__cause__, subprocess.TimeoutExpired)


def _run_d2(source: str, kind: str, theme: str, layout: str, timeout: int) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "arch.d2"
        out = Path(tmp) / f"arch.{kind}"
        src.write_text(source)

        command = ["d2", f"--theme={_THEME_MAP.get(theme, '200')}", f"--layout={layout}", str(src), str(out)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
            if result.returncode == 0:
                return out.read_bytes()
            cause, detail = None, result.stderr.strip()
        except subprocess.TimeoutExpired as exc:
            cause, detail = exc, f"timed out after {timeout} seconds"
        except OSError as exc:
            # D2 did not start, or it did not write a file.
            cause, detail = exc, exc.strerror or str(exc)
        raise D2Error(f"D2 render failed: {detail}", detail) from cause


class DiagramRenderer:
    @staticmethod
    def is_available() -> bool:
        return shutil.which("d2") is not None

    def render_svg(self, spec: ArchSpec, *, theme: str = "dark", layout: str = "dagre", strict: bool = False) -> str:
        """Render SVG.

        A missing D2 or a failed run gives a comment and the D2 source, or raises ``D2Error`` if ``strict``.
        A timeout always raises ``D2Error``.
        """
        from cloudwright.exporter.d2 import render as d2_render

        d2_source = d2_render(spec)

        try:
            if not DiagramRenderer.is_available():
                raise D2Error(_D2_MISSING)
            try:
                svg = _run_d2(d2_source, "svg", theme, layout, timeout=30)
            except D2Error as first:
                # D2 fetches each icon from an outside site, which can refuse the request.
                try:
                    svg = _run_d2(d2_render(spec, show_icons=False), "svg", theme, layout, timeout=30)
                except D2Error as second:
                    # A timeout fails the export, so keep the error that reports one.
                    raise first if first.timed_out else second
        except D2Error as exc:
            if strict or exc.timed_out:
                raise
            # Return D2 source with error info so callers can debug
            comment = _error_comment("D2", exc.detail) if exc.detail else f"<!-- {exc} -->"
            return f"{comment}\n{d2_source}"

        return svg.decode()

    def render_png(self, spec: ArchSpec, *, theme: str = "dark", layout: str = "dagre") -> bytes:
        from cloudwright.exporter.d2 import render as d2_render

        if not DiagramRenderer.is_available():
            raise D2Error(_D2_MISSING)

        # Icons fetch from Terrastruct CDN which is unreliable; skip for PNG
        d2_source = d2_render(spec, show_icons=False)

        # PNG rendering downloads Chromium on first run — allow up to 5 min
        return _run_d2(d2_source, "png", theme, layout, timeout=300)

    def render_svg_fallback(self, spec: ArchSpec) -> str:
        """Fallback: render via mmdc (Mermaid CLI) when D2 is unavailable."""
        if not shutil.which("mmdc"):
            from cloudwright.exporter.mermaid import render as mermaid_render

            return f"<!-- mmdc (mermaid-cli) not installed -->\n{mermaid_render(spec)}"

        from cloudwright.exporter.mermaid import render as mermaid_render

        mmd_source = mermaid_render(spec)

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "arch.mmd"
            out = Path(tmp) / "arch.svg"
            src.write_text(mmd_source)

            result = subprocess.run(
                ["mmdc", "-i", str(src), "-o", str(out)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                return f"{_error_comment('mmdc', result.stderr)}\n{mmd_source}"

            return out.read_text()
