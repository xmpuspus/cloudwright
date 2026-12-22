"""Exercise the release gate's refusal and partial-publication paths."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from tarfile import LNKTYPE, TarFile, TarInfo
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
        sdists = self.candidate / "sdists"
        sdists.mkdir()
        for name in release_wheels.PACKAGES:
            identifier = f"{name.replace('-', '_')}-{VERSION}"
            (wheels / f"{identifier}-py3-none-any.whl").write_text(name, encoding="utf-8")
            (sdists / f"{identifier}.tar.gz").write_text(name, encoding="utf-8")
        self.paths = release_wheels.wheel_paths(self.candidate, VERSION)
        self.sdists = release_wheels.sdist_paths(self.candidate, VERSION, required=True)
        self.digests = {
            path.name: release_wheels.sha256(path) for path in (*self.paths.values(), *self.sdists.values())
        }

    def pypi_record(self, name: str, *, wheel: bool = True, sdist: bool = True) -> dict:
        files = []
        if wheel:
            files.append((self.paths[name], "bdist_wheel"))
        if sdist:
            files.append((self.sdists[name], "sdist"))
        return {
            "info": {"name": name, "version": VERSION},
            "urls": [
                {
                    "filename": path.name,
                    "packagetype": packagetype,
                    "yanked": False,
                    "digests": {"sha256": release_wheels.sha256(path)},
                }
                for path, packagetype in files
            ],
        }

    def test_changed_bytes_or_revision_reject_the_artifact(self) -> None:
        manifest = release_wheels.candidate_manifest(self.paths, VERSION, REVISION, sdists=self.sdists)
        (self.candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(
            release_wheels.verify_candidate(self.candidate, VERSION, REVISION), (self.paths, self.sdists, self.digests)
        )
        with self.assertRaisesRegex(ValueError, "differ from the tested manifest"):
            release_wheels.verify_candidate(self.candidate, VERSION, "2" * 40)
        self.paths["cloudwright-ai-web"].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differ from the tested manifest"):
            release_wheels.verify_candidate(self.candidate, VERSION, REVISION)
        self.paths["cloudwright-ai-web"].write_text("cloudwright-ai-web", encoding="utf-8")
        self.sdists["cloudwright-ai-web"].write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "differ from the tested manifest"):
            release_wheels.verify_candidate(self.candidate, VERSION, REVISION, require_sdists=True)

    def test_extra_wheel_rejects_the_artifact(self) -> None:
        (self.candidate / "wheels" / "unreviewed.whl").touch()
        with self.assertRaisesRegex(ValueError, "exactly the four Cloudwright wheels"):
            release_wheels.wheel_paths(self.candidate, VERSION)

    def test_archive_change_during_inspection_prevents_manifest(self) -> None:
        def inspect(name, version, path, frontend):
            if name == "cloudwright-ai-web":
                path.write_bytes(b"new candidate bytes")

        with (
            patch.object(release_wheels, "inspect_archive", side_effect=inspect),
            patch.object(release_wheels, "inspect_sdist"),
            self.assertRaisesRegex(ValueError, "changed during archive inspection"),
        ):
            release_wheels.record_candidate(self.candidate, VERSION, REVISION, self.candidate, require_sdists=True)
        self.assertFalse((self.candidate / "manifest.json").exists())

    def test_missing_sdist_rejects_the_release_artifact(self) -> None:
        self.sdists["cloudwright-ai-web"].unlink()
        with self.assertRaisesRegex(ValueError, "exactly the four Cloudwright source distributions"):
            release_wheels.sdist_paths(self.candidate, VERSION, required=True)

    def test_missing_sdist_directory_rejects_the_release_artifact(self) -> None:
        empty = self.candidate / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(ValueError, "exactly the four Cloudwright source distributions"):
            release_wheels.sdist_paths(empty, VERSION, required=True)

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

    def write_sdist(
        self,
        name: str,
        extra: str | None = None,
        *,
        build_config: bytes | None = None,
        extra_is_link: bool = False,
        description: str = "Description",
    ) -> Path:
        path = self.sdists[name]
        root = path.name.removesuffix(".tar.gz")
        metadata = f"Name: {name}\nVersion: {VERSION}\n\n{description}\n".encode()
        files = dict.fromkeys(release_wheels.PACKAGES[name], b"contents")
        files["pyproject.toml"] = (
            b'[build-system]\nbuild-backend = "hatchling.build"\nrequires = ["hatchling"]\n'
            if build_config is None
            else build_config
        )
        files["PKG-INFO"] = metadata
        if extra and not extra_is_link:
            files[extra] = b"generated"
        with TarFile.open(path, "w:gz") as archive:
            for filename, data in files.items():
                entry = TarInfo(f"{root}/{filename}")
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
            if extra and extra_is_link:
                link = TarInfo(f"{root}/{extra}")
                link.type = LNKTYPE
                link.linkname = f"{root}/cloudwright_web/static/index.html"
                archive.addfile(link)
        return path

    def test_stale_frontend_rejects_the_web_source_distribution(self) -> None:
        name = "cloudwright-ai-web"
        path = self.write_sdist(name)
        release_wheels.inspect_sdist(name, VERSION, path, {"index.html": b"contents"})
        with self.assertRaisesRegex(ValueError, "static assets differ"):
            release_wheels.inspect_sdist(name, VERSION, path, {"index.html": b"new"})

    def test_source_distribution_rejects_invalid_build_configuration(self) -> None:
        name = "cloudwright-ai-web"
        for config in (b"[invalid", b'[build-system]\nbuild-backend = "hatchling.build"\nrequires = 42\n'):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "pyproject.toml"):
                path = self.write_sdist(name, build_config=config)
                release_wheels.inspect_sdist(name, VERSION, path, {"index.html": b"contents"})

    def test_source_distribution_needs_the_exact_registry_owner_name(self) -> None:
        name = "cloudwright-ai-mcp"
        for description, valid in ((f"mcp-name: {release_wheels.MCP_NAME}", True), ("mcp-name: other/name", False)):
            for ending in ("", ".", "-extra"):
                with self.subTest(description=description, ending=ending):
                    path = self.write_sdist(name, description=description + ending)
                    if valid and not ending:
                        release_wheels.inspect_sdist(name, VERSION, path, {})
                        continue
                    with self.assertRaisesRegex(ValueError, "package ownership marker"):
                        release_wheels.inspect_sdist(name, VERSION, path, {})

    def test_wheel_metadata_needs_the_exact_registry_owner_name(self) -> None:
        name = "cloudwright-ai-mcp"
        path = self.paths[name]
        for description, valid in (
            (f"mcp-name: {release_wheels.MCP_NAME}", True),
            ("No owner name", False),
            ("mcp-name: io.github.other/cloudwright", False),
        ):
            with ZipFile(path, "w") as archive:
                for filename in release_wheels.PACKAGES[name]:
                    archive.writestr(filename, b"contents")
                metadata = f"Name: {name}\nVersion: {VERSION}\n\n{description}\n"
                archive.writestr(f"cloudwright_ai_mcp-{VERSION}.dist-info/METADATA", metadata)
            with self.subTest(description=description):
                if valid:
                    release_wheels.inspect_archive(name, VERSION, path, {})
                    continue
                with self.assertRaisesRegex(ValueError, "package ownership marker"):
                    release_wheels.inspect_archive(name, VERSION, path, {})

    def test_inspect_compares_the_owner_name_with_server_json(self) -> None:
        server = self.candidate / "server.json"
        arguments = ["release_wheels.py", "inspect", "--version", VERSION, "--revision", REVISION]
        arguments += ["--frontend", str(self.candidate), "--server", str(server), str(self.candidate)]
        for owner, valid in ((release_wheels.MCP_NAME, True), ("io.github.other/cloudwright", False)):
            server.write_text(json.dumps({"name": owner}), encoding="utf-8")
            with (
                self.subTest(owner=owner),
                patch.object(release_wheels.sys, "argv", arguments),
                patch.object(release_wheels, "record_candidate") as record,
            ):
                if valid:
                    release_wheels.main()
                    record.assert_called_once()
                    continue
                with self.assertRaisesRegex(ValueError, "server.json names io.github.other/cloudwright"):
                    release_wheels.main()
                record.assert_not_called()

    def test_web_source_distribution_excludes_generated_frontend_files(self) -> None:
        name = "cloudwright-ai-web"
        for entry, is_link in (
            ("frontend/node_modules/react/package.json", False),
            ("frontend/dist/index.html", False),
            ("frontend/dist/index.html", True),
        ):
            with self.subTest(entry=entry, is_link=is_link):
                path = self.write_sdist(name, entry, extra_is_link=is_link)
                with self.assertRaisesRegex(ValueError, "includes frontend build dependencies or duplicate output"):
                    release_wheels.inspect_sdist(name, VERSION, path, {"index.html": b"contents"})

    def test_partial_pypi_release_stages_only_absent_files(self) -> None:
        pending = self.candidate / "pending"
        core = self.pypi_record("cloudwright-ai", sdist=False)
        web = self.pypi_record("cloudwright-ai-web")
        mcp = self.pypi_record("cloudwright-ai-mcp", wheel=False)
        with patch.object(release_wheels, "fetch_record", side_effect=[core, None, web, mcp]):
            release_wheels.reconcile_pypi(self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests)
        files = [
            self.sdists["cloudwright-ai"],
            self.paths["cloudwright-ai-cli"],
            self.sdists["cloudwright-ai-cli"],
            self.paths["cloudwright-ai-mcp"],
        ]
        self.assertEqual(
            {path.name: path.read_bytes() for path in pending.iterdir()},
            {path.name: path.read_bytes() for path in files},
        )

    def test_yanked_or_mismatched_pypi_record_never_stages_an_upload(self) -> None:
        pending = self.candidate / "pending"
        cli = self.pypi_record("cloudwright-ai-cli")
        for key, invalid in (("yanked", True), ("yanked", None), ("digests", {"sha256": "no-match"})):
            with self.subTest(field=key), patch.object(release_wheels, "fetch_record", side_effect=[None, cli]):
                cli["urls"][0][key] = invalid
                with self.assertRaisesRegex(ValueError, "does not match the tested wheel"):
                    release_wheels.reconcile_pypi(
                        self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests
                    )
                self.assertFalse(pending.exists())
                cli = self.pypi_record("cloudwright-ai-cli")

    def test_wrong_pypi_identity_or_unknown_file_never_stages_an_upload(self) -> None:
        pending = self.candidate / "pending"
        for change in (
            lambda record: record["info"].update(version="1.10.0"),
            lambda record: record["info"].update(name="cloudwright"),
            lambda record: record["urls"][0].update(packagetype="sdist"),
            lambda record: record["urls"].append({**record["urls"][0], "filename": "unreviewed.whl"}),
            lambda record: record["urls"].clear(),
            lambda record: record.update(urls=None),
        ):
            record = self.pypi_record("cloudwright-ai-cli")
            change(record)
            with (
                self.subTest(record=record),
                patch.object(release_wheels, "fetch_record", side_effect=[None, record]),
                self.assertRaises(ValueError),
            ):
                release_wheels.reconcile_pypi(
                    self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests
                )
            self.assertFalse(pending.exists())

    def test_pypi_cli_refuses_a_wheel_only_candidate_before_readback(self) -> None:
        candidate = self.candidate / "wheel-only"
        candidate.mkdir()
        (candidate / "wheels").symlink_to(self.candidate / "wheels", target_is_directory=True)
        pending = candidate / "pending"
        arguments = [
            "release_wheels.py",
            "pypi",
            "--version",
            VERSION,
            "--revision",
            REVISION,
            str(candidate),
            "--stage",
            str(pending),
        ]
        with (
            patch.object(release_wheels.sys, "argv", arguments),
            patch.object(release_wheels, "fetch_record") as fetch,
            self.assertRaisesRegex(ValueError, "exactly the four Cloudwright source distributions"),
        ):
            release_wheels.main()
        fetch.assert_not_called()
        self.assertFalse(pending.exists())

    def test_mismatched_source_never_stages_an_upload(self) -> None:
        pending = self.candidate / "pending"
        cli = self.pypi_record("cloudwright-ai-cli")
        cli["urls"][1]["digests"]["sha256"] = "no-match"
        with patch.object(release_wheels, "fetch_record", side_effect=[None, cli]):
            with self.assertRaisesRegex(ValueError, "does not match the tested source distribution"):
                release_wheels.reconcile_pypi(
                    self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests
                )
        self.assertFalse(pending.exists())

    def test_changed_candidate_leaves_no_staged_distributions(self) -> None:
        pending = self.candidate / "pending"
        self.sdists["cloudwright-ai-web"].write_bytes(b"changed source archive")
        with (
            patch.object(release_wheels, "fetch_record", return_value=None),
            self.assertRaisesRegex(ValueError, "differs from the tested manifest after staging"),
        ):
            release_wheels.reconcile_pypi(self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests)
        self.assertFalse(pending.exists())

    def test_public_install_requirements_pin_four_verified_hashes(self) -> None:
        requirements = self.candidate / "public-wheels.txt"
        with patch.object(release_wheels, "fetch_record", side_effect=[self.pypi_record(name) for name in self.paths]):
            release_wheels.reconcile_pypi(
                self.paths, VERSION, None, requirements, sdists=self.sdists, digests=self.digests
            )
        self.assertEqual(
            requirements.read_text(encoding="utf-8").splitlines(),
            [f"{name}=={VERSION} --hash=sha256:{release_wheels.sha256(path)}" for name, path in self.paths.items()],
        )

    def test_transient_readback_is_retried(self) -> None:
        url = "https://pypi.org/pypi/cloudwright-ai/1.11.0/json"
        error = HTTPError(url, 503, "temporarily unavailable", None, None)
        failures = [error, IncompleteRead(b"", 32), RemoteDisconnected(), ConnectionResetError()]
        for waiting in (True, False):
            attempts = [*failures, io.BytesIO(b'{"record": true}')]
            with (
                self.subTest(waiting=waiting),
                patch.object(release_wheels.time, "sleep"),
                patch.object(release_wheels, "urlopen", side_effect=attempts) as fetch,
            ):
                self.assertEqual(release_wheels.fetch_record(url, wait_for_version=waiting), {"record": True})
                self.assertEqual(fetch.call_count, len(attempts))

    def test_exhausted_pypi_readback_cannot_stage_an_upload(self) -> None:
        pending = self.candidate / "pending"
        with (
            patch.object(release_wheels.time, "sleep"),
            patch.object(release_wheels, "urlopen", side_effect=IncompleteRead(b"", 32)),
            self.assertRaises(IncompleteRead),
        ):
            release_wheels.reconcile_pypi(self.paths, VERSION, pending, None, sdists=self.sdists, digests=self.digests)
        self.assertFalse(pending.exists())

    def test_exhausted_server_errors_are_not_an_absent_version(self) -> None:
        error = HTTPError("https://pypi.org/pypi/cloudwright-ai/1.11.0/json", 503, "unavailable", None, None)
        with (
            patch.object(release_wheels.time, "sleep"),
            patch.object(release_wheels, "urlopen", side_effect=error),
            self.assertRaises(HTTPError),
        ):
            release_wheels.fetch_record(error.url, wait_for_version=False)

    def test_non_object_response_is_not_an_absent_version(self) -> None:
        url = "https://pypi.org/pypi/cloudwright-ai/1.11.0/json"
        with (
            patch.object(release_wheels, "urlopen", return_value=io.BytesIO(b"null")),
            self.assertRaisesRegex(ValueError, "Expected an object"),
        ):
            release_wheels.fetch_record(url, wait_for_version=False)

    def test_public_readback_waits_at_least_two_minutes_for_a_partial_record(self) -> None:
        name = "cloudwright-ai"
        url = f"https://pypi.org/pypi/{name}/{VERSION}/json"
        partial = self.pypi_record(name, sdist=False)
        complete = self.pypi_record(name)
        filenames = frozenset(entry["filename"] for entry in complete["urls"])
        attempts = [io.BytesIO(json.dumps(record).encode()) for record in [partial] * 7 + [complete]]
        with (
            patch.object(release_wheels.time, "sleep") as sleep,
            patch.object(release_wheels, "urlopen", side_effect=attempts),
        ):
            self.assertEqual(release_wheels.fetch_record(url, wait_for_version=True, filenames=filenames), complete)
        self.assertGreaterEqual(sum(call.args[0] for call in sleep.call_args_list), 120)

    def test_registry_requires_active_exact_package_and_version(self) -> None:
        metadata = self.candidate / "server.json"
        server = {
            "name": release_wheels.MCP_NAME,
            "version": VERSION,
            "packages": [
                {
                    "identifier": "cloudwright-ai-mcp",
                    "registryType": "pypi",
                    "registryBaseUrl": "https://pypi.org",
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
            official = record["_meta"]["io.modelcontextprotocol.registry/official"]
            official["status"] = "deprecated"
            with self.assertRaisesRegex(ValueError, "does not match"):
                release_wheels.reconcile_registry(VERSION, metadata, None)
            official["status"] = "active"
            server["packages"][0]["transport"]["type"] = "streamable-http"
            with self.assertRaisesRegex(ValueError, "does not match"):
                release_wheels.reconcile_registry(VERSION, metadata, None)
        package = server["packages"][0]
        bad_package = {**package, "transport": {"type": "stdio"}, "registryBaseUrl": "https://example.org"}
        with patch.object(release_wheels, "fetch_record", return_value=None) as fetch:
            for packages, message in (([], "must describe one"), ([bad_package], "does not describe")):
                metadata.write_text(json.dumps({**server, "packages": packages}), encoding="utf-8")
                with self.subTest(packages=packages), self.assertRaisesRegex(ValueError, message):
                    release_wheels.reconcile_registry(VERSION, metadata, check)
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
