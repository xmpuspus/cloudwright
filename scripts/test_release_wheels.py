"""Exercise the release gate's refusal and partial-publication paths."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import release_wheels

VERSION = "1.11.0"
REVISION = "1" * 40


class ReleaseWheelsTest(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory(prefix="cloudwright-release-test-")
        self.addCleanup(root.cleanup)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.candidate = Path(root.name)
        wheels = self.candidate / "wheels"
        wheels.mkdir()
        for name in release_wheels.PACKAGES:
            (wheels / f"{name.replace('-', '_')}-{VERSION}-py3-none-any.whl").write_text(name, encoding="utf-8")
        self.paths = release_wheels.wheel_paths(self.candidate, VERSION)

    def pypi_record(self, name: str) -> dict:
        path = self.paths[name]
        return {
            "info": {"name": name, "version": VERSION},
            "urls": [
                {
                    "filename": path.name,
                    "packagetype": "bdist_wheel",
                    "yanked": False,
                    "digests": {"sha256": release_wheels.sha256(path)},
                }
            ],
        }

    def test_changed_bytes_or_revision_reject_the_artifact(self) -> None:
        manifest = release_wheels.candidate_manifest(self.paths, VERSION, REVISION)
        (self.candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(release_wheels.verify_candidate(self.candidate, VERSION, REVISION), self.paths)
        with self.assertRaisesRegex(ValueError, "differ from the tested manifest"):
            release_wheels.verify_candidate(self.candidate, VERSION, "2" * 40)
        self.paths["cloudwright-ai-web"].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differ from the tested manifest"):
            release_wheels.verify_candidate(self.candidate, VERSION, REVISION)

    def test_extra_wheel_rejects_the_artifact(self) -> None:
        (self.candidate / "wheels" / "unreviewed.whl").touch()
        with self.assertRaisesRegex(ValueError, "exactly the four Cloudwright wheels"):
            release_wheels.wheel_paths(self.candidate, VERSION)

    def test_stale_frontend_rejects_the_web_wheel(self) -> None:
        name = "cloudwright-ai-web"
        path = self.paths[name]
        with ZipFile(path, "w") as archive:
            for filename in release_wheels.PACKAGES[name]:
                archive.writestr(filename, b"contents")
            metadata = f"Name: {name}\nVersion: {VERSION}\n\nDescription\n"
            archive.writestr(f"cloudwright_ai_web-{VERSION}.dist-info/METADATA", metadata)
        release_wheels.inspect_archive(name, VERSION, path, {"index.html": b"contents"})
        with self.assertRaisesRegex(ValueError, "static assets differ"):
            release_wheels.inspect_archive(name, VERSION, path, {"index.html": b"new"})

    def test_partial_pypi_release_stages_only_absent_wheels(self) -> None:
        pending = self.candidate / "pending"
        core = self.pypi_record("cloudwright-ai")
        web = self.pypi_record("cloudwright-ai-web")
        with patch.object(release_wheels, "fetch_record", side_effect=[core, None, web, None]):
            release_wheels.reconcile_pypi(self.paths, VERSION, pending, None)
        self.assertEqual(
            {path.name: path.read_bytes() for path in pending.iterdir()},
            {path.name: path.read_bytes() for name, path in self.paths.items() if name.endswith(("-cli", "-mcp"))},
        )

    def test_yanked_or_mismatched_pypi_record_never_stages_an_upload(self) -> None:
        pending = self.candidate / "pending"
        cli = self.pypi_record("cloudwright-ai-cli")
        for key, invalid in (("yanked", True), ("digests", {"sha256": "no-match"})):
            with self.subTest(field=key), patch.object(release_wheels, "fetch_record", side_effect=[None, cli]):
                cli["urls"][0][key] = invalid
                with self.assertRaisesRegex(ValueError, "does not match the tested wheel"):
                    release_wheels.reconcile_pypi(self.paths, VERSION, pending, None)
                self.assertFalse(pending.exists())
                cli = self.pypi_record("cloudwright-ai-cli")

    def test_public_install_requirements_pin_four_verified_hashes(self) -> None:
        requirements = self.candidate / "public-wheels.txt"
        with patch.object(release_wheels, "fetch_record", side_effect=[self.pypi_record(name) for name in self.paths]):
            release_wheels.reconcile_pypi(self.paths, VERSION, None, requirements)
        self.assertEqual(
            requirements.read_text(encoding="utf-8").splitlines(),
            [f"{name}=={VERSION} --hash=sha256:{release_wheels.sha256(path)}" for name, path in self.paths.items()],
        )

    def test_transient_readback_is_retried(self) -> None:
        url = "https://pypi.org/pypi/cloudwright-ai/1.11.0/json"
        error = HTTPError(url, 503, "temporarily unavailable", None, None)
        with (
            patch.object(release_wheels.time, "sleep"),
            patch.object(release_wheels, "urlopen", side_effect=[error, io.BytesIO(b'{"record": true}')]) as fetch,
        ):
            self.assertEqual(release_wheels.fetch_record(url, wait_for_version=True), {"record": True})
        self.assertEqual(fetch.call_count, 2)

    def test_registry_requires_active_exact_package_and_version(self) -> None:
        metadata = self.candidate / "server.json"
        server = {
            "name": release_wheels.MCP_NAME,
            "version": VERSION,
            "packages": [
                {
                    "identifier": "cloudwright-ai-mcp",
                    "registryType": "pypi",
                    "version": VERSION,
                    "transport": {"type": "stdio"},
                }
            ],
        }
        metadata.write_text(json.dumps(server), encoding="utf-8")
        check = self.candidate / "registry-state"
        with patch.object(release_wheels, "fetch_record", return_value=None):
            release_wheels.reconcile_registry(VERSION, metadata, check)
            self.assertEqual(check.read_text(encoding="utf-8"), "missing\n")
            with self.assertRaisesRegex(ValueError, "Missing public MCP Registry version"):
                release_wheels.reconcile_registry(VERSION, metadata, None)
        record = {"server": server, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}
        with patch.object(release_wheels, "fetch_record", return_value=record):
            release_wheels.reconcile_registry(VERSION, metadata, check)
            self.assertEqual(check.read_text(encoding="utf-8"), "matched\n")
            server["packages"][0]["transport"]["type"] = "streamable-http"
            with self.assertRaisesRegex(ValueError, "does not match"):
                release_wheels.reconcile_registry(VERSION, metadata, None)


if __name__ == "__main__":
    unittest.main()
