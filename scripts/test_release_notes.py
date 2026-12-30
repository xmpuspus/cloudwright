import unittest

from release_notes import notes


class ReleaseNotesTest(unittest.TestCase):
    def test_only_the_exact_release_is_included(self):
        log = """## [Unreleased]
Pending
## [1.11.0] - 2026-12-30
### Review
Compare designs.

## [1.1.0] - 2025-12-30
Old
"""
        self.assertEqual(notes(log, "v1.11.0"), "### Review\nCompare designs.")
        self.assertEqual(notes(log, "v1.1.0"), "Old")

    def test_missing_duplicate_or_empty_sections_stop_the_release(self):
        heading = "## [1.11.0] - 2026-12-30\n"
        for log in ("", heading, (heading + "Some changes\n") * 2):
            with self.subTest(log=log), self.assertRaises(ValueError):
                notes(log, "v1.11.0")

    def test_invalid_tag_is_rejected(self):
        with self.assertRaises(ValueError):
            notes("", "main")
