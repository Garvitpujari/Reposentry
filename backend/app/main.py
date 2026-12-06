"""FastAPI application for RepoSentry pull request analysis."""

import json
import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator

import aiosqlite
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from app.agent.agent import explain_changes, run_pr_review_agent, run_reanalysis
from app.agent.ast_parser import build_pr_review_context
from app.agent.sandbox import verify_patch_and_tests
from app.config import settings
from app.database import (
    get_analysis_by_id,
    get_latest_analysis_for_pr,
    get_repo_prs,
    init_db,
    save_analysis,
    update_analysis_workflow,
    update_pull_request_head,
    update_pull_request_state,
    upsert_pull_requests,
    upsert_repository,
)
from app.models.schemas import (
    AnalysisResponse,
    BugFinding,
    DeveloperExplanation,
    MergeResponse,
    PullRequestItem,
    ReanalysisReport,
    RepoConnectRequest,
    RepoConnectResponse,
)
from app.services.github_client import (
    GitHubAPIError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    parse_repo_url,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    """Initialize persistent storage before serving requests."""
    await init_db()
    yield


app = FastAPI(title="RepoSentry API", lifespan=lifespan)
cors_origins = list(
    dict.fromkeys(
        [
            "http://localhost:5173",
            "http://localhost:3000",
            *getattr(settings, "CORS_ORIGINS", []),
            *(
                [settings.FRONTEND_URL]
                if getattr(settings, "FRONTEND_URL", None)
                else []
            ),
        ]
    )
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(GitHubNotFoundError)
async def github_not_found_handler(
    _: Request, error: GitHubNotFoundError
) -> Any:
    return _http_error(404, error.message)


@app.exception_handler(GitHubRateLimitError)
async def github_rate_limit_handler(
    _: Request, error: GitHubRateLimitError
) -> Any:
    return _http_error(429, error.message)


@app.exception_handler(GitHubAPIError)
async def github_api_error_handler(_: Request, error: GitHubAPIError) -> Any:
    return _http_error(502, error.message)


@app.exception_handler(ValueError)
async def value_error_handler(_: Request, error: ValueError) -> Any:
    return _http_error(400, str(error))


@app.exception_handler(RuntimeError)
async def runtime_error_handler(_: Request, error: RuntimeError) -> Any:
    return _http_error(502, str(error))


def _http_error(status_code: int, detail: str) -> JSONResponse:
    """Construct a compact JSON error response."""
    return JSONResponse(status_code=status_code, content={"detail": detail})


def _database_location() -> str:
    """Resolve the configured SQLite URL to a connection path."""
    location = str(settings.DATABASE_URL)
    if location.startswith("sqlite:///"):
        location = location.removeprefix("sqlite:///")
    elif "://" in location:
        raise ValueError("DATABASE_URL must be a filesystem path or SQLite URL")
    if location == ":memory:" or location.startswith("file:"):
        return location
    path = Path(location)
    if not path.is_absolute():
        path = Path.cwd() / path
    return str(path)


async def _get_pr_with_repository(pr_id: int) -> dict[str, Any] | None:
    """Load a pull request and its repository owner/name in one query."""
    async with aiosqlite.connect(_database_location()) as connection:
        connection.row_factory = aiosqlite.Row
        cursor = await connection.execute(
            """
            SELECT
                p.id AS id,
                p.repo_id AS repo_id,
                p.pr_number AS pr_number,
                p.title AS title,
                p.author AS author,
                p.head_sha AS head_sha,
                p.base_sha AS base_sha,
                p.state AS state,
                r.owner AS owner,
                r.name AS repo_name
            FROM pull_requests AS p
            JOIN repositories AS r ON r.id = p.repo_id
            WHERE p.id = ?
            """,
            (pr_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None


def _parse_bugs_json(value: Any) -> list[BugFinding]:
    """Parse and validate the JSON bug list stored in an analysis row."""
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        if not isinstance(parsed, list):
            raise ValueError("Stored bug findings must be a JSON list.")
        return [BugFinding.model_validate(item) for item in parsed]
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise HTTPException(
            status_code=500, detail="Stored analysis contains invalid bug data."
        ) from error


def _parse_workflow_json(
    value: Any, model: type[DeveloperExplanation] | type[ReanalysisReport]
) -> Any:
    """Parse and validate an optional structured workflow value."""
    if value is None:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return model.model_validate(parsed)
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise HTTPException(
            status_code=500, detail="Stored workflow data is invalid."
        ) from error


def _analysis_response(
    row: Mapping[str, Any], *, pr_id: int | None = None
) -> AnalysisResponse:
    """Convert a database analysis row into the public response schema."""
    return AnalysisResponse(
        analysis_id=int(row["id"]),
        pr_id=int(pr_id if pr_id is not None else row["pr_id"]),
        head_sha=str(row["head_sha"]),
        summary=str(row["summary"]),
        bugs=_parse_bugs_json(row["bugs_json"]),
        patch_diff=row.get("patch_diff"),
        regression_tests=row.get("regression_tests"),
        verification_status=row["verification_status"],
        verification_logs=row.get("verification_logs"),
        workflow_stage=row.get("workflow_stage", "AUDITED"),
        explanation=_parse_workflow_json(
            row.get("explanation_json"), DeveloperExplanation
        ),
        reanalysis=_parse_workflow_json(
            row.get("reanalysis_json"), ReanalysisReport
        ),
        created_at=str(row["created_at"]),
    )


def _pull_request_item(
    pull_request: Mapping[str, Any],
    analysis: Mapping[str, Any] | None,
) -> PullRequestItem:
    """Combine stored pull request data with its latest analysis metadata."""
    return PullRequestItem(
        id=int(pull_request["id"]),
        pr_number=int(pull_request["pr_number"]),
        title=str(pull_request["title"]),
        author=pull_request.get("author"),
        head_sha=str(pull_request["head_sha"]),
        base_sha=str(pull_request["base_sha"]),
        state=str(pull_request["state"]),
        latest_analysis_id=int(analysis["id"]) if analysis else None,
        latest_status=str(analysis["verification_status"]) if analysis else None,
        workflow_stage=str(analysis.get("workflow_stage", "AUDITED"))
        if analysis
        else None,
    )


@app.get("/api/health")
async def health() -> dict[str, str]:
    """Report that the API process is responsive."""
    return {"status": "ok"}


@app.post("/api/repos/connect", response_model=RepoConnectResponse)
async def connect_repository(
    request: RepoConnectRequest,
) -> RepoConnectResponse:
    """Fetch a repository's open pull requests and persist them locally."""
    owner, name = parse_repo_url(request.repo_url)
    async with GitHubClient() as github_client:
        repository = await github_client.get_repository(owner, name)
        pull_requests = await github_client.list_open_pull_requests(owner, name)

    full_name = str(repository.get("full_name") or f"{owner}/{name}")
    canonical_owner, separator, canonical_name = full_name.partition("/")
    if not separator or not canonical_owner or not canonical_name:
        raise ValueError("GitHub returned an invalid repository full name.")
    default_branch = repository.get("default_branch")
    repo_id = await upsert_repository(
        canonical_owner,
        canonical_name,
        full_name,
        str(default_branch) if default_branch is not None else None,
        datetime.now(timezone.utc).isoformat(),
    )
    await upsert_pull_requests(repo_id, pull_requests)

    stored_pull_requests = await get_repo_prs(repo_id)
    open_pr_numbers = {
        int(pull_request.get("number", pull_request.get("pr_number")))
        for pull_request in pull_requests
    }
    response_items: list[PullRequestItem] = []
    for pull_request in stored_pull_requests:
        if int(pull_request["pr_number"]) not in open_pr_numbers:
            continue
        latest = await get_latest_analysis_for_pr(int(pull_request["id"]))
        response_items.append(_pull_request_item(pull_request, latest))

    return RepoConnectResponse(
        repo_id=repo_id,
        owner=canonical_owner,
        name=canonical_name,
        full_name=full_name,
        default_branch=default_branch,
        pull_requests=response_items,
    )


@app.post("/api/prs/{pr_id}/analyze", response_model=AnalysisResponse)
async def analyze_pull_request(
    pr_id: int,
    force: bool = False,
    max_retries: int = Query(default=1, ge=0),
) -> AnalysisResponse:
    """Analyze a pull request and verify any generated fix."""
    pull_request = await _get_pr_with_repository(pr_id)
    if pull_request is None:
        raise HTTPException(status_code=404, detail="Pull request not found.")

    head_sha = str(pull_request["head_sha"])
    if not force:
        cached = await get_latest_analysis_for_pr(pr_id)
        if cached is not None and cached["head_sha"] == head_sha:
            return _analysis_response(cached, pr_id=pr_id)

    async with GitHubClient() as github_client:
        context = await build_pr_review_context(
            github_client,
            str(pull_request["owner"]),
            str(pull_request["repo_name"]),
            int(pull_request["pr_number"]),
            head_sha,
        )

    review = await run_pr_review_agent(
        context["prompt_context"],
        context["changed_py_files"],
        source_files=context["file_sources"],
        changed_line_ranges=context["changed_line_ranges"],
    )
    summary = str(review["summary"])
    bugs = _parse_bugs_json(json.dumps(review.get("bugs", [])))
    patch_diff = review.get("patch_diff")
    regression_tests = review.get("regression_tests")
    verification_logs: str | None = None

    if not bugs:
        verification_status = "NO_BUGS"
        patch_diff = None
        regression_tests = None
    elif not patch_diff or not regression_tests:
        verification_status = "PATCH_FAILED"
        verification_logs = (
            "The review agent found bugs but did not return both a patch and "
            "a regression test suite."
        )
    else:
        verification = await verify_patch_and_tests(
            str(pull_request["owner"]),
            str(pull_request["repo_name"]),
            head_sha,
            str(patch_diff),
            str(regression_tests),
        )
        verification_status = verification["status"]
        verification_logs = verification["logs"]
        if verification_status == "PATCH_FAILED" and max_retries > 0:
            review = await run_pr_review_agent(
                context["prompt_context"],
                context["changed_py_files"],
                sandbox_feedback=verification_logs,
                existing_bugs=[bug.model_dump() for bug in bugs],
                source_files=context["file_sources"],
                changed_line_ranges=context["changed_line_ranges"],
            )
            summary = str(review["summary"])
            bugs = _parse_bugs_json(json.dumps(review.get("bugs", [])))
            patch_diff = review.get("patch_diff")
            regression_tests = review.get("regression_tests")
            if not bugs:
                verification_status = "NO_BUGS"
                patch_diff = None
                regression_tests = None
                verification_logs = None
            elif not patch_diff or not regression_tests:
                verification_status = "PATCH_FAILED"
                verification_logs = (
                    "The review agent did not return a replacement patch and "
                    "regression test suite after verification feedback."
                )
            else:
                verification = await verify_patch_and_tests(
                    str(pull_request["owner"]),
                    str(pull_request["repo_name"]),
                    head_sha,
                    str(patch_diff),
                    str(regression_tests),
                )
                verification_status = verification["status"]
                verification_logs = verification["logs"]

    analysis_id = await save_analysis(
        pr_id=pr_id,
        head_sha=head_sha,
        summary=summary,
        bugs_json=[bug.model_dump() for bug in bugs],
        patch_diff=str(patch_diff) if patch_diff is not None else None,
        regression_tests=(
            str(regression_tests) if regression_tests is not None else None
        ),
        verification_status=verification_status,
        verification_logs=verification_logs,
    )
    saved = await get_analysis_by_id(analysis_id)
    if saved is None:
        logger.error("Analysis %s was persisted but could not be reloaded", analysis_id)
        raise HTTPException(
            status_code=500, detail="Analysis was saved but could not be retrieved."
        )
    return _analysis_response(saved, pr_id=pr_id)


@app.post("/api/prs/{pr_id}/apply-fix", response_model=AnalysisResponse)
async def apply_fix_to_pull_request(pr_id: int) -> AnalysisResponse:
    """Apply a verified patch, explain it, and audit the updated pull request."""
    pull_request = await _get_pr_with_repository(pr_id)
    if pull_request is None:
        raise HTTPException(status_code=404, detail="Pull request not found.")
    analysis = await get_latest_analysis_for_pr(pr_id)
    if analysis is None:
        raise HTTPException(status_code=409, detail="Analyze this pull request first.")
    if analysis["verification_status"] != "VERIFIED_F2P" or not analysis.get(
        "patch_diff"
    ):
        raise HTTPException(
            status_code=409,
            detail="Applying a fix requires a valid patch verified by the F2P sandbox.",
        )

    workflow_stage = str(analysis.get("workflow_stage", "AUDITED"))
    if workflow_stage == "RE_ANALYZED":
        return _analysis_response(analysis, pr_id=pr_id)
    if workflow_stage not in {"AUDITED", "PATCH_APPLIED"}:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot apply a fix while workflow stage is {workflow_stage}.",
        )

    owner = str(pull_request["owner"])
    repo = str(pull_request["repo_name"])
    pr_number = int(pull_request["pr_number"])
    async with GitHubClient() as github_client:
        remote_pr = await github_client.get_pull_request(owner, repo, pr_number)
        if remote_pr.get("state") != "open":
            raise HTTPException(status_code=409, detail="Pull request is not open.")
        head = remote_pr.get("head")
        if not isinstance(head, Mapping) or not isinstance(head.get("ref"), str):
            raise HTTPException(
                status_code=502, detail="GitHub returned invalid pull request head data."
            )
        head_branch = str(head["ref"])
        head_sha = head.get("sha")
        head_repository = head.get("repo")
        head_full_name = (
            head_repository.get("full_name")
            if isinstance(head_repository, Mapping)
            else None
        )
        patch_owner, patch_repo = (
            parse_repo_url(str(head_full_name))
            if isinstance(head_full_name, str) and head_full_name
            else (owner, repo)
        )

        if workflow_stage == "AUDITED":
            if not isinstance(head_sha, str) or head_sha != analysis["head_sha"]:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "The pull request head changed after verification. "
                        "Run a fresh review before applying the patch."
                    ),
                )
            commit_sha = await github_client.apply_patch_to_pr_branch(
                patch_owner,
                patch_repo,
                head_branch,
                str(analysis["patch_diff"]),
                f"Apply RepoSentry verified fix for PR #{pr_number}",
            )
            await update_pull_request_head(pr_id, commit_sha)
            await update_analysis_workflow(
                int(analysis["id"]), "PATCH_APPLIED"
            )

        explanation = await explain_changes(
            {
                "summary": analysis["summary"],
                "bugs": json.loads(str(analysis["bugs_json"])),
            },
            str(analysis["patch_diff"]),
            str(analysis.get("verification_logs") or ""),
        )
        updated_pr = await github_client.get_pull_request(owner, repo, pr_number)
        updated_head = updated_pr.get("head")
        updated_head_sha = (
            updated_head.get("sha")
            if isinstance(updated_head, Mapping)
            else None
        )
        if not isinstance(updated_head_sha, str):
            raise HTTPException(
                status_code=502, detail="GitHub returned invalid updated head data."
            )
        await update_pull_request_head(pr_id, updated_head_sha)
        context = await build_pr_review_context(
            github_client, owner, repo, pr_number, updated_head_sha
        )
        audit = await run_reanalysis(
            context["prompt_context"], context["changed_py_files"]
        )
        report = ReanalysisReport.model_validate(
            {"summary": audit["summary"], "bugs": audit["bugs"]}
        )
        remaining = sum(
            bug.severity in {"critical", "high"} for bug in report.bugs
        )
        comment_body = (
            "## RepoSentry verified fix\n\n"
            f"**Root cause:** {explanation.root_cause}\n\n"
            "**What changed:**\n"
            + "\n".join(f"- {item}" for item in explanation.changes_made)
            + "\n\n"
            f"**Fail-to-Pass verification:** {explanation.verification_summary}\n\n"
            f"**Post-patch re-analysis:** {report.summary}\n\n"
            f"**Remaining critical/high findings:** {remaining}\n\n"
            f"_{explanation.merge_readiness_note}_"
        )
        await github_client.post_pr_comment(
            owner, repo, pr_number, comment_body
        )

    await update_analysis_workflow(
        int(analysis["id"]),
        "RE_ANALYZED",
        head_sha=updated_head_sha,
        explanation_json=explanation.model_dump_json(),
        reanalysis_json=report.model_dump_json(),
    )
    saved = await get_analysis_by_id(int(analysis["id"]))
    if saved is None:
        raise HTTPException(
            status_code=500, detail="Updated review could not be retrieved."
        )
    return _analysis_response(saved, pr_id=pr_id)


@app.post("/api/prs/{pr_id}/merge", response_model=MergeResponse)
async def merge_pull_request(pr_id: int) -> MergeResponse:
    """Merge a pull request only after a clean post-fix re-analysis."""
    pull_request = await _get_pr_with_repository(pr_id)
    if pull_request is None:
        raise HTTPException(status_code=404, detail="Pull request not found.")
    analysis = await get_latest_analysis_for_pr(pr_id)
    if analysis is None or analysis.get("workflow_stage") != "RE_ANALYZED":
        raise HTTPException(
            status_code=409,
            detail="The pull request must be re-analyzed before it can be merged.",
        )
    reanalysis = _parse_workflow_json(
        analysis.get("reanalysis_json"), ReanalysisReport
    )
    if reanalysis is None:
        raise HTTPException(
            status_code=409, detail="Post-patch re-analysis data is unavailable."
        )
    remaining = [
        bug for bug in reanalysis.bugs if bug.severity in {"critical", "high"}
    ]
    if remaining:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot merge: {len(remaining)} critical/high finding(s) remain."
            ),
        )

    async with GitHubClient() as github_client:
        try:
            await github_client.merge_pull_request(
                str(pull_request["owner"]),
                str(pull_request["repo_name"]),
                int(pull_request["pr_number"]),
                f"{pull_request['title']} (#{pull_request['pr_number']})",
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    await update_analysis_workflow(int(analysis["id"]), "MERGED")
    await update_pull_request_state(pr_id, "MERGED")
    return MergeResponse(
        pr_id=pr_id,
        pr_number=int(pull_request["pr_number"]),
        state="MERGED",
        workflow_stage="MERGED",
    )


@app.get("/api/prs/{pr_id}/analysis", response_model=AnalysisResponse)
async def get_pull_request_analysis(pr_id: int) -> AnalysisResponse:
    """Return the most recently saved analysis for a pull request."""
    analysis = await get_latest_analysis_for_pr(pr_id)
    if analysis is None:
        raise HTTPException(status_code=404, detail="Analysis not found.")
    return _analysis_response(analysis, pr_id=pr_id)


@app.get("/api/analysis/{analysis_id}/patch")
async def download_patch(analysis_id: int) -> PlainTextResponse:
    """Download a generated patch as a unified diff file."""
    analysis = await get_analysis_by_id(analysis_id)
    if analysis is None or not analysis.get("patch_diff"):
        raise HTTPException(status_code=404, detail="Patch not found.")
    return PlainTextResponse(
        content=str(analysis["patch_diff"]),
        headers={"Content-Disposition": 'attachment; filename="fix.patch"'},
    )
