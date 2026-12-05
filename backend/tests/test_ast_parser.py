import os
import unittest

os.environ.setdefault("GROQ_API_KEY", "test-key")

from app.agent.ast_parser import (
    _CONTEXT_TRUNCATION_NOTICE,
    _MAX_PROMPT_CONTEXT_CHARS,
    _bounded_prompt_context,
)


class BoundedPromptContextTests(unittest.TestCase):
    def test_large_context_is_truncated_with_notice(self) -> None:
        context = _bounded_prompt_context(
            ["first section\n" + "x" * 8_000, "second section\n" + "y" * 8_000]
        )

        self.assertLessEqual(len(context), _MAX_PROMPT_CONTEXT_CHARS)
        self.assertLessEqual(len(context), 12_000)
        self.assertTrue(context.startswith("first section"))
        self.assertTrue(context.endswith(_CONTEXT_TRUNCATION_NOTICE))

    def test_small_context_is_preserved(self) -> None:
        self.assertEqual(_bounded_prompt_context(["diff", "source"]), "diff\n\nsource")


if __name__ == "__main__":
    unittest.main()
