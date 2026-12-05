"""Async GitHub REST API client."""

import base64
import binascii
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from app.config import settings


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
    ) -> httpx.Response:
        """Send a request and translate GitHub error responses into exceptions."""
        request_headers = {**self._headers, **(headers or {})}
        response = await self._client.request(
            method,
            f"{self.API_BASE_URL}{endpoint}",
            params=params,
            headers=request_headers,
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
 