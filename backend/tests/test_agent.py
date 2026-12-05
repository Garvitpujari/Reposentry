import os
import unittest

os.environ.setdefault("GROQ_API_KEY", "test-key")

from app.agent.agent import FixAndTestOutput


class PatchNormalizationTests(unittest.TestCase):
    def test_unnumbered_hunk_is_repaired_from_source(self) -> None:
        patch = "\n".join(
            [
                "--- a/module.py",
                "+++ b/module.py",
                "@@",
                "-old_value",
                "+new_value",
            ]
        )

        normalized = FixAndTestOutput.normalize_unified_diff(
            patch, {"module.py": "first\nold_value\nlast\n"}
        )

        self.assertIn("@@ -2,1 +2,1 @@", normalized)
        self.assertTrue(normalized.startswith("--- a/module.py\n+++ b/module.py\n"))

    def test_ambiguous_hunk_is_rejected(self) -> None:
        patch = "\n".join(
            [
                "--- a/module.py",
                "+++ b/module.py",
                "@@",
                "-repeated",
                "+replacement",
            ]
        )

        with self.assertRaisesRegex(ValueError, "Cannot uniquely locate"):
            FixAndTestOutput.normalize_unified_diff(
                patch, {"module.py": "repeated\nrepeated\n"}
            )

    def test_changed_lines_disambiguate_repeated_source(self) -> None:
        patch = "\n".join(
            [
                "--- a/module.py",
                "+++ b/module.py",
                "@@",
                "-repeated",
                "+replacement",
            ]
        )

        normalized = FixAndTestOutput.normalize_unified_diff(
            patch,
            {"module.py": "repeated\nbetween\nrepeated\n"},
            {"module.py": [(3, 3)]},
        )

        self.assertIn("@@ -3,1 +3,1 @@", normalized)


if __name__ == "__main__":
    unittest.main()
