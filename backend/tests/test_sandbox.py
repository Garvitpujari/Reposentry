import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("GROQ_API_KEY", "test-key")

from app.agent import sandbox


class VerifyPatchWithoutE2BTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_e2b_key_skips_test_execution(self) -> None:
        with (
            patch.object(sandbox.settings, "E2B_API_KEY", None),
            patch.object(sandbox, "_verify_e2b", new_callable=AsyncMock) as verify_e2b,
            patch.object(
                sandbox, "_verify_local", new_callable=AsyncMock
            ) as verify_local,
        ):
            result = await sandbox.verify_patch_and_tests(
                "owner",
                "repository",
                "a" * 40,
                "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n",
                "def test_change():\n    assert True\n",
            )

        self.assertEqual(result["status"], "ERROR")
        self.assertIn("not executed", result["logs"])
        verify_e2b.assert_not_awaited()
        verify_local.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
