"""Verify generated patches and regression tests in an isolated environment."""

import asyncio
import base64
import os
import re
import shlex
import sys
import sysconfig
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.config import settings

_TIMEOUT_SECONDS = 90
_LOG_LIMIT = 20_000
_GITHUB_COMPONENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_SHA = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


class _CommandResult:
    """Normalized output from local or remote sandbox command execution."""

    def __init__(
        self,
        exit_code: int,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
    ) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out


def _safe_component(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and bool(_GITHUB_COMPONENT.fullmatch(value))
    )


def _truncate(value: str) -> str:
    if len(value) <= _LOG_LIMIT:
        return value
    return value[:_LOG_LIMIT] + "\n... output truncated ..."


def _format_result(label: str, result: _CommandResult) -> str:
    sections = [f"[{label}] exit code: {result.exit_code}"]
    if result.stdout.strip():
        sections.append("stdout:\n" + _truncate(result.stdout))
    if result.stderr.strip():
        sections.append("stderr:\n" + _truncate(result.stderr))
    return "\n".join(sections)


def _local_environment() -> dict[str, str]:
    """Build a minimal environment for commands that execute untrusted tests."""
    allowed = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
    environment = {
        key: os.environ[key] for key in allowed if key in os.environ
    }
    environment.update(
        {
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
    )
    return environment


async def _run_local(
    command: Sequence[str],
    *,
    cwd: str | Path | None,
    env: Mapping[str, str],
    timeout: float,
) -> _CommandResult:
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError:
        process.kill()
        stdout, stderr = await process.communicate()
        return _CommandResult(
            124,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace") + "\nCommand timed out.",
            timed_out=True,
        )
    return _CommandResult(
        process.returncode or 0,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


def _git_auth_environment() -> dict[str, str]:
    environment = _local_environment()
    token = settings.GITHUB_TOKEN
    if token:
        credentials = base64.b64encode(
            f"x-access-token:{token}".encode("utf-8")
        ).decode("ascii")
        environment.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
            }
        )
    return environment


async def _verify_local(
    owner: str,
    repo: str,
    head_sha: str,
    patch_diff: str,
    regression_tests: str,
) -> dict[str, str]:
    logs: list[str] = []
    started = time.monotonic()

    def remaining() -> float:
        value = _TIMEOUT_SECONDS - (time.monotonic() - started)
        if value <= 0:
            raise TimeoutError("Verification exceeded the 90-second limit.")
        return value

    def python_in_venv(venv_dir: Path) -> str:
        base_paths = {
            "base": str(venv_dir),
            "platbase": str(venv_dir),
            "installed_base": str(venv_dir),
            "installed_platbase": str(venv_dir),
        }
        scripts_dir = Path(sysconfig.get_path("scripts", vars=base_paths))
        executable_suffix = sysconfig.get_config_var("EXE") or ""
        return str(scripts_dir / f"python{executable_suffix}")

    with tempfile.TemporaryDirectory(prefix="reposentry-verify-") as temp_dir:
        root = Path(temp_dir)
        checkout = root / "repository"
        venv_dir = root / "venv"
        test_dir = checkout / "tests"
        environment = _local_environment()
        git_environment = _git_auth_environment()

        clone = await _run_local(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--no-checkout",
                f"https://github.com/{owner}/{repo}.git",
                str(checkout),
            ],
            cwd=root,
            env=git_environment,
            timeout=remaining(),
        )
        logs.append(_format_result("clone", clone))
        if clone.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        fetch = await _run_local(
            ["git", "fetch", "--depth", "1", "origin", head_sha],
            cwd=checkout,
            env=git_environment,
            timeout=remaining(),
        )
        logs.append(_format_result("fetch head", fetch))
        if fetch.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        checkout_result = await _run_local(
            ["git", "checkout", "--detach", "FETCH_HEAD"],
            cwd=checkout,
            env=environment,
            timeout=remaining(),
        )
        logs.append(_format_result("checkout head", checkout_result))
        if checkout_result.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        create_venv = await _run_local(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=root,
            env=environment,
            timeout=remaining(),
        )
        logs.append(_format_result("create test environment", create_venv))
        if create_venv.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        python = python_in_venv(venv_dir)
        pytest_check = await _run_local(
            [python, "-m", "pytest", "--version"],
            cwd=checkout,
            env=environment,
            timeout=remaining(),
        )
        if pytest_check.exit_code:
            install = await _run_local(
                [python, "-m", "pip", "install", "-q", "pytest"],
                cwd=checkout,
                env=environment,
                timeout=remaining(),
            )
            logs.append(_format_result("install pytest", install))
            if install.exit_code:
                return {"status": "ERROR", "logs": "\n\n".join(logs)}
        else:
            logs.append("pytest is already installed in the temporary environment.")

        test_dir.mkdir(parents=True, exist_ok=True)
        (test_dir / "test_reposentry_regression.py").write_text(
            regression_tests, encoding="utf-8"
        )
        before = await _run_local(
            [python, "-m", "pytest", "tests/test_reposentry_regression.py"],
            cwd=checkout,
            env=environment,
            timeout=remaining(),
        )
        logs.append(_format_result("before patch", before))
        if before.timed_out:
            logs.append(
                "The pre-patch tests timed out and cannot establish a failing "
                "regression case."
            )
            return {"status": "PATCH_FAILED", "logs": "\n\n".join(logs)}
        if before.exit_code == 0:
            logs.append(
                "Regression tests already pass before applying the patch; "
                "fail-to-pass behavior is not demonstrated."
            )

        patch_path = checkout / "fix.patch"
        patch_path.write_text(patch_diff, encoding="utf-8")
        apply_patch = await _run_local(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=checkout,
            env=environment,
            timeout=remaining(),
        )
        logs.append(_format_result("apply patch", apply_patch))
        if apply_patch.exit_code:
            return {"status": "PATCH_FAILED", "logs": "\n\n".join(logs)}

        after = await _run_local(
            [python, "-m", "pytest", "tests/test_reposentry_regression.py"],
            cwd=checkout,
            env=environment,
            timeout=remaining(),
        )
        logs.append(_format_result("after patch", after))
        if after.timed_out:
            logs.append("The post-patch tests timed out.")
            return {"status": "PATCH_FAILED", "logs": "\n\n".join(logs)}
        if after.exit_code == 0 and before.exit_code != 0:
            status = "VERIFIED_F2P"
        else:
            status = "PATCH_FAILED"
            if after.exit_code == 0:
                logs.append(
                    "Patch tests pass, but the tests did not fail before the patch."
                )
        return {"status": status, "logs": "\n\n".join(logs)}


async def _verify_e2b(
    owner: str,
    repo: str,
    head_sha: str,
    patch_diff: str,
    regression_tests: str,
) -> dict[str, str]:
    """Run the verification pipeline using an ephemeral E2B sandbox."""
    from e2b_code_interpreter import AsyncSandbox

    logs: list[str] = []
    sandbox: Any | None = None
    started = time.monotonic()
    workdir = f"/tmp/reposentry-{uuid.uuid4().hex}"

    def remaining() -> float:
        value = _TIMEOUT_SECONDS - (time.monotonic() - started)
        if value <= 0:
            raise TimeoutError("Verification exceeded the 90-second limit.")
        return value

    async def run(
        command: Sequence[str],
        label: str,
        envs: Mapping[str, str] | None = None,
    ) -> _CommandResult:
        command_options: dict[str, Any] = {
            "cwd": workdir,
            "timeout": remaining(),
        }
        if envs:
            command_options["envs"] = dict(envs)
        result = await asyncio.wait_for(
            sandbox.commands.run(shlex.join(list(command)), **command_options),
            timeout=remaining(),
        )
        normalized = _CommandResult(
            int(getattr(result, "exit_code", 0) or 0),
            str(getattr(result, "stdout", "") or ""),
            str(getattr(result, "stderr", "") or ""),
        )
        logs.append(_format_result(label, normalized))
        return normalized

    try:
        sandbox = await asyncio.wait_for(
            AsyncSandbox.create(
                api_key=settings.E2B_API_KEY,
                timeout=_TIMEOUT_SECONDS + 15,
            ),
            timeout=remaining(),
        )
        await run(["mkdir", "-p", workdir], "create workspace")

        auth_environment: dict[str, str] = {}
        token = settings.GITHUB_TOKEN
        if token:
            credentials = base64.b64encode(
                f"x-access-token:{token}".encode("utf-8")
            ).decode("ascii")
            auth_environment = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
            }
        clone = await run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--no-checkout",
                f"https://github.com/{owner}/{repo}.git",
                "repository",
            ],
            "clone",
            envs=auth_environment,
        )
        if clone.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        fetch = await run(
            ["git", "fetch", "--depth", "1", "origin", head_sha],
            "fetch head",
            envs=auth_environment,
        )
        if fetch.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}
        checkout = await run(
            ["git", "checkout", "--detach", "FETCH_HEAD"],
            "checkout head",
        )
        if checkout.exit_code:
            return {"status": "ERROR", "logs": "\n\n".join(logs)}

        await run(["mkdir", "-p", "tests"], "create test directory")
        await sandbox.files.write(
            f"{workdir}/tests/test_reposentry_regression.py", regression_tests
        )
        check_pytest = await run(
            ["python3", "-m", "pytest", "--version"], "check pytest"
        )
        if check_pytest.exit_code:
            install = await run(
                ["python3", "-m", "pip", "install", "-q", "pytest"],
                "install pytest",
            )
            if install.exit_code:
                return {"status": "ERROR", "logs": "\n\n".join(logs)}

        before = await run(
            [
                "python3",
                "-m",
                "pytest",
                "tests/test_reposentry_regression.py",
            ],
            "before patch",
        )
        if before.exit_code == 0:
            logs.append(
                "Regression tests already pass before applying the patch; "
                "fail-to-pass behavior is not demonstrated."
            )

        await sandbox.files.write(f"{workdir}/fix.patch", patch_diff)
        apply_patch = await run(
            ["git", "apply", "--whitespace=nowarn", "fix.patch"],
            "apply patch",
        )
        if apply_patch.exit_code:
            return {"status": "PATCH_FAILED", "logs": "\n\n".join(logs)}

        after = await run(
            [
                "python3",
                "-m",
                "pytest",
                "tests/test_reposentry_regression.py",
            ],
            "after patch",
        )
        if after.exit_code == 0 and before.exit_code != 0:
            return {"status": "VERIFIED_F2P", "logs": "\n\n".join(logs)}
        if after.exit_code == 0:
            logs.append(
                "Patch tests pass, but the tests did not fail before the patch."
            )
        return {"status": "PATCH_FAILED", "logs": "\n\n".join(logs)}
    finally:
        if sandbox is not None:
            await sandbox.kill()


async def verify_patch_and_tests(
    owner: str,
    repo: str,
    head_sha: str,
    patch_diff: str,
    regression_tests: str,
) -> dict[str, str]:
    """Verify that regression tests fail before and pass after a patch."""
    if (
        not _safe_component(owner)
        or not _safe_component(repo.removesuffix(".git"))
        or not _GIT_SHA.fullmatch(head_sha)
    ):
        return {
            "status": "ERROR",
            "logs": "Invalid GitHub owner, repository, or full commit SHA.",
        }

    normalized_repo = repo.removesuffix(".git")
    if not settings.E2B_API_KEY:
        return {
            "status": "ERROR",
            "logs": (
                "Patch and regression tests were generated but not executed. "
                "Set E2B_API_KEY to verify them in an isolated sandbox."
            ),
        }

    try:
        return await _verify_e2b(
            owner, normalized_repo, head_sha, patch_diff, regression_tests
        )
    except TimeoutError as error:
        return {"status": "ERROR", "logs": str(error)}
    except Exception as error:
        return {
            "status": "ERROR",
            "logs": (
                "Verification could not be completed: "
                f"{type(error).__name__}: {error}"
            ),
        }
