"""Extract changed Python code and nearby local dependency context."""

import ast
import re
from collections import deque
from pathlib import PurePosixPath
from typing import Any

from app.services.github_client import GitHubClient

_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)
_MAX_PROMPT_CONTEXT_CHARS = 12_000
_CONTEXT_TRUNCATION_NOTICE = (
    "\n\n[Remaining pull request context omitted to fit the model request limit.]"
)


def _bounded_prompt_context(sections: list[str]) -> str:
    """Keep the assembled review context within a safe request-size limit."""
    context = "\n\n".join(sections)
    if len(context) <= _MAX_PROMPT_CONTEXT_CHARS:
        return context
    available_chars = _MAX_PROMPT_CONTEXT_CHARS - len(_CONTEXT_TRUNCATION_NOTICE)
    return context[:available_chars].rstrip() + _CONTEXT_TRUNCATION_NOTICE


def parse_diff_added_lines(patch: str) -> list[tuple[int, int]]:
    """Return contiguous new-file line ranges added by a unified diff."""
    added_lines: list[int] = []
    new_line_number: int | None = None
    old_lines_remaining = 0
    new_lines_remaining = 0

    for line in patch.splitlines():
        match = _HUNK_HEADER.match(line)
        if match:
            new_line_number = int(match.group(3))
            old_lines_remaining = int(match.group(2) or 1)
            new_lines_remaining = int(match.group(4) or 1)
            continue
        if (
            new_line_number is None
            or (old_lines_remaining == 0 and new_lines_remaining == 0)
        ):
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("+") and new_lines_remaining:
            added_lines.append(new_line_number)
            new_line_number += 1
            new_lines_remaining -= 1
        elif line.startswith(" ") and old_lines_remaining and new_lines_remaining:
            new_line_number += 1
            old_lines_remaining -= 1
            new_lines_remaining -= 1
        elif line.startswith("-") and old_lines_remaining:
            old_lines_remaining -= 1

    ranges: list[tuple[int, int]] = []
    for line_number in added_lines:
        if ranges and line_number == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], line_number)
        else:
            ranges.append((line_number, line_number))
    return ranges


def _numbered_source(source_lines: list[str], start: int, end: int) -> str:
    """Format a one-indexed source range for model context."""
    return "\n".join(
        f"{line_number:4} | {source_lines[line_number - 1]}"
        for line_number in range(start, end + 1)
    )


def _merge_ranges(
    ranges: list[tuple[int, int]], line_count: int
) -> list[tuple[int, int]]:
    bounded = sorted(
        (max(1, start), min(line_count, end))
        for start, end in ranges
        if line_count and start <= line_count and end >= 1
    )
    merged: list[tuple[int, int]] = []
    for start, end in bounded:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def extract_enclosing_definitions(
    source_code: str, target_lines: list[tuple[int, int]]
) -> list[dict[str, Any]]:
    """Return definitions overlapping changed lines, with numbered source."""
    source_lines = source_code.splitlines()
    if not source_lines or not target_lines:
        return []

    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        windows = _merge_ranges(
            [
                (start - 25, end + 25)
                for start, end in target_lines
                if start <= end
            ],
            len(source_lines),
        )
        return [
            {
                "name": "modified_context",
                "kind": "context",
                "start_line": start,
                "end_line": end,
                "source": _numbered_source(source_lines, start, end),
            }
            for start, end in windows
        ]

    blocks: list[dict[str, Any]] = []
    definition_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in ast.walk(tree):
        if not isinstance(node, definition_types):
            continue
        end_line = getattr(node, "end_lineno", None)
        if end_line is None or not any(
            node.lineno <= target_end and end_line >= target_start
            for target_start, target_end in target_lines
        ):
            continue

        if isinstance(node, ast.AsyncFunctionDef):
            kind = "async_function"
        elif isinstance(node, ast.FunctionDef):
            kind = "function"
        else:
            kind = "class"
        blocks.append(
            {
                "name": node.name,
                "kind": kind,
                "start_line": node.lineno,
                "end_line": end_line,
                "source": _numbered_source(source_lines, node.lineno, end_line),
            }
        )
    return sorted(blocks, key=lambda block: (block["start_line"], block["end_line"]))


def _module_candidates(module_parts: list[str]) -> list[str]:
    if not module_parts or any(not part.isidentifier() for part in module_parts):
        return []
    module_path = "/".join(module_parts)
    return [f"{module_path}.py", f"{module_path}/__init__.py"]


def extract_local_imports(
    source_code: str, current_file_path: str
) -> list[str]:
    """Resolve relative and ``app`` imports to possible repository Python files."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []

    current_path = PurePosixPath(current_file_path.replace("\\", "/"))
    package_parts = list(current_path.parent.parts)

    candidates: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module_parts = alias.name.split(".")
                if module_parts[0] == "app":
                    candidates.update(_module_candidates(module_parts))
            continue
        if not isinstance(node, ast.ImportFrom):
            continue

        if node.level:
            trim_count = node.level - 1
            if trim_count > len(package_parts):
                continue
            base_parts = package_parts[: len(package_parts) - trim_count]
            module_parts = node.module.split(".") if node.module else []
            resolved_parts = base_parts + module_parts
        elif node.module:
            module_parts = node.module.split(".")
            if not module_parts or module_parts[0] != "app":
                continue
            resolved_parts = module_parts
        else:
            continue

        if node.module:
            candidates.update(_module_candidates(resolved_parts))
            if resolved_parts == ["app"]:
                for alias in node.names:
                    if alias.name != "*":
                        candidates.update(
                            _module_candidates(resolved_parts + [alias.name])
                        )
        else:
            for alias in node.names:
                if alias.name != "*":
                    candidates.update(
                        _module_candidates(resolved_parts + [alias.name])
                    )

    return sorted(candidates)


def _file_import_names(source_code: str, file_path: str) -> list[str]:
    """Return candidate local imports for a Python source file."""
    return extract_local_imports(source_code, file_path)


async def build_pr_review_context(
    github_client: GitHubClient,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    max_files: int = 10,
    max_import_hops: int = 5,
) -> dict[str, Any]:
    """Fetch changed Python files and a bounded set of local import contexts."""
    if max_files < 0:
        raise ValueError("max_files must be non-negative")
    if max_import_hops < 0:
        raise ValueError("max_import_hops must be non-negative")

    pr_files = await github_client.get_pr_files(owner, repo, pr_number)
    python_files = [
        file_info
        for file_info in pr_files
        if isinstance(file_info.get("filename"), str)
        and file_info["filename"].endswith(".py")
    ][:max_files]
    changed_py_files = [file_info["filename"] for file_info in python_files]
    diffs: dict[str, str] = {}
    ast_blocks: dict[str, list[dict[str, Any]]] = {}
    file_sources: dict[str, str] = {}

    for file_info in python_files:
        file_path = file_info["filename"]
        diffs[file_path] = file_info.get("patch") or ""
        if file_info.get("status") == "removed":
            continue
        source = await github_client.get_file_content(
            owner, repo, file_path, head_sha
        )
        if source is None:
            continue
        file_sources[file_path] = source
        ast_blocks[file_path] = extract_enclosing_definitions(
            source, parse_diff_added_lines(diffs[file_path])
        )

    imported_contexts: dict[str, list[dict[str, Any]]] = {}
    if max_import_hops:
        visited = set(changed_py_files)
        queue: deque[tuple[str, int]] = deque(
            (file_path, 1) for file_path in file_sources
        )
        while queue:
            source_path, hop = queue.popleft()
            if hop > max_import_hops:
                continue
            for imported_path in _file_import_names(
                file_sources[source_path], source_path
            ):
                if imported_path in visited:
                    continue
                visited.add(imported_path)
                imported_source = await github_client.get_file_content(
                    owner, repo, imported_path, head_sha
                )
                if imported_source is None:
                    continue
                file_sources[imported_path] = imported_source
                imported_contexts[imported_path] = extract_enclosing_definitions(
                    imported_source,
                    [(1, max(1, len(imported_source.splitlines())))],
                )
                if hop < max_import_hops:
                    queue.append((imported_path, hop + 1))

    sections: list[str] = []
    for file_path in changed_py_files:
        sections.append(f"## Changed file: {file_path}")
        if diffs[file_path]:
            sections.append("### Unified diff\n```diff\n" + diffs[file_path] + "\n```")
        for block in ast_blocks.get(file_path, []):
            sections.append(
                f"### {block['kind']} {block['name']} "
                f"(lines {block['start_line']}-{block['end_line']})\n"
                f"```python\n{block['source']}\n```"
            )
        if file_path not in file_sources:
            sections.append("(File content is unavailable at the pull request head.)")

    for file_path, blocks in imported_contexts.items():
        sections.append(f"## Imported local context: {file_path}")
        for block in blocks:
            sections.append(
                f"### {block['kind']} {block['name']} "
                f"(lines {block['start_line']}-{block['end_line']})\n"
                f"```python\n{block['source']}\n```"
            )
        if not blocks:
            source = file_sources[file_path]
            sections.append(
                "### Module source\n```python\n"
                f"{_numbered_source(source.splitlines(), 1, len(source.splitlines()))}"
                "\n```"
                if source.splitlines()
                else "### Module source\n```python\n```"
            )

    return {
        "changed_py_files": changed_py_files,
        "diffs": diffs,
        "ast_blocks": ast_blocks,
        "imported_contexts": imported_contexts,
        "file_sources": file_sources,
        "changed_line_ranges": {
            file_path: parse_diff_added_lines(diffs[file_path])
            for file_path in changed_py_files
        },
        "prompt_context": _bounded_prompt_context(sections),
    }
