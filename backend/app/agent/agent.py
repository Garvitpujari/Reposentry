"""LangGraph workflow for auditing and proposing Python pull request fixes."""

import json
import logging
import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Literal, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_groq import ChatGroq
from langgraph.graph import END, StateGraph
from pydantic import BaseModel, ConfigDict, field_validator

from app.config import settings
from app.models.schemas import BugFinding, DeveloperExplanation

logger = logging.getLogger(__name__)

_UNIFIED_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$"
)


class AgentState(TypedDict):
    """State carried between pull request review graph nodes."""

    pr_context: str
    changed_files: list[str]
    source_files: dict[str, str]
    changed_line_ranges: dict[str, list[tuple[int, int]]]
    summary: str
    bugs: list[dict[str, Any]]
    patch_diff: str | None
    regression_tests: str | None
    retry_count: int
    sandbox_feedback: str | None


class BugAuditOutput(BaseModel):
    """Structured output from the bug-audit step."""

    model_config = ConfigDict(extra="forbid")

    summary: str
    bugs: list[BugFinding]


class FixAndTestOutput(BaseModel):
    """Structured patch and regression test output."""

    model_config = ConfigDict(extra="forbid")

    patch_diff: str
    regression_tests: str

    @field_validator("patch_diff")
    @classmethod
    def validate_unified_diff(cls, value: str) -> str:
        lines = value.splitlines()
        if (
            len(lines) < 3
            or not lines[0].startswith("--- a/")
            or not lines[1].startswith("+++ b/")
            or not any(
                line == "@@" or _UNIFIED_HUNK_HEADER.match(line)
                for line in lines[2:]
            )
        ):
            raise ValueError(
                "patch_diff must be a unified diff starting with --- a/ and +++ b/"
            )
        return value

    @classmethod
    def normalize_unified_diff(
        cls,
        patch_diff: str,
        source_files: dict[str, str],
        changed_line_ranges: dict[str, list[tuple[int, int]]] | None = None,
    ) -> str:
        """Fill in omitted hunk ranges when they can be located unambiguously."""
        lines = patch_diff.splitlines()
        normalized: list[str] = []
        current_file: str | None = None
        line_deltas: dict[str, int] = {}
        index = 0

        while index < len(lines):
            line = lines[index]
            if line in {"*** Begin Patch", "*** End Patch"}:
                index += 1
                continue
            if line.startswith("--- a/"):
                current_file = line[6:].split("\t", 1)[0]
                normalized.append(line)
                index += 1
                continue
            if line.startswith("+++ b/"):
                normalized.append(line)
                index += 1
                continue

            hunk_match = _UNIFIED_HUNK_HEADER.match(line)
            if line != "@@" and hunk_match is None:
                normalized.append(line)
                index += 1
                continue
            if current_file is None:
                raise ValueError("Patch hunk is missing its file header.")

            body_end = index + 1
            while body_end < len(lines):
                next_line = lines[body_end]
                if (
                    next_line == "@@"
                    or _UNIFIED_HUNK_HEADER.match(next_line)
                    or next_line.startswith("--- a/")
                    or next_line in {"*** Begin Patch", "*** End Patch"}
                ):
                    break
                body_end += 1
            body = lines[index + 1 : body_end]
            old_count = sum(
                line.startswith((" ", "-"))
                for line in body
                if not line.startswith("\\")
            )
            new_count = sum(
                line.startswith((" ", "+"))
                for line in body
                if not line.startswith("\\")
            )

            if hunk_match is None:
                source = source_files.get(current_file)
                if source is None:
                    raise ValueError(
                        f"Cannot locate an unnumbered patch hunk in {current_file}."
                    )
                old_lines = [
                    line[1:]
                    for line in body
                    if line.startswith((" ", "-"))
                ]
                if not old_lines:
                    raise ValueError(
                        f"Cannot locate an insertion-only patch hunk in {current_file}."
                    )
                source_lines = source.splitlines()
                matches = [
                    start
                    for start in range(len(source_lines) - len(old_lines) + 1)
                    if source_lines[start : start + len(old_lines)] == old_lines
                ]
                target_ranges = (changed_line_ranges or {}).get(current_file, [])
                if len(matches) > 1 and target_ranges:
                    def distance(match_start: int) -> int:
                        hunk_start = match_start + 1
                        hunk_end = hunk_start + len(old_lines) - 1
                        return min(
                            max(
                                0,
                                target_start - hunk_end,
                                hunk_start - target_end,
                            )
                            for target_start, target_end in target_ranges
                        )

                    closest_distance = min(map(distance, matches))
                    matches = [
                        match for match in matches
                        if distance(match) == closest_distance
                    ]
                if len(matches) != 1:
                    raise ValueError(
                        f"Cannot uniquely locate an unnumbered patch hunk in {current_file}."
                    )
                old_start = matches[0] + 1
                new_start = old_start + line_deltas.get(current_file, 0)
                normalized.append(
                    f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"
                )
            else:
                normalized.append(line)
                old_count = int(hunk_match.group(2) or 1)
                new_count = int(hunk_match.group(4) or 1)

            normalized.extend(body)
            line_deltas[current_file] = (
                line_deltas.get(current_file, 0) + new_count - old_count
            )
            index = body_end

        return "\n".join(normalized)

    @field_validator("regression_tests")
    @classmethod
    def validate_regression_tests(cls, value: str) -> str:
        if not value.strip() or "def test_" not in value:
            raise ValueError("regression_tests must contain at least one pytest test")
        return value


@lru_cache(maxsize=1)
def _chat_model() -> ChatGroq:
    """Create the configured Groq model lazily, once per process."""
    return ChatGroq(
        api_key=settings.GROQ_API_KEY,
        model=settings.GROQ_MODEL,
        max_tokens=3072,
        temperature=0.1,
    )


def _as_bug_dicts(
    bugs: list[BugFinding] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate bug data and normalize it for LangGraph state."""
    validated = [
        bug if isinstance(bug, BugFinding) else BugFinding.model_validate(bug)
        for bug in bugs
    ]
    return [bug.model_dump() for bug in validated]


async def audit_code_node(state: AgentState) -> dict[str, Any]:
    """Audit the supplied diff context for concrete, evidence-backed bugs."""
    if state["bugs"]:
        return {
            "summary": state["summary"]
            or "Using the supplied bug findings for patch generation.",
            "bugs": _as_bug_dicts(state["bugs"]),
            "patch_diff": None,
            "regression_tests": None,
        }

    system_prompt = (
        "You are a careful senior Python reviewer. Identify only real, concrete bugs "
        "in the provided pull request context: logic errors, unhandled exceptions, "
        "edge cases, async/concurrency issues, or security flaws. Do not report "
        "style issues. Findings must be grounded strictly in displayed code and "
        "exact line numbers, and each finding must explain concrete evidence. "
        "Return an empty bugs list when no actionable bug is demonstrated. "
        "Return only a JSON object matching this schema:\n"
        + json.dumps(BugAuditOutput.model_json_schema())
    )
    user_prompt = (
        "Changed files:\n"
        + "\n".join(state["changed_files"])
        + "\n\nPull request context:\n"
        + state["pr_context"]
    )
    try:
        result = await _chat_model().with_structured_output(
            BugAuditOutput, method="json_mode"
        ).ainvoke(
            [
                ("system", system_prompt),
                ("human", user_prompt),
            ]
        )
        audit = (
            result
            if isinstance(result, BugAuditOutput)
            else BugAuditOutput.model_validate(result)
        )
    except Exception as error:
        logger.exception("The Groq request failed while creating a bug audit.")
        raise RuntimeError(
            "The Groq request failed while creating a bug audit. Check "
            "GROQ_MODEL, API-key access, and the backend logs."
        ) from error

    return {
        "summary": audit.summary,
        "bugs": _as_bug_dicts(audit.bugs),
        "patch_diff": None,
        "regression_tests": None,
    }


async def explain_changes(
    bug_audit: Mapping[str, Any],
    fix_patch: str,
    sandbox_logs: str,
) -> DeveloperExplanation:
    """Explain a verified patch using its audit findings and F2P evidence."""
    system_prompt = (
        "You explain verified code fixes to developers. Ground every statement "
        "only in the supplied audit, unified diff, and sandbox logs. Keep "
        "root_cause to 1-2 sentences, changes_made as concise bullets, "
        "verification_summary specific about the fail-to-pass evidence, and "
        "merge_readiness_note brief and candid about residual risk. Do not "
        "claim tests passed unless the logs demonstrate it. Return only a JSON "
        "object matching this schema:\n"
        + json.dumps(DeveloperExplanation.model_json_schema())
    )
    user_prompt = (
        f"Bug audit:\n{json.dumps(bug_audit)}\n\n"
        f"Verified fix patch:\n{fix_patch}\n\n"
        f"Fail-to-Pass sandbox logs:\n{sandbox_logs}"
    )
    try:
        result = await _chat_model().with_structured_output(
            DeveloperExplanation, method="json_mode"
        ).ainvoke(
            [("system", system_prompt), ("human", user_prompt)]
        )
        return (
            result
            if isinstance(result, DeveloperExplanation)
            else DeveloperExplanation.model_validate(result)
        )
    except Exception as error:
        logger.exception("The Groq request failed while explaining a verified patch.")
        raise RuntimeError(
            "The Groq request failed while explaining a verified patch. Check "
            "GROQ_MODEL, API-key access, and the backend logs."
        ) from error


async def run_reanalysis(
    pr_context: str,
    changed_files: list[str],
) -> dict[str, Any]:
    """Run the existing audit node on the updated PR without generating a patch."""
    state: AgentState = {
        "pr_context": pr_context,
        "changed_files": changed_files,
        "source_files": {},
        "changed_line_ranges": {},
        "summary": "",
        "bugs": [],
        "patch_diff": None,
        "regression_tests": None,
        "retry_count": 0,
        "sandbox_feedback": None,
    }
    audit = await audit_code_node(state)
    return {"summary": audit["summary"], "bugs": audit["bugs"]}


async def generate_fix_and_tests_node(state: AgentState) -> dict[str, Any]:
    """Generate a minimal fix and runnable tests for identified bugs."""
    bugs = _as_bug_dicts(state["bugs"])
    if not bugs:
        return {"patch_diff": None, "regression_tests": None}

    system_prompt = (
        "You generate minimal, correct Python fixes and regression tests. Return a "
        "standard Git unified diff in patch_diff. Its first two lines must be "
        "'--- a/<path>' and '+++ b/<path>', followed by hunks such as "
        "'@@ -10,2 +10,3 @@'. The diff must begin at character 1 and must not "
        "use apply_patch markers such as '*** Begin Patch', '*** Update File', "
        "or '*** End Patch'. For multiple files, include standard ---/+++ "
        "headers and numbered hunks for each file in the same diff. The "
        "regression_tests value must be a complete standalone pytest file that "
        "reproduces every listed bug, fails before the patch, and passes after "
        "it. Use only repository code and facts provided in context; do not "
        "invent APIs or dependencies. Keep the patch focused and preserve "
        "unrelated behavior. Return only a JSON object matching this schema:\n"
        + json.dumps(FixAndTestOutput.model_json_schema())
    )
    user_prompt = (
        f"Changed files:\n{chr(10).join(state['changed_files'])}\n\n"
        f"Review summary:\n{state['summary']}\n\n"
        f"Confirmed bugs:\n{bugs!r}\n\n"
        f"Pull request context:\n{state['pr_context']}"
    )
    if state["sandbox_feedback"]:
        user_prompt += (
            "\n\nPrevious sandbox verification failed. Incorporate these logs "
            "when repairing the patch or tests:\n"
            + state["sandbox_feedback"]
        )

    structured_model = _chat_model().with_structured_output(
        FixAndTestOutput, method="json_mode"
    )
    messages = [
        ("system", system_prompt),
        ("human", user_prompt),
    ]
    try:
        try:
            result = await structured_model.ainvoke(messages)
        except OutputParserException:
            logger.warning(
                "Groq returned an invalid patch format; retrying patch generation once."
            )
            retry_messages = [
                ("system", system_prompt),
                (
                    "human",
                    user_prompt
                    + "\n\nCorrection: the previous patch was invalid. Return "
                    "a standard unified diff with numbered hunk headers (for "
                    "example, '@@ -4,2 +4,3 @@'). Do not use bare '@@' or any "
                    "'*** Begin Patch'/'*** End Patch' markers. Return the "
                    "regression test file as before.",
                ),
            ]
            result = await structured_model.ainvoke(retry_messages)
        output = (
            result
            if isinstance(result, FixAndTestOutput)
            else FixAndTestOutput.model_validate(result)
        )
        output = FixAndTestOutput(
            patch_diff=FixAndTestOutput.normalize_unified_diff(
                output.patch_diff,
                state["source_files"],
                state["changed_line_ranges"],
            ),
            regression_tests=output.regression_tests,
        )
    except Exception as error:
        logger.exception("The Groq request failed while generating a patch.")
        raise RuntimeError(
            "The Groq request failed while generating a patch. Check "
            "GROQ_MODEL, API-key access, and the backend logs."
        ) from error

    return {
        "patch_diff": output.patch_diff,
        "regression_tests": output.regression_tests,
    }


def _route_after_audit(state: AgentState) -> Literal["generate", "end"]:
    return "generate" if state["bugs"] else "end"


def _build_review_graph():
    graph = StateGraph(AgentState)
    graph.add_node("audit_code", audit_code_node)
    graph.add_node("generate_fix_and_tests", generate_fix_and_tests_node)
    graph.set_entry_point("audit_code")
    graph.add_conditional_edges(
        "audit_code",
        _route_after_audit,
        {"generate": "generate_fix_and_tests", "end": END},
    )
    graph.add_edge("generate_fix_and_tests", END)
    return graph.compile()


async def run_pr_review_agent(
    pr_context: str,
    changed_files: list[str],
    sandbox_feedback: str | None = None,
    existing_bugs: list[dict[str, Any]] | None = None,
    source_files: dict[str, str] | None = None,
    changed_line_ranges: dict[str, list[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    """Run the asynchronous pull request audit and optional fix workflow."""
    initial_state: AgentState = {
        "pr_context": pr_context,
        "changed_files": changed_files,
        "source_files": source_files or {},
        "changed_line_ranges": changed_line_ranges or {},
        "summary": "",
        "bugs": _as_bug_dicts(existing_bugs or []),
        "patch_diff": None,
        "regression_tests": None,
        "retry_count": 1 if sandbox_feedback else 0,
        "sandbox_feedback": sandbox_feedback,
    }
    final_state = await _build_review_graph().ainvoke(initial_state)
    return {
        "summary": final_state["summary"],
        "bugs": final_state["bugs"],
        "patch_diff": final_state["patch_diff"],
        "regression_tests": final_state["regression_tests"],
    }
