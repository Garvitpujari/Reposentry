"""Pydantic models for API requests and analysis results."""

from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, field_validator


class StrictModel(BaseModel):
    """Base model that rejects unknown fields and implicit type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True)


def _validate_repo_url(value: str) -> None:
    """Raise ValueError unless value identifies one GitHub owner/repository."""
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
                "Repository URL must be https://github.com/owner/repo or owner/repo"
            )
        path = parsed.path.strip("/")
    else:
        path = value

    parts = path.split("/")
    if len(parts) != 2:
        raise ValueError("Repository must contain exactly an owner and repository")
    owner, name = (unquote(part) for part in parts)
    if (
        not owner
        or not name
        or any(
            character.isspace() or character in "\\/?#"
            for character in owner + name
        )
    ):
        raise ValueError("Repository owner and name must be non-empty path segments")
    if name.endswith(".git"):
        name = name[:-4]
    if not name:
        raise ValueError("Repository name must be non-empty")


class RepoConnectRequest(StrictModel):
    """Request to connect a GitHub repository."""

    repo_url: str

    @field_validator("repo_url")
    @classmethod
    def normalize_and_validate_repo_url(cls, value: str) -> str:
        """Trim whitespace and ensure the value identifies a GitHub repository."""
        normalized = value.strip()
        _validate_repo_url(normalized)
        return normalized


class PullRequestItem(StrictModel):
    """Pull request data stored or presented by the application."""

    id: int
    pr_number: int
    title: str
    author: str | None = None
    head_sha: str
    base_sha: str
    state: str
    latest_analysis_id: int | None = None
    latest_status: str | None = None
    workflow_stage: Literal[
        "AUDITED", "PATCH_APPLIED", "RE_ANALYZED", "MERGED"
    ] | None = None


class RepoConnectResponse(StrictModel):
    """Repository details and its current pull requests."""

    repo_id: int
    owner: str
    name: str
    full_name: str
    default_branch: str | None = None
    pull_requests: list[PullRequestItem]


class BugFinding(StrictModel):
    """A potential bug identified during pull request analysis."""

    file_path: str
    line_start: int
    line_end: int
    severity: Literal["critical", "high", "medium", "low"]
    title: str
    description: str
    evidence: str


class DeveloperExplanation(StrictModel):
    """Plain-English explanation of a verified patch and its test evidence."""

    root_cause: str
    changes_made: list[str]
    verification_summary: str
    merge_readiness_note: str


class ReanalysisReport(StrictModel):
    """Post-patch audit results."""

    summary: str
    bugs: list[BugFinding]


class AnalysisResponse(StrictModel):
    """Analysis result and verification metadata for a pull request."""

    analysis_id: int
    pr_id: int
    head_sha: str
    summary: str
    bugs: list[BugFinding]
    patch_diff: str | None = None
    regression_tests: str | None = None
    verification_status: Literal[
        "VERIFIED_F2P", "PATCH_FAILED", "NO_BUGS", "ERROR"
    ]
    verification_logs: str | None = None
    workflow_stage: Literal[
        "AUDITED", "PATCH_APPLIED", "RE_ANALYZED", "MERGED"
    ] = "AUDITED"
    explanation: DeveloperExplanation | None = None
    reanalysis: ReanalysisReport | None = None
    created_at: str


class MergeResponse(StrictModel):
    """Confirmation that the pull request was merged."""

    pr_id: int
    pr_number: int
    state: Literal["MERGED"]
    workflow_stage: Literal["MERGED"]
