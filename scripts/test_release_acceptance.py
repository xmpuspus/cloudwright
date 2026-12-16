"""Check release profile, fixture integrity, and exact local wheel selection."""

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import release_acceptance as acceptance


class ReleaseAcceptanceTest(unittest.TestCase):
    def test_expected_installed_inventory_by_release(self):
        cases = {"1.11.0": (25, 10), "1.12.0": (25, 10), "1.13.0": (27, 10), "1.14.0": (29, 10), "2.0.0": (31, 12)}
        for version, (count, groups) in cases.items():
            with self.subTest(version=version):
                inventory = acceptance.RELEASE_GROUPS[acceptance.release_line(version)]
                names = {name for group in inventory.values() for name in group}
                self.assertEqual((len(names), len(inventory)), (count, groups))
                self.assertEqual(sum(map(len, inventory.values())), count)
                self.assertEqual(inventory["review"], ("review_architecture", "review_change"))
        with self.assertRaisesRegex(ValueError, "No installed wheel acceptance profile"):
            acceptance.release_line("2.1.0")

    def test_exact_cli_wheel_gets_the_optional_terminal_dependency_from_b(self):
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            names = ("cloudwright_ai", "cloudwright_ai_cli", "cloudwright_ai_web", "cloudwright_ai_mcp")
            for version in ("1.11.0", "1.12.0"):
                for name in names:
                    (directory / f"{name}-{version}-py3-none-any.whl").touch()
            legacy = acceptance.wheel_requirements("1.11.0", directory)
            current = acceptance.wheel_requirements("1.12.0", directory)
            self.assertEqual(len(legacy), 4)
            self.assertTrue(all("1.11.0" in item and "[tui]" not in item for item in legacy))
            cli = (directory / "cloudwright_ai_cli-1.12.0-py3-none-any.whl").resolve().as_uri()
            self.assertIn(f"cloudwright-ai-cli[tui] @ {cli}", current)
            self.assertIn("pytest==8.4.2", current)
            (directory / "cloudwright_ai_cli-1.12.0-extra.whl").touch()
            with self.assertRaisesRegex(ValueError, "one cloudwright_ai_cli wheel"):
                acceptance.wheel_requirements("1.12.0", directory)

    def test_policy_versions_validate_inputs_and_require_the_schema_map_from_c(self):
        original = acceptance.ROOT
        with TemporaryDirectory() as scratch:
            root = Path(scratch) / "source"
            shutil.copytree(
                original / "examples" / "calm",
                root / "examples" / "calm",
                ignore=shutil.ignore_patterns("node_modules"),
            )
            with patch.object(acceptance, "ROOT", root), patch.object(acceptance.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, "1.75.0\n")
                self.assertEqual(acceptance.prepare_environment("1.11.0", Path(scratch) / "legacy"), {})
                run.assert_not_called()
                prepared = acceptance.prepare_environment("1.12.0", Path(scratch) / "b")
                self.assertEqual(prepared["CLOUDWRIGHT_BROWSER_CALM_POLICY"], "1")
                self.assertNotIn("CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP", prepared)
                self.assertTrue(Path(prepared["CLOUDWRIGHT_CALM_PATTERN_FILE"]).is_file())
                with self.assertRaisesRegex(ValueError, "no CALM import fixture schema map"):
                    acceptance.prepare_environment("1.13.0", Path(scratch) / "missing")
                schema = root / acceptance.CALM_SCHEMA_MAP
                schema.parent.mkdir(parents=True)
                schema.touch()
                for version in ("1.13.0", "1.14.0", "2.0.0"):
                    prepared = acceptance.prepare_environment(version, Path(scratch) / version)
                    self.assertEqual(prepared["CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP"], str(schema))
                pattern = root / "examples/calm/by-id.pattern.json"
                pattern.write_text("{}")
                with self.assertRaisesRegex(ValueError, "approved digest"):
                    acceptance.prepare_environment("1.12.0", Path(scratch) / "wrong")


if __name__ == "__main__":
    unittest.main()
