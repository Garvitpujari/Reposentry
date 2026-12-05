import json
import os
import unittest

os.environ.setdefault("GROQ_API_KEY", "test-key")

from app.main import runtime_error_handler
from starlette.requests import Request


class RuntimeErrorHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_error_is_returned_as_gateway_error(self) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/prs/1/analyze",
            "raw_path": b"/api/prs/1/analyze",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }

        response = await runtime_error_handler(
            Request(scope), RuntimeError("Groq model unavailable.")
        )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            json.loads(response.body),
            {"detail": "Groq model unavailable."},
        )


if __name__ == "__main__":
    unittest.main()
