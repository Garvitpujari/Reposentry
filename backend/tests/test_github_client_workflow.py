import base64
import json
import unittest

import httpx

from app.services.github_client import GitHubClient


class GitHubPatchWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_patch_commit_uses_current_blob_and_updates_ref_without_force(self) -> None:
        requests: list[httpx.Request] = []
        current_file = base64.b64encode(b"old\nstay\n").decode("ascii")

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            path = request.url.path
            if path.endswith("/git/ref/heads/fix/branch"):
                return httpx.Response(200, json={"object": {"sha": "base-commit"}})
            if path.endswith("/git/commits/base-commit"):
                return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
            if path.endswith("/contents/src/module.py"):
                return httpx.Response(
                    200,
                    json={
                        "encoding": "base64",
                        "content": current_file,
                        "sha": "current-blob",
                    },
                )
            if path.endswith("/git/blobs"):
                body = json.loads(request.content)
                self.assertEqual(
                    base64.b64decode(body["content"]), b"new\nstay\n"
                )
                return httpx.Response(201, json={"sha": "new-blob"})
            if path.endswith("/git/trees"):
                body = json.loads(request.content)
                self.assertEqual(body["base_tree"], "base-tree")
                self.assertEqual(body["tree"][0]["sha"], "new-blob")
                return httpx.Response(201, json={"sha": "new-tree"})
            if path.endswith("/git/commits"):
                return httpx.Response(201, json={"sha": "new-commit"})
            if path.endswith("/git/refs/heads/fix/branch"):
                body = json.loads(request.content)
                self.assertEqual(body, {"sha": "new-commit", "force": False})
                return httpx.Response(200, json={"ref": "refs/heads/fix/branch"})
            self.fail(f"Unexpected GitHub request: {request.method} {path}")

        patch = "\n".join(
            [
                "--- a/src/module.py",
                "+++ b/src/module.py",
                "@@ -1,2 +1,2 @@",
                "-old",
                "+new",
                " stay",
            ]
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with GitHubClient(client=client) as github:
                commit_sha = await github.apply_patch_to_pr_branch(
                    "owner", "repo", "fix/branch", patch, "Apply verified fix"
                )

        self.assertEqual(commit_sha, "new-commit")
        self.assertEqual(len(requests), 7)
        self.assertEqual(requests[2].url.params["ref"], "base-commit")

    def test_patch_rejects_traversal_and_context_mismatch(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsafe"):
            GitHubClient._parse_patch(
                "--- a/../secrets\n+++ b/../secrets\n@@ -1 +1 @@\n-old\n+new"
            )

        hunks = GitHubClient._parse_patch(
            "--- a/module.py\n+++ b/module.py\n@@ -1 +1 @@\n-old\n+new"
        )[0][1]
        with self.assertRaisesRegex(ValueError, "does not match"):
            GitHubClient._apply_file_hunks("different\n", hunks, "module.py")

    async def test_merge_requires_open_mergeable_pr_and_confirms_method(self) -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(
                    200, json={"state": "open", "mergeable": True}
                )
            self.assertEqual(request.method, "PUT")
            self.assertEqual(
                json.loads(request.content),
                {"commit_title": "Fix issue", "merge_method": "squash"},
            )
            return httpx.Response(200, json={"merged": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with GitHubClient(client=client) as github:
                result = await github.merge_pull_request(
                    "owner", "repo", 42, "Fix issue"
                )

        self.assertTrue(result["merged"])
        self.assertEqual([request.method for request in requests], ["GET", "PUT"])

    async def test_merge_rejects_pr_without_confirmed_mergeability(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            return httpx.Response(
                200, json={"state": "open", "mergeable": False}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with GitHubClient(client=client) as github:
                with self.assertRaisesRegex(ValueError, "not confirmed"):
                    await github.merge_pull_request(
                        "owner", "repo", 42, "Fix issue"
                    )


if __name__ == "__main__":
    unittest.main()
