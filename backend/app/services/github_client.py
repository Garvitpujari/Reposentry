"""Async GitHub REST API client."""

import base64
import binascii
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from app.config import settings

_PATCH_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$"
)


class GitHubAPIError(Exception):
    """Raised when the GitHub API returns an unsuccessful response."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class GitHubNotFoundError(GitHubAPIError):
    """Raised when a requested GitHub resource is not found."""


class GitHubRateLimitError(GitHubAPIError):
    """Raised when GitHub rejects a request because of rate limiting."""


def parse_repo_url(repo_url: str) -> tuple[str, str]:
    """Extract an owner and repository name from a GitHub URL or ``owner/repo``."""
    value = repo_url.strip()
    if not value:
        raise ValueError("Repository identifier cannot be empty")

    try:
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc:
            if (
                parsed.scheme.lower() != "https"
                or parsed.hostname is None
                or parsed.hostname.lower() != "github.com"
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    "Repository URL must use https://github.com/owner/repo"
                )
            path = parsed.path.strip("/")
        else:
            path = value
    except ValueError as error:
        raise ValueError(
            "Repository URL must use https://github.com/owner/repo or owner/repo"
        ) from error

    parts = path.split("/")
    if len(parts) != 2:
        raise ValueError("Repository must contain exactly an owner and repository")
    owner, repository = (unquote(part) for part in parts)
    if (
        not owner
        or not repository
        or any(
            character.isspace() or character in "\\/?#"
            for character in owner + repository
        )
    ):
        raise ValueError("Repository owner and name must be non-empty path segments")
    if repository.endswith(".git"):
        repository = repository[:-4]
    if not repository:
        raise ValueError("Repository name must be non-empty")
    return owner, repository


class GitHubClient:
    """Small async wrapper around the GitHub REST API."""

    API_BASE_URL = "https://api.github.com"
    DEFAULT_HEADERS = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._owns_client = client is None
        self._headers = dict(self.DEFAULT_HEADERS)
        if settings.GITHUB_TOKEN:
            self._headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"
        self._client = (
            client
            if client is not None
            else httpx.AsyncClient(
                base_url=self.API_BASE_URL,
                headers=self._headers,
                timeout=timeout,
                follow_redirects=True,
            )
        )

    async def __aenter__(self) -> "GitHubClient":
        """Return this client for use in an async context manager."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close the underlying HTTP client when this instance owns it."""
        await self.close()

    async def close(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client:
            await self._client.aclose()

    @staticmethod
    def parse_repo_url(repo_url: str) -> tuple[str, str]:
        """Backward-compatible method form of :func:`parse_repo_url`."""
        return parse_repo_url(repo_url)

    @staticmethod
    def _repo_path(owner: str, repo: str) -> str:
        return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        """Extract GitHub's error message, falling back to the response text."""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            return payload["message"]
        return response.text or f"GitHub API returned HTTP {response.status_code}"

    async def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Send a request and translate GitHub error responses into exceptions."""
        request_headers = {**self._headers, **(headers or {})}
        response = await self._client.request(
            method,
            f"{self.API_BASE_URL}{endpoint}",
            params=params,
            headers=request_headers,
            json=json_body,
        )
        if response.status_code == 404:
            raise GitHubNotFoundError(
                response.status_code, self._error_message(response)
            )
        if response.status_code in (403, 429):
            message = self._error_message(response)
            if (
                response.headers.get("X-RateLimit-Remaining") == "0"
                or "rate limit" in message.lower()
            ):
                raise GitHubRateLimitError(response.status_code, message)
        if response.is_error:
            raise GitHubAPIError(response.status_code, self._error_message(response))
        return response

    async def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        """Fetch repository metadata."""
        response = await self._request("GET", self._repo_path(owner, repo))
        return response.json()

    async def list_open_pull_requests(
        self, owner: str, repo: str, per_page: int = 30
    ) -> list[dict[str, Any]]:
        """List open pull requests, with GitHub's per-page limit."""
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be between 1 and 100")
        response = await self._request(
            "GET",
            f"{self._repo_path(owner, repo)}/pulls",
            params={"state": "open", "per_page": per_page},
        )
        return response.json()

    async def get_pr_diff(self, owner: str, repo: str, pr_number: int) -> str:
        """Fetch a pull request's raw unified diff."""
        response = await self._request(
            "GET",
            f"{self._repo_path(owner, repo)}/pulls/{pr_number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        return response.text

    async def get_pull_request(
        self, owner: str, repo: str, pr_number: int
    ) -> dict[str, Any]:
        """Fetch current pull request metadata."""
        response = await self._request(
            "GET", f"{self._repo_path(owner, repo)}/pulls/{pr_number}"
        )
        return response.json()

    @staticmethod
    def _parse_patch(patch_diff: str) -> list[tuple[str, list[tuple[int, int, list[str]]]]]:
        """Parse a unified diff, retaining file paths and numbered hunk bodies."""
        files: list[tuple[str, list[tuple[int, int, list[str]]]]] = []
        lines = patch_diff.splitlines()
        index = 0
        while index < len(lines):
            if not lines[index].startswith("--- a/"):
                index += 1
                continue
            old_path = lines[index][6:].split("\t", 1)[0]
            index += 1
            if index >= len(lines) or not lines[index].startswith("+++ b/"):
                raise ValueError("Patch is missing its matching new-file header.")
            new_path = lines[index][6:].split("\t", 1)[0]
            if old_path != new_path:
                raise ValueError("Patch additions, deletions, and renames are unsupported.")
            if (
                not old_path
                or old_path.startswith("/")
                or "\\" in old_path
                or any(part in {"", ".", ".."} for part in old_path.split("/"))
            ):
                raise ValueError("Patch contains an unsafe repository file path.")
            index += 1
            hunks: list[tuple[int, int, list[str]]] = []
            while index < len(lines) and not lines[index].startswith("--- a/"):
                match = _PATCH_HUNK_HEADER.match(lines[index])
                if match is None:
                    index += 1
                    continue
                old_start = int(match.group(1))
                old_count = int(match.group(2) or 1)
                expected_new_count = int(match.group(4) or 1)
                index += 1
                body: list[str] = []
                body_old_count = 0
                body_new_count = 0
                while index < len(lines):
                    line = lines[index]
                    if _PATCH_HUNK_HEADER.match(line) or line.startswith("--- a/"):
                        break
                    if line.startswith("\\"):
                        index += 1
                        continue
                    if not line or line[0] not in " +-":
                        break
                    body.append(line)
                    if line[0] in " -":
                        body_old_count += 1
                    if line[0] in " +":
                        body_new_count += 1
                    index += 1
                if (
                    body_old_count != old_count
                    or body_new_count != expected_new_count
                ):
                    raise ValueError("Patch hunk line counts are invalid.")
                hunks.append((old_start, old_count, body))
            if not hunks:
                raise ValueError(f"Patch contains no supported hunks for {old_path}.")
            files.append((old_path, hunks))

        if not files:
            raise ValueError("Patch does not contain any supported file changes.")
        if len({path for path, _ in files}) != len(files):
            raise ValueError("Patch contains multiple sections for the same file.")
        return files

    @staticmethod
    def _apply_file_hunks(
        source: str, hunks: list[tuple[int, int, list[str]]], path: str
    ) -> str:
        """Apply hunks only when every context/deletion line matches the branch."""
        source_lines = source.splitlines()
        output: list[str] = []
        source_index = 0
        for old_start, old_count, body in hunks:
            hunk_start = old_start - 1 if old_start else 0
            if hunk_start < source_index or hunk_start > len(source_lines):
                raise ValueError(f"Patch hunk is out of range for {path}.")
            output.extend(source_lines[source_index:hunk_start])
            source_index = hunk_start
            consumed = 0
            for line in body:
                operation, content = line[0], line[1:]
                if operation in " -":
                    if (
                        source_index >= len(source_lines)
                        or source_lines[source_index] != content
                    ):
                        raise ValueError(
                            f"Patch context does not match the current branch for {path}."
                        )
                    source_index += 1
                    consumed += 1
                if operation in " +":
                    output.append(content)
            if consumed != old_count:
                raise ValueError(f"Patch hunk line counts are invalid for {path}.")
        output.extend(source_lines[source_index:])
        result = "\n".join(output)
        if source.endswith(("\n", "\r")):
            result += "\n"
        return result

    async def apply_patch_to_pr_branch(
        self,
        owner: str,
        repo: str,
        head_branch: str,
        patch_diff: str,
        commit_message: str,
    ) -> str:
        """Apply a verified unified diff and create a commit without force-pushing."""
        if not head_branch.strip() or head_branch.startswith("-"):
            raise ValueError("The pull request head branch is invalid.")
        if not commit_message.strip():
            raise ValueError("Commit message cannot be empty.")
        file_hunks = self._parse_patch(patch_diff)
        repo_path = self._repo_path(owner, repo)
        branch_ref = quote(head_branch, safe="/")
        ref_response = await self._request(
            "GET", f"{repo_path}/git/ref/heads/{branch_ref}"
        )
        ref_payload = ref_response.json()
        base_commit_sha = ref_payload.get("object", {}).get("sha")
        if not isinstance(base_commit_sha, str):
            raise GitHubAPIError(502, "GitHub returned an invalid branch reference.")

        commit_response = await self._request(
            "GET", f"{repo_path}/git/commits/{quote(base_commit_sha, safe='')}"
        )
        base_tree_sha = commit_response.json().get("tree", {}).get("sha")
        if not isinstance(base_tree_sha, str):
            raise GitHubAPIError(502, "GitHub returned an invalid commit tree.")

        tree_entries: list[dict[str, str]] = []
        for path, hunks in file_hunks:
            encoded_path = quote(path, safe="/")
            content_response = await self._request(
                "GET",
                f"{repo_path}/contents/{encoded_path}",
                params={"ref": base_commit_sha},
            )
            content_payload = content_response.json()
            encoded_content = content_payload.get("content")
            blob_sha = content_payload.get("sha")
            if (
                content_payload.get("encoding") != "base64"
                or not isinstance(encoded_content, str)
                or not isinstance(blob_sha, str)
            ):
                raise GitHubAPIError(
                    502, f"GitHub returned invalid file content for {path!r}."
                )
            try:
                current_content = base64.b64decode(
                    "".join(encoded_content.split()), validate=True
                ).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError) as error:
                raise GitHubAPIError(
                    502, f"Could not decode the current file {path!r}."
                ) from error

            updated_content = self._apply_file_hunks(current_content, hunks, path)
            blob_response = await self._request(
                "POST",
                f"{repo_path}/git/blobs",
                json_body={
                    "content": base64.b64encode(
                        updated_content.encode("utf-8")
                    ).decode("ascii"),
                    "encoding": "base64",
                },
            )
            new_blob_sha = blob_response.json().get("sha")
            if not isinstance(new_blob_sha, str):
                raise GitHubAPIError(502, f"GitHub did not create a blob for {path!r}.")
            tree_entries.append(
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": new_blob_sha,
                }
            )

        tree_response = await self._request(
            "POST",
            f"{repo_path}/git/trees",
            json_body={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        tree_sha = tree_response.json().get("sha")
        if not isinstance(tree_sha, str):
            raise GitHubAPIError(502, "GitHub did not create a commit tree.")
        new_commit_response = await self._request(
            "POST",
            f"{repo_path}/git/commits",
            json_body={
                "message": commit_message,
                "tree": tree_sha,
                "parents": [base_commit_sha],
            },
        )
        new_commit_sha = new_commit_response.json().get("sha")
        if not isinstance(new_commit_sha, str):
            raise GitHubAPIError(502, "GitHub did not create a patch commit.")
        await self._request(
            "PATCH",
            f"{repo_path}/git/refs/heads/{branch_ref}",
            json_body={"sha": new_commit_sha, "force": False},
        )
        return new_commit_sha

    async def post_pr_comment(
        self, owner: str, repo: str, pr_number: int, markdown_body: str
    ) -> None:
        """Post a Markdown comment on a pull request."""
        if not markdown_body.strip():
            raise ValueError("Pull request comment cannot be empty.")
        await self._request(
            "POST",
            f"{self._repo_path(owner, repo)}/issues/{pr_number}/comments",
            json_body={"body": markdown_body},
        )

    async def merge_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        commit_title: str,
        merge_method: str = "squash",
    ) -> dict[str, Any]:
        """Merge an open, confirmed-mergeable pull request."""
        if merge_method not in {"merge", "squash", "rebase"}:
            raise ValueError("merge_method must be merge, squash, or rebase.")
        pull_request = await self.get_pull_request(owner, repo, pr_number)
        if pull_request.get("state") != "open":
            raise ValueError("Pull request is not open.")
        if pull_request.get("mergeable") is not True:
            raise ValueError("GitHub has not confirmed that the pull request is mergeable.")
        response = await self._request(
            "PUT",
            f"{self._repo_path(owner, repo)}/pulls/{pr_number}/merge",
            json_body={
                "commit_title": commit_title,
                "merge_method": merge_method,
            },
        )
        payload = response.json()
        if payload.get("merged") is not True:
            raise GitHubAPIError(502, "GitHub did not confirm the pull request merge.")
        return payload

    async def get_pr_files(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """Fetch files changed by a pull request."""
        response = await self._request(
            "GET",
            f"{self._repo_path(owner, repo)}/pulls/{pr_number}/files",
            params={"per_page": 100},
        )
        return response.json()

    async def get_file_content(
        self, owner: str, repo: str, file_path: str, ref: str
    ) -> str | None:
        """Fetch and decode a file at a Git ref; return None if it no longer exists."""
        encoded_path = quote(file_path, safe="/")
        try:
            response = await self._request(
                "GET",
                f"{self._repo_path(owner, repo)}/contents/{encoded_path}",
                params={"ref": ref},
            )
        except GitHubNotFoundError:
            return None

        payload = response.json()
        if not isinstance(payload, dict):
            raise GitHubAPIError(
                response.status_code,
                f"GitHub returned an invalid file-content response for {file_path!r}",
            )
        content = payload.get("content")
        if payload.get("encoding") != "base64" or not isinstance(content, str):
            raise GitHubAPIError(
                response.status_code,
                f"GitHub did not return base64 file content for {file_path!r}",
            )
        try:
            encoded_content = "".join(content.split())
            return base64.b64decode(encoded_content, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as error:
            raise GitHubAPIError(
                response.status_code,
                f"Could not decode file content for {file_path!r}",
            ) from error
 