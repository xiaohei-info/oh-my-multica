"""Generic Git branch adapter of the CodeHost port for intranet/non-GitHub repositories.

Delivers directly via Git branches on a configured remote (default ``origin``) targeting a
configured base branch (default ``main``) without requiring ``gh`` or GitHub Pull Requests.
Checks and merges run inside isolated temporary detached worktrees so the user's checkout is
never mutated; merge confirmation is always verified against the real remote via
``git ls-remote`` and ``git merge-base --is-ancestor`` (or exact squash trailers).
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from typing import Iterator
from urllib.parse import unquote, urlparse

from ..core.workitem import (
    MergeCommandResult,
    PullRequestCheckResult,
    PullRequestObservation,
    PullRequestReadiness,
    PullRequestReadinessFailure,
    PullRequestReadinessFailureKind,
    PullRequestState,
)
from .codehost import CodeHost

_DEFAULT_TIMEOUT_SECONDS = 30
_BRANCH_URL_MARKERS = (
    "/-/tree/",
    "/tree/",
    "/src/branch/",
    "/-/commits/",
    "/commits/",
)
_MERGED_BRANCH_TRAILER = "OMAC-Merged-Branch"
_MERGED_HEAD_TRAILER = "OMAC-Merged-Head"
_GIT_FALLBACK_IDENTITY = ("-c", "user.name=OMAC", "-c", "user.email=omac@example.invalid")


class _GitCommandError(Exception):
    def __init__(self, kind: PullRequestReadinessFailureKind, detail: str):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


def _is_valid_branch_name(name: str) -> bool:
    if not name:
        return False
    if (
        name.startswith("-")
        or name.startswith("/")
        or name.endswith("/")
        or name.endswith(".")
        or name.endswith(".lock")
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in name)
        or any(tok in name for tok in ("..", "@{", "\\", "~", "^", ":", "?", "*", "[", "//"))
    ):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))


def parse_branch_ref(pr_url: str, *, remote: str = "origin") -> str | None:
    """Extract a validated Git branch name from a branch ref or intranet Git branch URL."""
    if not isinstance(pr_url, str):
        return None
    raw = pr_url.strip()
    if not raw:
        return None
    for prefix in ("branch:", "git:"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):].strip()
            break

    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        parsed = urlparse(raw)
        candidate: str | None = None
        if parsed.fragment:
            candidate = unquote(parsed.fragment).strip()
        else:
            path = unquote(parsed.path).rstrip("/")
            for marker in _BRANCH_URL_MARKERS:
                idx = path.find(marker)
                if idx != -1:
                    candidate = path[idx + len(marker):].strip("/")
                    break
        if not candidate:
            return None
        raw = candidate

    for ref_prefix in ("refs/heads/", f"refs/remotes/{remote}/", f"{remote}/"):
        if raw.startswith(ref_prefix):
            raw = raw[len(ref_prefix):]
            break

    return raw if _is_valid_branch_name(raw) else None


def _decode_timeout_output(exc: subprocess.TimeoutExpired) -> str:
    return "".join(
        stream.decode("utf-8", errors="replace") if isinstance(stream, bytes) else stream or ""
        for stream in (exc.stdout, exc.stderr)
    )


def _render_command(template: str, *, pr_url: str, branch: str, base_branch: str,
                    remote: str, head_sha: str = "", worktree: str = "") -> str:
    replacements = {
        "{pr_url}": pr_url,
        "{branch}": branch,
        "{base_branch}": base_branch,
        "{remote}": remote,
        "{head_sha}": head_sha,
        "{worktree}": worktree,
    }
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


class GitCodeHost(CodeHost):
    """Pure-Git branch delivery CodeHost adapter for intranet/non-GitHub repositories."""

    def __init__(
        self,
        *,
        base_branch: str = "main",
        remote: str = "origin",
        repo_root: str | os.PathLike[str] = ".",
        merge_strategy: str = "merge",
    ) -> None:
        self.base_branch = base_branch
        self.remote = remote
        self.repo_root = os.fspath(repo_root)
        self.merge_strategy = merge_strategy

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=cwd or self.repo_root,
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout)),
            )
        except FileNotFoundError as exc:
            raise _GitCommandError(PullRequestReadinessFailureKind.MISSING_CLI, str(exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise _GitCommandError(PullRequestReadinessFailureKind.TIMEOUT, str(exc)) from exc

    def _parse_delivery_branch(self, pr_url: str) -> str:
        branch = parse_branch_ref(pr_url, remote=self.remote)
        if not branch:
            raise _GitCommandError(
                PullRequestReadinessFailureKind.COMMAND,
                f"Invalid Git branch delivery reference: {pr_url!r}",
            )
        if branch == self.base_branch:
            raise _GitCommandError(
                PullRequestReadinessFailureKind.COMMAND,
                f"Delivery branch {branch!r} cannot be the same as base branch {self.base_branch!r}",
            )
        return branch

    def _ls_remote_heads(self, branch: str, *, timeout: float = _DEFAULT_TIMEOUT_SECONDS) -> tuple[str, str]:
        branch_ref = f"refs/heads/{branch}"
        base_ref = f"refs/heads/{self.base_branch}"
        proc = self._run_git(
            ["ls-remote", "--heads", self.remote, branch_ref, base_ref],
            timeout=timeout,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "git ls-remote failed").strip()
            raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)
        refs: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                refs[parts[1]] = parts[0]
        branch_sha = refs.get(branch_ref)
        base_sha = refs.get(base_ref)
        if not branch_sha:
            raise _GitCommandError(
                PullRequestReadinessFailureKind.COMMAND,
                f"Remote branch '{self.remote}/{branch}' does not exist",
            )
        if not base_sha:
            raise _GitCommandError(
                PullRequestReadinessFailureKind.COMMAND,
                f"Remote base branch '{self.remote}/{self.base_branch}' does not exist",
            )
        return branch_sha, base_sha

    def _fetch_refs(self, branch: str, *, timeout: float = _DEFAULT_TIMEOUT_SECONDS) -> tuple[str, str]:
        branch_sha, base_sha = self._ls_remote_heads(branch, timeout=timeout)
        proc = self._run_git(
            [
                "fetch", "--no-tags", self.remote,
                f"refs/heads/{branch}",
                f"refs/heads/{self.base_branch}",
            ],
            timeout=timeout,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "git fetch failed").strip()
            raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)
        for sha in (branch_sha, base_sha):
            verify = self._run_git(["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], timeout=timeout)
            if verify.returncode != 0:
                raise _GitCommandError(
                    PullRequestReadinessFailureKind.COMMAND,
                    f"Fetched remote ref commit {sha} is not available locally",
                )
        return branch_sha, base_sha

    def _commit_timestamp(self, rev: str) -> str:
        proc = self._run_git(["show", "-s", "--format=%cI", rev])
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        raise _GitCommandError(
            PullRequestReadinessFailureKind.COMMAND,
            f"Could not read commit timestamp for {rev}",
        )

    def _is_merged(self, branch: str, branch_sha: str, base_sha: str) -> tuple[bool, str | None]:
        anc = self._run_git(["merge-base", "--is-ancestor", branch_sha, base_sha])
        if anc.returncode == 0:
            merges = self._run_git(
                ["rev-list", "--ancestry-path", "--merges", "--reverse", f"{branch_sha}..{base_sha}"],
            )
            merge_commit = merges.stdout.splitlines()[0].strip() if merges.returncode == 0 and merges.stdout.strip() else ""
            merged_at = self._commit_timestamp(merge_commit or branch_sha)
            return True, merged_at
        if anc.returncode != 1:
            detail = (anc.stderr or anc.stdout or "git merge-base --is-ancestor failed").strip()
            raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)

        squash = self._run_git([
            "log",
            "--fixed-strings",
            f"--grep={_MERGED_HEAD_TRAILER}: {branch_sha}",
            f"--grep={_MERGED_BRANCH_TRAILER}: {branch}",
            "--all-match",
            "--format=%cI",
            "-n", "1",
            base_sha,
        ])
        if squash.returncode != 0:
            detail = (squash.stderr or squash.stdout or "git log failed").strip()
            raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)
        ts = squash.stdout.strip()
        if ts:
            return True, ts
        return False, None

    def _has_merge_conflict(self, base_sha: str, branch_sha: str) -> bool:
        proc = self._run_git(["merge-tree", "--write-tree", base_sha, branch_sha])
        if proc.returncode == 0:
            return False
        if proc.returncode == 1:
            return True
        if proc.returncode == 129:
            mb = self._run_git(["merge-base", base_sha, branch_sha])
            if mb.returncode != 0 or not mb.stdout.strip():
                raise _GitCommandError(
                    PullRequestReadinessFailureKind.COMMAND,
                    (mb.stderr or mb.stdout or "git merge-base failed").strip(),
                )
            legacy = self._run_git(["merge-tree", mb.stdout.strip(), base_sha, branch_sha])
            if legacy.returncode != 0:
                raise _GitCommandError(
                    PullRequestReadinessFailureKind.COMMAND,
                    (legacy.stderr or legacy.stdout or "git merge-tree failed").strip(),
                )
            text = legacy.stdout or ""
            return "<<<<<<<" in text or "changed in both" in text
        detail = (proc.stderr or proc.stdout or "git merge-tree failed").strip()
        raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)

    def _identity_args(self, cwd: str) -> list[str]:
        name = self._run_git(["config", "--get", "user.name"], cwd=cwd)
        email = self._run_git(["config", "--get", "user.email"], cwd=cwd)
        if name.returncode == 0 and name.stdout.strip() and email.returncode == 0 and email.stdout.strip():
            return []
        return list(_GIT_FALLBACK_IDENTITY)

    @contextmanager
    def _isolated_worktree(self, commit_sha: str, *, prefix: str, timeout: float) -> Iterator[str]:
        with tempfile.TemporaryDirectory(prefix=prefix) as tmpdir:
            wt_path = os.path.join(tmpdir, "wt")
            added = self._run_git(["worktree", "add", "--detach", wt_path, commit_sha], timeout=timeout)
            if added.returncode != 0:
                detail = (added.stderr or added.stdout or "git worktree add failed").strip()
                raise _GitCommandError(PullRequestReadinessFailureKind.COMMAND, detail)
            try:
                yield wt_path
            finally:
                try:
                    subprocess.run(
                        ["git", "worktree", "remove", "--force", wt_path],
                        cwd=self.repo_root,
                        capture_output=True,
                        text=True,
                        timeout=_DEFAULT_TIMEOUT_SECONDS,
                    )
                except (FileNotFoundError, subprocess.TimeoutExpired):
                    pass

    def read_pull_request_readiness(
        self, pr_url: str,
    ) -> PullRequestReadiness | PullRequestReadinessFailure:
        try:
            branch = self._parse_delivery_branch(pr_url)
            branch_sha, base_sha = self._fetch_refs(branch)
            merged, _ = self._is_merged(branch, branch_sha, base_sha)
            if merged:
                return PullRequestReadiness(False, "MERGED", head_sha=branch_sha)
            ahead = self._run_git(["rev-list", "--count", f"{base_sha}..{branch_sha}"])
            if ahead.returncode != 0:
                return PullRequestReadinessFailure(
                    PullRequestReadinessFailureKind.COMMAND,
                    (ahead.stderr or ahead.stdout or "git rev-list failed").strip(),
                )
            try:
                commit_count = int(ahead.stdout.strip())
            except ValueError:
                return PullRequestReadinessFailure(
                    PullRequestReadinessFailureKind.MALFORMED,
                    f"unexpected rev-list count: {ahead.stdout!r}",
                )
            if commit_count <= 0:
                return PullRequestReadinessFailure(
                    PullRequestReadinessFailureKind.COMMAND,
                    f"Branch '{branch}' has no new commits ahead of '{self.remote}/{self.base_branch}'",
                )
            if self._has_merge_conflict(base_sha, branch_sha):
                return PullRequestReadiness(False, "CONFLICTING", head_sha=branch_sha)
            return PullRequestReadiness(False, "OPEN", head_sha=branch_sha)
        except _GitCommandError as exc:
            return PullRequestReadinessFailure(exc.kind, exc.detail)

    def check_pull_request(
        self, pr_url: str, command: str, timeout_seconds: int,
        pending_exit_code: int | None = None,
    ) -> PullRequestCheckResult:
        if not command or not command.strip():
            return PullRequestCheckResult(True, 0, "")
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        try:
            branch = self._parse_delivery_branch(pr_url)
            branch_sha, _ = self._fetch_refs(branch, timeout=max(1.0, deadline - time.monotonic()))
            with self._isolated_worktree(
                branch_sha, prefix="omac-git-check-", timeout=max(1.0, deadline - time.monotonic()),
            ) as wt_path:
                rendered = _render_command(
                    command,
                    pr_url=pr_url,
                    branch=branch,
                    base_branch=self.base_branch,
                    remote=self.remote,
                    head_sha=branch_sha,
                    worktree=wt_path,
                )
                env = {
                    **os.environ,
                    "OMAC_PR_URL": pr_url,
                    "OMAC_BRANCH": branch,
                    "OMAC_BASE_BRANCH": self.base_branch,
                    "OMAC_HEAD_SHA": branch_sha,
                }
                remaining = max(1.0, deadline - time.monotonic())
                proc = subprocess.run(
                    rendered, shell=True, cwd=wt_path, env=env,
                    capture_output=True, text=True, timeout=remaining,
                )
        except subprocess.TimeoutExpired as exc:
            return PullRequestCheckResult(False, None, _decode_timeout_output(exc), timed_out=True)
        except FileNotFoundError as exc:
            return PullRequestCheckResult(False, None, str(exc))
        except _GitCommandError as exc:
            timed_out = exc.kind == PullRequestReadinessFailureKind.TIMEOUT
            return PullRequestCheckResult(False, None, exc.detail, timed_out=timed_out)

        output = (proc.stdout or "") + (proc.stderr or "")
        pending = pending_exit_code is not None and proc.returncode == pending_exit_code
        return PullRequestCheckResult(proc.returncode == 0, proc.returncode, output, pending=pending)

    def request_pull_request_merge(
        self, pr_url: str, command: str, timeout_seconds: int,
    ) -> MergeCommandResult:
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        try:
            branch = self._parse_delivery_branch(pr_url)
        except _GitCommandError as exc:
            return MergeCommandResult(False, None, exc.detail)

        if command and command.strip():
            rendered = _render_command(
                command,
                pr_url=pr_url,
                branch=branch,
                base_branch=self.base_branch,
                remote=self.remote,
            )
            try:
                proc = subprocess.run(
                    rendered, shell=True, cwd=self.repo_root,
                    capture_output=True, text=True, timeout=max(1, int(timeout_seconds)),
                )
            except subprocess.TimeoutExpired as exc:
                return MergeCommandResult(False, None, _decode_timeout_output(exc), timed_out=True)
            except FileNotFoundError as exc:
                return MergeCommandResult(False, None, str(exc))
            return MergeCommandResult(
                proc.returncode == 0, proc.returncode, (proc.stdout or "") + (proc.stderr or ""),
            )

        try:
            branch_sha, base_sha = self._fetch_refs(branch, timeout=max(1.0, deadline - time.monotonic()))
            merged, _ = self._is_merged(branch, branch_sha, base_sha)
            if merged:
                return MergeCommandResult(True, 0, "Already merged")
            with self._isolated_worktree(
                base_sha, prefix="omac-git-merge-", timeout=max(1.0, deadline - time.monotonic()),
            ) as wt_path:
                result = self._merge_in_worktree(
                    wt_path, branch=branch, branch_sha=branch_sha, deadline=deadline,
                )
                if not result.succeeded:
                    return result
                push = self._run_git(
                    ["push", self.remote, f"HEAD:refs/heads/{self.base_branch}"],
                    cwd=wt_path,
                    timeout=max(1.0, deadline - time.monotonic()),
                )
                output = result.output + (push.stdout or "") + (push.stderr or "")
                return MergeCommandResult(push.returncode == 0, push.returncode, output)
        except _GitCommandError as exc:
            timed_out = exc.kind == PullRequestReadinessFailureKind.TIMEOUT
            return MergeCommandResult(False, None, exc.detail, timed_out=timed_out)

    def _merge_in_worktree(
        self, wt_path: str, *, branch: str, branch_sha: str, deadline: float,
    ) -> MergeCommandResult:
        identity = self._identity_args(wt_path)
        remaining = max(1.0, deadline - time.monotonic())
        if self.merge_strategy == "ff-only":
            proc = self._run_git(["merge", "--ff-only", branch_sha], cwd=wt_path, timeout=remaining)
            return MergeCommandResult(
                proc.returncode == 0, proc.returncode, (proc.stdout or "") + (proc.stderr or ""),
            )
        if self.merge_strategy == "squash":
            squash = self._run_git(["merge", "--squash", branch_sha], cwd=wt_path, timeout=remaining)
            out = (squash.stdout or "") + (squash.stderr or "")
            if squash.returncode != 0:
                return MergeCommandResult(False, squash.returncode, out)
            message = (
                f"Merge branch '{branch}' into {self.base_branch}\n\n"
                f"{_MERGED_BRANCH_TRAILER}: {branch}\n"
                f"{_MERGED_HEAD_TRAILER}: {branch_sha}\n"
            )
            commit = self._run_git(
                [*identity, "commit", "--allow-empty", "-m", message],
                cwd=wt_path,
                timeout=max(1.0, deadline - time.monotonic()),
            )
            out += (commit.stdout or "") + (commit.stderr or "")
            return MergeCommandResult(commit.returncode == 0, commit.returncode, out)

        proc = self._run_git(
            [*identity, "merge", "--no-edit", "-m", f"Merge branch '{branch}' into {self.base_branch}", branch_sha],
            cwd=wt_path,
            timeout=remaining,
        )
        return MergeCommandResult(
            proc.returncode == 0, proc.returncode, (proc.stdout or "") + (proc.stderr or ""),
        )

    def observe_pull_request(self, pr_url: str) -> PullRequestObservation:
        try:
            branch = self._parse_delivery_branch(pr_url)
            branch_sha, base_sha = self._fetch_refs(branch)
            merged, merged_at = self._is_merged(branch, branch_sha, base_sha)
            if merged:
                return PullRequestObservation(PullRequestState.MERGED, merged_at=merged_at)
            conflicting = self._has_merge_conflict(base_sha, branch_sha)
            return PullRequestObservation(PullRequestState.OPEN, conflicting=conflicting)
        except _GitCommandError as exc:
            return PullRequestObservation(PullRequestState.UNKNOWN, detail=exc.detail)
