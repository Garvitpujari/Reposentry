"""Async SQLite persistence helpers for repositories, pull requests, and analyses."""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from os import PathLike
from pathlib import Path
from typing import Any

import aiosqlite

from app.config import settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    full_name TEXT NOT NULL UNIQUE,
    default_branch TEXT,
    last_fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS pull_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES repositories(id),
    pr_number INTEGER NOT NULL,
    title TEXT NOT NULL,
    author TEXT,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    UNIQUE(repo_id, pr_number)
);

CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_id INTEGER NOT NULL REFERENCES pull_requests(id),
    head_sha TEXT NOT NULL,
    summary TEXT NOT NULL,
    bugs_json TEXT NOT NULL,
    patch_diff TEXT,
    regression_tests TEXT,
    verification_status TEXT NOT NULL,
    verification_logs TEXT,
    workflow_stage TEXT NOT NULL DEFAULT 'AUDITED',
    explanation_json TEXT,
    reanalysis_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _database_path(database_url: str | PathLike[str] | None = None) -> str:
    """Convert a filesystem path or SQLite URL to the path accepted by aiosqlite."""
    value = str(database_url if database_url is not None else settings.DATABASE_URL)
    if value.startswith("sqlite:///"):
        value = value.removeprefix("sqlite:///")
    elif "://" in value:
        raise ValueError("DATABASE_URL must be a filesystem path or SQLite URL")

    if value == ":memory:" or value.startswith("file:"):
        return value

    path = Path(value)
    if not path.is_absolute():
        path = Path.cwd() / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


@asynccontextmanager
async def _connect() -> AsyncIterator[aiosqlite.Connection]:
    connection = await aiosqlite.connect(_database_path())
    connection.row_factory = aiosqlite.Row
    await connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
    finally:
        await connection.close()


async def init_db() -> None:
    """Create the persistence schema and apply additive column migrations."""
    async with _connect() as connection:
        await connection.executescript(SCHEMA)
        cursor = await connection.execute("PRAGMA table_info(analyses)")
        columns = {str(row["name"]) for row in await cursor.fetchall()}
        migrations = {
            "workflow_stage": (
                "ALTER TABLE analyses ADD COLUMN workflow_stage "
                "TEXT NOT NULL DEFAULT 'AUDITED'"
            ),
            "explanation_json": (
                "ALTER TABLE analyses ADD COLUMN explanation_json TEXT"
            ),
            "reanalysis_json": (
                "ALTER TABLE analyses ADD COLUMN reanalysis_json TEXT"
            ),
        }
        for column, statement in migrations.items():
            if column not in columns:
                try:
                    await connection.execute(statement)
                except aiosqlite.OperationalError as error:
                    if "duplicate column name" not in str(error).lower():
                        raise
        await connection.commit()


async def upsert_repository(
    owner: str,
    name: str,
    full_name: str,
    default_branch: str | None = None,
    last_fetched_at: str | None = None,
) -> int:
    """Insert or update a repository and return its database ID."""
    async with _connect() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO repositories (owner, name, full_name, default_branch, last_fetched_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(full_name) DO UPDATE SET
                owner = excluded.owner,
                name = excluded.name,
                default_branch = excluded.default_branch,
                last_fetched_at = COALESCE(excluded.last_fetched_at, repositories.last_fetched_at)
            """,
            (owner, name, full_name, default_branch, last_fetched_at),
        )
        await connection.commit()
        row = await (
            await connection.execute(
                "SELECT id FROM repositories WHERE full_name = ?", (full_name,)
            )
        ).fetchone()
        if row is None:
            raise RuntimeError("Repository upsert completed but its row could not be retrieved")
        return int(row["id"])


def _pull_request_value(
    pull_request: Mapping[str, Any], key: str, nested_key: str | None = None
) -> Any:
    """Read either a flattened PR field or the corresponding GitHub API field."""
    value = pull_request.get(key)
    if value is not None or nested_key is None:
        return value
    nested = pull_request.get(nested_key)
    return nested.get("sha") if isinstance(nested, Mapping) else None


async def upsert_pull_requests(
    repo_id: int, pull_requests: Sequence[Mapping[str, Any]]
) -> int:
    """Insert or update GitHub pull requests; return the number processed."""
    rows = []
    for pull_request in pull_requests:
        pr_number = _pull_request_value(pull_request, "pr_number")
        if pr_number is None:
            pr_number = _pull_request_value(pull_request, "number")
        title = _pull_request_value(pull_request, "title")
        head_sha = _pull_request_value(pull_request, "head_sha", "head")
        base_sha = _pull_request_value(pull_request, "base_sha", "base")
        if None in (pr_number, title, head_sha, base_sha):
            raise ValueError(
                "Each pull request must include its number, title, head SHA, and base SHA"
            )

        author = _pull_request_value(pull_request, "author")
        if author is None:
            user = pull_request.get("user")
            author = user.get("login") if isinstance(user, Mapping) else None
        rows.append(
            (
                repo_id,
                int(pr_number),
                str(title),
                author,
                str(head_sha),
                str(base_sha),
                str(pull_request.get("state", "open")),
            )
        )

    if not rows:
        return 0

    async with _connect() as connection:
        await connection.executemany(
            """
            INSERT INTO pull_requests
                (repo_id, pr_number, title, author, head_sha, base_sha, state)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_id, pr_number) DO UPDATE SET
                title = excluded.title,
                author = excluded.author,
                head_sha = excluded.head_sha,
                base_sha = excluded.base_sha,
                state = excluded.state
            """,
            rows,
        )
        await connection.commit()
    return len(rows)


async def get_repo_prs(repo_id: int) -> list[dict[str, Any]]:
    """Return all pull requests for a repository, ordered by PR number."""
    async with _connect() as connection:
        cursor = await connection.execute(
            """
            SELECT id, repo_id, pr_number, title, author, head_sha, base_sha, state
            FROM pull_requests
            WHERE repo_id = ?
            ORDER BY pr_number
            """,
            (repo_id,),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def save_analysis(
    pr_id: int,
    head_sha: str,
    summary: str,
    bugs_json: str | Sequence[Mapping[str, Any]],
    patch_diff: str | None = None,
    regression_tests: str | None = None,
    verification_status: str = "NO_BUGS",
    verification_logs: str | None = None,
) -> int:
    """Persist an analysis and return its ID."""
    serialized_bugs = (
        bugs_json if isinstance(bugs_json, str) else json.dumps(bugs_json)
    )
    async with _connect() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO analyses (
                pr_id, head_sha, summary, bugs_json, patch_diff,
                regression_tests, verification_status, verification_logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pr_id,
                head_sha,
                summary,
                serialized_bugs,
                patch_diff,
                regression_tests,
                verification_status,
                verification_logs,
            ),
        )
        await connection.commit()
        if cursor.lastrowid is None:
            raise RuntimeError("Analysis was saved but its ID could not be retrieved")
        return int(cursor.lastrowid)


async def get_analysis_by_id(analysis_id: int) -> dict[str, Any] | None:
    """Retrieve an analysis by ID, or return None if it does not exist."""
    async with _connect() as connection:
        cursor = await connection.execute(
            "SELECT * FROM analyses WHERE id = ?", (analysis_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None


async def get_latest_analysis_for_pr(pr_id: int) -> dict[str, Any] | None:
    """Retrieve the newest analysis for a pull request, or return None."""
    async with _connect() as connection:
        cursor = await connection.execute(
            """
            SELECT * FROM analyses
            WHERE pr_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (pr_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None


async def update_analysis_workflow(
    analysis_id: int,
    workflow_stage: str,
    *,
    head_sha: str | None = None,
    explanation_json: str | None = None,
    reanalysis_json: str | None = None,
) -> None:
    """Persist workflow progress and optional explanation/re-analysis payloads."""
    async with _connect() as connection:
        await connection.execute(
            """
            UPDATE analyses
            SET workflow_stage = ?,
                head_sha = COALESCE(?, head_sha),
                explanation_json = COALESCE(?, explanation_json),
                reanalysis_json = COALESCE(?, reanalysis_json)
            WHERE id = ?
            """,
            (
                workflow_stage,
                head_sha,
                explanation_json,
                reanalysis_json,
                analysis_id,
            ),
        )
        await connection.commit()


async def update_pull_request_head(pr_id: int, head_sha: str) -> None:
    """Persist the branch head after a patch commit has been pushed."""
    async with _connect() as connection:
        await connection.execute(
            "UPDATE pull_requests SET head_sha = ? WHERE id = ?",
            (head_sha, pr_id),
        )
        await connection.commit()


async def update_pull_request_state(pr_id: int, state: str) -> None:
    """Persist the GitHub pull request state."""
    async with _connect() as connection:
        await connection.execute(
            "UPDATE pull_requests SET state = ? WHERE id = ?",
            (state, pr_id),
        )
        await connection.commit()
