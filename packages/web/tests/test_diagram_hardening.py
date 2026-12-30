"""``/api/diagram`` hardening.

Audit findings fixed here:
1. HIGH — the D2 subprocess render (up to 300s for PNG) ran synchronously on
   the event loop, blocking every other request. Must go through
   ``asyncio.to_thread`` the same way ``routers/plan.py`` already does.
2. HIGH/MEDIUM — the handler read ``data["spec"]`` off a raw ``request.json()``
   with no request model, so a missing ``spec`` key or malformed spec content
   raised an unhandled exception -> 500 instead of a 4xx.
"""

from __future__ import annotations

import asyncio
import inspect
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from cloudwright_web.app import app

    return TestClient(app)


def _spec(n_components: int = 2) -> dict:
    return {
        "name": "Test",
        "provider": "aws",
        "region": "us-east-1",
        "components": [
            {
                "id": f"c{i}",
                "service": "lambda",
                "provider": "aws",
                "label": f"L{i}",
                "tier": 2,
                "description": "",
                "config": {},
            }
            for i in range(n_components)
        ],
    }


class TestDiagramRendersOffTheEventLoop:
    def test_diagram_router_uses_asyncio_to_thread(self):
        from cloudwright_web.routers import diagram as diagram_router

        src = inspect.getsource(diagram_router)
        assert "asyncio.to_thread" in src, (
            "diagram render must run via asyncio.to_thread, matching routers/plan.py, "
            "so the D2 subprocess (up to 300s) doesn't block the event loop"
        )

    def test_render_svg_success(self, client):
        with patch("cloudwright.exporter.renderer.DiagramRenderer.render_svg", return_value="<svg>ok</svg>"):
            resp = client.post("/api/diagram", json={"spec": _spec(), "format": "svg"})
        assert resp.status_code == 200
        assert "svg" in resp.headers.get("content-type", "")

    def test_render_png_success(self, client):
        with patch("cloudwright.exporter.renderer.DiagramRenderer.render_png", return_value=b"\x89PNG"):
            resp = client.post("/api/diagram", json={"spec": _spec(), "format": "png"})
        assert resp.status_code == 200
        assert resp.headers.get("content-type") == "image/png"


class TestDiagramBadBodyIsNotA500:
    def test_missing_spec_key_is_4xx_not_500(self, client):
        resp = client.post("/api/diagram", json={})
        assert resp.status_code != 500
        assert 400 <= resp.status_code < 500

    def test_non_dict_spec_is_4xx_not_500(self, client):
        resp = client.post("/api/diagram", json={"spec": "not-a-dict"})
        assert resp.status_code != 500
        assert 400 <= resp.status_code < 500

    def test_structurally_invalid_spec_is_4xx_not_500(self, client):
        resp = client.post("/api/diagram", json={"spec": {"components": "not-a-list"}})
        assert resp.status_code != 500
        assert 400 <= resp.status_code < 500

    def test_render_failure_is_a_structured_response_not_a_bare_crash(self, client):
        """A renderer-side RuntimeError (e.g. D2 missing) is a real server-side
        failure (legitimately 5xx), but it must be a structured JSON error
        response from our own except-block, not an unhandled traceback."""
        with patch(
            "cloudwright.exporter.renderer.DiagramRenderer.render_png",
            side_effect=RuntimeError("D2 binary not installed"),
        ):
            resp = client.post("/api/diagram", json={"spec": _spec(), "format": "png"})
        assert resp.status_code == 500
        data = resp.json()
        assert "message" in data
        assert "suggestion" in data


def _fake_d2(returncode):
    def run(command, **kwargs):
        if returncode == 0:
            Path(command[-1]).write_text("<svg>drawn</svg>")
        return subprocess.CompletedProcess(command, returncode, "", "d2 broke")

    return run


class TestDiagramReportsAD2Failure:
    def _post(self, client, fmt="svg"):
        return client.post("/api/diagram", json={"spec": _spec(), "format": fmt})

    def test_missing_d2_is_a_502(self, client):
        with patch("shutil.which", return_value=None):
            resp = self._post(client)
        assert resp.status_code == 502
        assert resp.json()["code"] == "render_failed"
        assert "D2 binary not installed" in resp.json()["message"]

    @pytest.mark.parametrize("fmt", ["svg", "png"])
    def test_failed_d2_is_a_502(self, client, fmt):
        with patch("shutil.which", return_value="/fake/d2"), patch("subprocess.run", _fake_d2(1)):
            resp = self._post(client, fmt)
        assert resp.status_code == 502
        assert resp.headers.get("content-type") == "application/json"
        assert "d2 broke" in resp.json()["message"]

    @pytest.mark.parametrize("route", ["/api/export", "/api/download"])
    def test_failed_d2_export_is_a_502(self, client, route):
        with patch("shutil.which", return_value="/fake/d2"), patch("subprocess.run", _fake_d2(1)):
            resp = client.post(route, json={"spec": _spec(), "format": "svg"})
        assert resp.status_code == 502
        assert resp.json()["code"] == "render_failed"
        assert "d2 broke" in resp.json()["message"]

    def test_a_downloaded_compliance_report_is_a_markdown_file(self, client):
        resp = client.post("/api/download", json={"spec": _spec(), "format": "compliance"})
        assert resp.headers["content-disposition"].endswith(".md")

    def test_a_downloaded_c4_diagram_is_a_d2_file(self, client):
        resp = client.post("/api/download", json={"spec": _spec(), "format": "c4"})
        assert resp.headers["content-disposition"].endswith(".d2")

    def test_good_d2_returns_the_diagram(self, client):
        with patch("shutil.which", return_value="/fake/d2"), patch("subprocess.run", _fake_d2(0)):
            resp = self._post(client)
        assert resp.status_code == 200
        assert resp.text == "<svg>drawn</svg>"


class TestDownload:
    @pytest.mark.parametrize(("name", "filename"), [("東京", "architecture"), ("Shop 東京", "shop---")])
    def test_a_name_in_any_script_downloads(self, client, name, filename):
        resp = client.post("/api/download", json={"spec": {**_spec(), "name": name}, "format": "terraform"})

        assert resp.status_code == 200
        assert resp.headers["content-disposition"] == f"attachment; filename={filename}.tf"

    def test_the_export_runs_off_the_event_loop(self, client):
        def export(spec, fmt, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return "in a thread"
            return "on the event loop"

        with patch("cloudwright_web.routers.export.export_spec", export):
            resp = client.post("/api/download", json={"spec": _spec(), "format": "svg"})

        assert resp.text == "in a thread"
