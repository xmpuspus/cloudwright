"""Use deterministic GitHub/PyPI receipts to test the public upgrade inputs."""

import hashlib
import json
import shutil
import sys
import unittest
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import public_upgrade_wheels as upgrade
import rehearse_major_upgrade as rehearsal
import release_wheels
from release_wheels import PACKAGES, candidate_manifest

SHA = "a" * 40
ARTIFACT = "cloudwright-ci-distributions-124-2"


class PublicUpgradeTest(unittest.TestCase):
    def test_candidate_rehearsal_checks_the_target_revision_before_upload(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "evidence"
            evidence.mkdir()
            (evidence / "legacy-public-wheels.txt").write_text("legacy hashes", encoding="utf-8")
            candidate = root / "candidate"
            (candidate / "wheels").mkdir(parents=True)
            (candidate / "sdists").mkdir()
            wheels = self.write_wheels(candidate / "wheels", upgrade.CURRENT)
            sdists = {}
            for name in wheels:
                path = candidate / "sdists" / f"{name.replace('-', '_')}-{upgrade.CURRENT}.tar.gz"
                path.write_text(name, encoding="utf-8")
                sdists[name] = path
            manifest = candidate_manifest(wheels, upgrade.CURRENT, SHA, sdists=sdists)
            (candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with patch.object(upgrade, "run_rehearsal") as run:
                with self.assertRaisesRegex(ValueError, "source revision"):
                    upgrade.check_candidate(root / "staging", evidence, candidate, "b" * 40)
                run.assert_not_called()
                upgrade.check_candidate(root / "staging", evidence, candidate, SHA)
                run.assert_called_once()
                _, local, directory, requirements = run.call_args.args
                self.assertFalse(run.call_args.kwargs["public"])
                self.assertEqual(upgrade.verified_wheels(requirements, directory, upgrade.CURRENT), wheels)
                self.assertEqual((local / "legacy-public-wheels.txt").read_text(), "legacy hashes")
                self.assertFalse((evidence / "current-public-wheels.txt").exists())

    def test_upload_requires_candidate_rehearsal_and_public_wheels_are_checked_again(self):
        workflow = (upgrade.ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        order = [
            workflow.index(step)
            for step in (
                "public_upgrade_wheels.py collect-legacy",
                "public_upgrade_wheels.py check-candidate",
                "pypa/gh-action-pypi-publish@",
                "public_upgrade_wheels.py rehearse",
            )
        ]
        self.assertEqual(order, sorted(order))

    def test_picks_exact_successful_tag_workflow_and_accepts_candidate_from_an_earlier_attempt(self):
        tag = f"{SHA}\trefs/tags/v1.14.0^{{}}\n"
        run = {
            "head_sha": SHA,
            "head_branch": "v1.14.0",
            "id": 124,
            "run_attempt": 3,
            "event": "push",
            "path": f"{upgrade.WORKFLOW}@refs/tags/v1.14.0",
            "status": "completed",
            "conclusion": "success",
        }
        workflows = json.dumps(
            {
                "total_count": 3,
                "workflow_runs": [
                    {**run, "id": 125, "head_sha": "b" * 40},
                    {**run, "id": 126, "head_branch": "v1.14.1"},
                    run,
                ],
            }
        )
        artifacts = json.dumps(
            {
                "total_count": 4,
                "artifacts": [
                    {"name": "cloudwright-ci-distributions-124-1", "expired": False},
                    {"name": ARTIFACT, "expired": False},
                    {"name": "cloudwright-ci-distributions-124-3", "expired": True},
                    {"name": "cloudwright-wheels-124-3", "expired": False},
                ],
            }
        )
        with patch.object(upgrade, "read_command", side_effect=[tag, workflows, artifacts]) as read:
            self.assertEqual(upgrade.release_run(), (SHA, 124, 3))
            self.assertEqual(upgrade.wheel_artifact(124, 3), ARTIFACT)
            self.assertIn("status=success", read.call_args_list[1].args[0][-1])

    def test_missing_legacy_attestation_fails_before_public_install(self):
        tag = f"{SHA}\trefs/tags/v1.14.0^{{}}\n"
        with patch.object(upgrade, "read_command", side_effect=[tag, '{"total_count":0,"workflow_runs":[]}']):
            with self.assertRaisesRegex(ValueError, "successful publication run"):
                upgrade.release_run()
        with patch.object(upgrade, "read_command", return_value='{"total_count":0,"artifacts":[]}'):
            with self.assertRaisesRegex(ValueError, "manifest artifact is unavailable"):
                upgrade.wheel_artifact(124, 3)

    def test_manifest_reconciliation_pins_the_legacy_public_requirements(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            staging, evidence = root / "staging", root / "evidence"
            wheels, sdists, manifest = self.write_legacy_artifact(staging)
            self.assertEqual(manifest["schema"], 2)
            self.assertEqual((len(manifest["wheels"]), len(manifest["sdists"])), (4, 4))
            records = self.public_records(wheels, sdists)

            def public_receipt(url, *, wait_for_version, filenames):
                record = records[url]
                self.assertTrue(wait_for_version)
                self.assertEqual(filenames, {item["filename"] for item in record["urls"]})
                return record

            with (
                patch.object(upgrade, "release_run", return_value=(SHA, 124, 3)),
                patch.object(upgrade, "wheel_artifact", return_value=ARTIFACT),
                patch.object(upgrade, "read_command") as read,
                patch.object(release_wheels, "fetch_record", side_effect=public_receipt) as fetch,
            ):
                upgrade.collect_legacy(staging, evidence)
            self.assertIn(ARTIFACT, read.call_args.args[0])
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(json.loads((evidence / "legacy-manifest.json").read_text()), manifest)
            requirements = evidence / "legacy-public-wheels.txt"
            self.assertEqual(len(requirements.read_text().splitlines()), 4)
            wheel_directory = staging / "legacy-artifact" / "wheels"
            self.assertEqual(upgrade.verified_wheels(requirements, wheel_directory, upgrade.LEGACY), wheels)

    def test_rejects_a_legacy_wheel_only_manifest_before_public_readback(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            staging, evidence = root / "staging", root / "evidence"
            self.write_legacy_artifact(staging, with_sdists=False)
            with (
                patch.object(upgrade, "release_run", return_value=(SHA, 124, 3)),
                patch.object(upgrade, "wheel_artifact", return_value=ARTIFACT),
                patch.object(upgrade, "read_command"),
                patch.object(release_wheels, "fetch_record") as fetch,
            ):
                with self.assertRaisesRegex(ValueError, "exactly the four Cloudwright source distributions"):
                    upgrade.collect_legacy(staging, evidence)
            fetch.assert_not_called()
            self.assertFalse((evidence / "legacy-public-wheels.txt").exists())

    def test_checks_legacy_source_digests_in_the_candidate_and_public_records(self):
        for changed in ("candidate", "public"):
            with self.subTest(changed=changed), TemporaryDirectory() as directory:
                root = Path(directory)
                staging, evidence = root / "staging", root / "evidence"
                wheels, sdists, _ = self.write_legacy_artifact(staging)
                records = self.public_records(wheels, sdists)
                if changed == "candidate":
                    sdists["cloudwright-ai-web"].write_bytes(b"changed bytes")
                    message = "differ from the tested manifest"
                else:
                    record = records[f"https://pypi.org/pypi/cloudwright-ai-web/{upgrade.LEGACY}/json"]
                    record["urls"][1]["digests"]["sha256"] = "0" * 64
                    message = "does not match the tested source distribution"
                with (
                    patch.object(upgrade, "release_run", return_value=(SHA, 124, 3)),
                    patch.object(upgrade, "wheel_artifact", return_value=ARTIFACT),
                    patch.object(upgrade, "read_command"),
                    patch.object(release_wheels, "fetch_record", side_effect=lambda url, **kwargs: records[url]),
                ):
                    with self.assertRaisesRegex(ValueError, message):
                        upgrade.collect_legacy(staging, evidence)
                self.assertFalse((evidence / "legacy-public-wheels.txt").exists())

    def test_mcp_wheel_metadata_rejects_a_mixed_major_companion_range(self):
        metadata = Message()
        metadata.add_header("Name", "cloudwright-ai-mcp")
        metadata.add_header("Requires-Dist", "cloudwright-ai>=2.0.0,<3")
        metadata.add_header("Requires-Dist", "cloudwright-ai-cli>=1.14.0,<2")
        rehearsal.assert_companion_bounds(metadata, "cloudwright-ai", "2.0.0")
        with self.assertRaisesRegex(ValueError, "does not require cloudwright-ai-cli"):
            rehearsal.assert_companion_bounds(metadata, "cloudwright-ai-cli", "2.0.0")

    def test_checks_all_four_public_hashes_after_download(self):
        with TemporaryDirectory() as directory:
            wheels = Path(directory)
            paths = self.write_wheels(wheels, "2.0.0")
            requirements = wheels / "requirements.txt"
            self.write_requirements(requirements, paths, "2.0.0")
            self.assertEqual(upgrade.verified_wheels(requirements, wheels, "2.0.0"), paths)
            paths["cloudwright-ai-web"].write_text("replacement bytes")
            with self.assertRaisesRegex(ValueError, "differs from its checked hash"):
                upgrade.verified_wheels(requirements, wheels, "2.0.0")

    def test_rehearsal_resolves_each_wheel_set_and_keeps_only_portable_receipts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            staging, evidence = root / "staging", root / "evidence"
            previous, current = root / "previous", root / "current"
            for path in (evidence, previous, current, root / "scripts"):
                path.mkdir()
            (root / "scripts/rehearse_major_upgrade.py").touch()
            legacy_wheels = self.write_wheels(previous, "1.14.0")
            current_wheels = self.write_wheels(current, "2.0.0")
            self.write_requirements(evidence / "legacy-public-wheels.txt", legacy_wheels, "1.14.0")
            requirements = current / "requirements.txt"
            self.write_requirements(requirements, current_wheels, "2.0.0")
            metadata = Message()
            metadata.add_header("Provides-Extra", "all")
            metadata.add_header("Provides-Extra", "pdf")
            rehearsal_module = SimpleNamespace(wheel_metadata=lambda *_: (None, metadata))
            calls = []

            def substitute_run(args, **options):
                calls.append(args)
                if "--require-hashes" in args:
                    wheelhouse = Path(args[args.index("--dest") + 1])
                    for path in legacy_wheels.values():
                        shutil.copyfile(path, wheelhouse / path.name)
                if "--evidence" in args:
                    self.assertEqual(options["env"]["OPENAI_BASE_URL"], "http://127.0.0.1:9")
                    self.assertEqual(options["env"]["ANTHROPIC_API_KEY"], "")
                    receipts = Path(args[args.index("--evidence") + 1])
                    (receipts / "upgrade-venv").mkdir(parents=True)
                    (receipts / "upgrade-venv/private.txt").touch()
                    (receipts / "compatibility.json").write_text("{}")

            with (
                patch.object(upgrade, "ROOT", root),
                patch.dict(sys.modules, {"rehearse_major_upgrade": rehearsal_module}),
                patch.object(upgrade.subprocess, "run", side_effect=substitute_run),
            ):
                upgrade.run_rehearsal(staging, evidence, current, requirements)
            self.assertEqual(len(calls), 4)
            self.assertTrue(any(arg.startswith("cloudwright-ai[all] @ file:") for arg in calls[1]))
            self.assertTrue(any(arg.startswith("cloudwright-ai[all,pdf] @ file:") for arg in calls[2]))
            self.assertTrue((evidence / "compatibility.json").is_file())
            self.assertFalse((evidence / "upgrade-venv").exists())

    @staticmethod
    def write_wheels(directory: Path, version: str) -> dict[str, Path]:
        paths = {name: directory / f"{name.replace('-', '_')}-{version}-py3-none-any.whl" for name in PACKAGES}
        for name, path in paths.items():
            path.write_text(name, encoding="utf-8")
        return paths

    def write_legacy_artifact(self, staging: Path, *, with_sdists: bool = True):
        candidate = staging / "legacy-artifact"
        wheels = candidate / "wheels"
        wheels.mkdir(parents=True)
        paths = self.write_wheels(wheels, upgrade.LEGACY)
        sdists = {}
        if with_sdists:
            directory = candidate / "sdists"
            directory.mkdir()
            for name in paths:
                path = directory / f"{name.replace('-', '_')}-{upgrade.LEGACY}.tar.gz"
                path.write_text(f"source archive for {name}", encoding="utf-8")
                sdists[name] = path
        manifest = candidate_manifest(paths, upgrade.LEGACY, SHA, sdists=sdists)
        (candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return paths, sdists, manifest

    @staticmethod
    def public_records(wheels: dict[str, Path], sdists: dict[str, Path]) -> dict:
        return {
            f"https://pypi.org/pypi/{name}/{upgrade.LEGACY}/json": {
                "info": {"name": name, "version": upgrade.LEGACY},
                "urls": [
                    {
                        "filename": path.name,
                        "packagetype": kind,
                        "yanked": False,
                        "digests": {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                    }
                    for path, kind in ((wheel, "bdist_wheel"), (sdists[name], "sdist"))
                ],
            }
            for name, wheel in wheels.items()
        }

    @staticmethod
    def write_requirements(requirements: Path, paths: dict[str, Path], version: str) -> None:
        requirements.write_text(
            "".join(
                f"{name}=={version} --hash=sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}\n"
                for name, path in paths.items()
            ),
            encoding="utf-8",
        )


if __name__ == "__main__":
    unittest.main()
