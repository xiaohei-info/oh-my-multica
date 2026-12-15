"""GitCodeHost & custom base_branch: pure unit tests and real bare-Git integration tests."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from omac.cli import exit_codes
from omac.cli.main import main
from omac.core import config as config_mod
from omac.core.gitsync import ensure_config_synced
from omac.core.manifest import Contract, Manifest, Node, save_manifest
from omac.core.taskmeta import Bounces, TaskKind, TaskPhase
from omac.core.workitem import (
    PullRequestReadiness,
    PullRequestReadinessFailure,
    PullRequestReadinessFailureKind,
    PullRequestState,
    WorkItem,
    WorkItemStatus,
)
from omac.engines import code_host_for, engine_from_config
from omac.engines.git_codehost import GitCodeHost, parse_branch_ref
from omac.engines.github import GitHubCodeHost
from omac.engines.models import EngineConfig
from omac.engines.multica import MulticaStore
from omac.errors import ValidationError
from omac.pipeline import amendment as amendment_mod
from omac.pipeline import delivery, dispatch


# ── helpers for real bare-git integration tests ──────────────────────────────

def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=check,
    )


def _setup_intranet_repo(tmp_path: Path, base_branch: str = "feature/constellation") -> dict[str, Path]:
    """Create a bare origin + controller checkout + worker clone on a custom base branch."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--initial-branch", base_branch)

    controller = tmp_path / "controller"
    _git(tmp_path, "clone", str(bare), str(controller))
    _git(controller, "config", "user.name", "Test User")
    _git(controller, "config", "user.email", "test@example.test")
    _git(controller, "checkout", "-b", base_branch)
    (controller / "app.txt").write_text("base-v1\n", encoding="utf-8")
    (controller / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(controller, "add", "app.txt", "README.md")
    _git(controller, "commit", "-m", "init base branch")
    _git(controller, "push", "-u", "origin", base_branch)
    _git(bare, "symbolic-ref", "HEAD", f"refs/heads/{base_branch}")

    worker = tmp_path / "worker"
    _git(tmp_path, "clone", str(bare), str(worker))
    _git(worker, "config", "user.name", "Test User")
    _git(worker, "config", "user.email", "test@example.test")
    _git(worker, "checkout", base_branch)
    return {"bare": bare, "controller": controller, "worker": worker}


def _push_feature_branch(
    worker: Path, base_branch: str, branch: str, files: dict[str, str], message: str = "feat commit",
) -> str:
    _git(worker, "fetch", "origin", base_branch)
    _git(worker, "checkout", "-B", branch, f"origin/{base_branch}")
    for rel, content in files.items():
        path = worker / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(worker, "add", *files.keys())
    _git(worker, "commit", "-m", message)
    _git(worker, "push", "-u", "origin", branch)
    return _git(worker, "rev-parse", "HEAD").stdout.strip()


# ── pure unit tests: ref parsing, config, factory, multica resources ─────────

@pytest.mark.parametrize("raw,expected", [
    ("feat/node-1", "feat/node-1"),
    ("branch:feat/node-1", "feat/node-1"),
    ("git:feat/node-1", "feat/node-1"),
    ("refs/heads/feat/node-1", "feat/node-1"),
    ("origin/feat/node-1", "feat/node-1"),
    ("refs/remotes/origin/feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo/-/tree/feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo/tree/feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo/src/branch/feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo/commits/feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo.git#feat/node-1", "feat/node-1"),
    ("ssh://git@git.example.test/org/repo.git#feat/node-1", "feat/node-1"),
    ("https://git.example.test/org/repo/-/tree/feat%2Fnode-1?ref_type=heads", "feat/node-1"),
])
def test_parse_branch_ref_accepts_supported_branch_and_url_formats(raw, expected):
    assert parse_branch_ref(raw) == expected


@pytest.mark.parametrize("raw", [
    "",
    "   ",
    "--upload-pack=evil",
    "feat/..bad",
    "feat/bad name",
    "feat/@{0}",
    "feat/.hidden",
    "feat/branch.lock",
    "https://github.com/org/repo/pull/42",
    "https://git.example.test/org/repo",
])
def test_parse_branch_ref_rejects_invalid_or_unsafe_refs(raw):
    assert parse_branch_ref(raw) is None


def test_config_base_branch_and_code_host_defaults_and_overrides(monkeypatch, tmp_path):
    monkeypatch.delenv(config_mod.ENV_BASE_BRANCH, raising=False)
    monkeypatch.delenv(config_mod.ENV_CODE_HOST, raising=False)

    assert config_mod.resolve_base_branch({}) == "main"
    assert config_mod.resolve_base_branch({"base_branch": "feature/constellation"}) == "feature/constellation"
    assert config_mod.resolve_base_branch({"git": {"base_branch": "release/v2"}}) == "release/v2"
    assert config_mod.resolve_code_host({}) == {"type": "github", "remote": "origin", "merge_strategy": "merge"}
    assert config_mod.resolve_code_host({"code_host": "git"}) == {
        "type": "git", "remote": "origin", "merge_strategy": "merge",
    }
    assert config_mod.resolve_code_host({
        "code_host": {"type": "git", "remote": "intranet", "merge_strategy": "squash"},
    }) == {"type": "git", "remote": "intranet", "merge_strategy": "squash"}

    # Conflicting base_branch and git.base_branch fails closed
    with pytest.raises(ValidationError, match="Conflicting"):
        config_mod.resolve_base_branch({"base_branch": "a", "git": {"base_branch": "b"}})

    # Invalid values fail closed
    with pytest.raises(ValidationError, match="code_host"):
        config_mod.resolve_code_host({"code_host": "svn"})
    with pytest.raises(ValidationError, match="merge_strategy"):
        config_mod.resolve_code_host({"code_host": {"type": "git", "merge_strategy": "rebase-magic"}})
    with pytest.raises(ValidationError, match="base_branch"):
        config_mod.resolve_base_branch({"base_branch": "--bad"})

    # Env overrides file config
    monkeypatch.setenv(config_mod.ENV_BASE_BRANCH, "feature/env-override")
    monkeypatch.setenv(config_mod.ENV_CODE_HOST, "git")
    assert config_mod.resolve_base_branch({"base_branch": "main"}) == "feature/env-override"
    assert config_mod.resolve_code_host({})["type"] == "git"

    # CI & merge defaults under code_host=git do not invoke gh even when .github/workflows exists
    monkeypatch.delenv(config_mod.ENV_CODE_HOST, raising=False)
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    assert config_mod.get_ci_config({"code_host": "git"}, root=tmp_path) is None
    assert config_mod.get_ci_config({"code_host": "git", "ci": {"check_command": "pytest -q"}}, root=tmp_path) == {
        "check_command": "pytest -q",
    }
    assert config_mod.get_merge_config({"code_host": "git"}) == {"command": "", "timeout_minutes": 30}
    assert config_mod.get_merge_config({"code_host": "git", "merge": {"command": "sh merge.sh {branch}"}}) == {
        "command": "sh merge.sh {branch}",
    }


def test_engine_factory_assembles_git_or_github_code_host():
    default_host = code_host_for("multica")
    assert isinstance(default_host, GitHubCodeHost)

    git_host = code_host_for("multica", {
        "code_host": {"type": "git", "remote": "upstream", "merge_strategy": "ff-only"},
        "base_branch": "feature/constellation",
    })
    assert isinstance(git_host, GitCodeHost)
    assert (git_host.base_branch, git_host.remote, git_host.merge_strategy) == (
        "feature/constellation", "upstream", "ff-only",
    )

    engine = engine_from_config({
        "engine": "multica",
        "workspace": "ws-1",
        "project": "proj-1",
        "code_host": "git",
        "base_branch": "feature/constellation",
    })
    assert isinstance(engine.code_host, GitCodeHost)
    assert engine.code_host.base_branch == "feature/constellation"


def test_multica_project_to_info_accepts_non_github_git_repo_resources():
    info = MulticaStore._project_to_info({
        "id": "proj-1",
        "title": "Intranet Service",
        "resources": [
            {"type": "github_repo", "url": "https://github.com/org/a.git"},
            {"type": "git_repo", "url": "ssh://git@git.example.test/team/b.git"},
            {"resource_type": "gitlab_repo", "resource_ref": {"url": "https://git.example.test/team/c.git"}},
            {"type": "custom_repo", "resource_ref": {"repo_url": "ssh://git@git.example.test/team/d.git"}},
            {"type": "repository", "url": "https://git.example.test/team/e.git"},
            {"type": "document", "url": "https://docs.example.test/spec"},
        ],
    })
    assert info is not None
    assert info.repos == [
        "https://github.com/org/a.git",
        "ssh://git@git.example.test/team/b.git",
        "https://git.example.test/team/c.git",
        "ssh://git@git.example.test/team/d.git",
        "https://git.example.test/team/e.git",
    ]


def test_config_set_validates_base_branch_and_code_host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["config", "set", "base_branch", "feature/constellation"]) == exit_codes.OK
    assert main(["config", "set", "code_host", "git"]) == exit_codes.OK
    assert main(["config", "set", "code_host", "invalid"]) == exit_codes.VALIDATION
    assert main(["config", "set", "base_branch", "feat..bad"]) == exit_codes.VALIDATION


def test_config_is_found_in_ancestors_first_then_in_a_unique_child_repo(tmp_path, monkeypatch):
    workdir = tmp_path / "workdir"
    (workdir / "repo" / ".omac").mkdir(parents=True)
    (workdir / "repo" / "src").mkdir()
    monkeypatch.chdir(workdir)
    assert config_mod.load_config() == {}
    assert config_mod.find_config_path() == config_mod.CONFIG_PATH

    (workdir / "repo" / ".omac" / "config.yaml").write_text("code_host: git\n", encoding="utf-8")
    assert config_mod.load_config() == {"code_host": "git"}
    found = config_mod.find_config_path()
    assert config_mod.repo_root_for_config(found) == str(workdir / "repo")

    monkeypatch.chdir(workdir / "repo" / "src")
    assert config_mod.load_config() == {"code_host": "git"}
    assert config_mod.repo_root_for_config(config_mod.find_config_path()) == str(workdir / "repo")

    (workdir / ".omac").mkdir()
    (workdir / ".omac" / "config.yaml").write_text("code_host: github\n", encoding="utf-8")
    monkeypatch.chdir(workdir)
    assert config_mod.load_config() == {"code_host": "github"}


def test_config_lookup_refuses_to_guess_between_several_child_repos(tmp_path, monkeypatch):
    for name in ("repo-a", "repo-b"):
        (tmp_path / name / ".omac").mkdir(parents=True)
        (tmp_path / name / ".omac" / "config.yaml").write_text("code_host: git\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError, match="several subdirectories"):
        config_mod.load_config()
    assert config_mod.configured_language() == "en"
    assert main(["config", "get"]) == exit_codes.VALIDATION


def test_config_set_from_the_parent_writes_the_child_repo_config(tmp_path, monkeypatch):
    (tmp_path / "repo" / ".omac").mkdir(parents=True)
    (tmp_path / "repo" / ".omac" / "config.yaml").write_text("code_host: git\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["config", "set", "base_branch", "feature/constellation"]) == exit_codes.OK
    assert not (tmp_path / ".omac").exists()
    monkeypatch.chdir(tmp_path / "repo")
    assert config_mod.load_config() == {"code_host": "git", "base_branch": "feature/constellation"}


class _NoHeadCodeHost:
    def requires_readiness_check(self, pr_url):
        return True

    def read_pull_request_readiness(self, pr_url):
        return PullRequestReadiness(is_draft=False, state="OPEN", head_sha="")


def _develop_submit_store(monkeypatch):
    """A store that serves one develop authoring item and has no write methods: any write fails the test."""
    from contextlib import nullcontext

    item = SimpleNamespace(
        id="wi-1", decision_required=None, phase=TaskPhase.AUTHORING, worker_handoff=None,
        contract_ref=None, review_generation=0)
    monkeypatch.setattr(
        dispatch, "load_submit_context", lambda _store, _id: (item, TaskKind.DEVELOP, TaskPhase.AUTHORING))
    return SimpleNamespace(
        config=EngineConfig(engine_type="multica", workspace_id="ws-1", project_id="proj-1"),
        list_members=lambda _ws: ["alice"],
        worker_control_lock=lambda _id: nullcontext(),
        observe_work_item_control=lambda _id: SimpleNamespace(work_item=item),
    )


@pytest.mark.parametrize("code_host,pr_url,match", [
    (GitHubCodeHost(), "branch:feat/node-1", "code_host: git"),
    (None, "branch:feat/node-1", "needs a code host"),
    (_NoHeadCodeHost(), "branch:feat/node-1", "head commit"),
])
def test_develop_submit_fails_closed_without_a_verifiable_head(tmp_path, monkeypatch, code_host, pr_url, match):
    store = _develop_submit_store(monkeypatch)
    ev = tmp_path / "ev.yaml"
    ev.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValidationError, match=match):
        dispatch.submit(store, "wi-1", code_host=code_host, pr_url=pr_url, verification_file=str(ev))


def test_work_submit_branch_ref_without_git_config_exits_validation(tmp_path, monkeypatch):
    from omac.cli.commands import work as work_cmd

    monkeypatch.delenv(config_mod.ENV_CODE_HOST, raising=False)
    store = _develop_submit_store(monkeypatch)
    monkeypatch.setattr(work_cmd, "_resolve_store", lambda: store)
    monkeypatch.chdir(tmp_path)
    ev = tmp_path / "ev.yaml"
    ev.write_text("{}\n", encoding="utf-8")
    rc = main(["work", "submit", "wi-1", "--pr-url", "branch:feat/x", "--verification-file", str(ev)])
    assert rc == exit_codes.VALIDATION


def test_work_show_protocol_adapts_to_git_code_host():
    item = WorkItem(
        id="item-1",
        workspace_id="ws-1",
        title="Implement feature",
        description="",
        status=WorkItemStatus.IN_PROGRESS,
        kind=TaskKind.DEVELOP,
        phase=TaskPhase.AUTHORING,
        dag_key="node-1",
        worker="alice",
        reviewer="bob",
        identifier="PRJ-1",
        contract=Contract(objective="ship it", pr_base="feature/constellation"),
    )
    authoring = dispatch.build_show_output(item, "worker:alice", language="en", code_host_type="git")
    assert "no GitHub PR is required" in authoring["protocol"]
    assert "GitHub PR branch name" not in authoring["protocol"]

    review_item = WorkItem(
        id="item-1",
        workspace_id="ws-1",
        title="Implement feature",
        description="",
        status=WorkItemStatus.IN_REVIEW,
        kind=TaskKind.DEVELOP,
        phase=TaskPhase.REVIEW,
        dag_key="node-1",
        worker="alice",
        reviewer="bob",
        artifacts={"pr_url": "feat/node-1", "head_sha": "abc1234"},
        contract=Contract(objective="ship it", pr_base="feature/constellation"),
    )
    review = dispatch.build_show_output(review_item, "reviewer:bob", language="en", code_host_type="git")
    assert "code_host: git" in review["protocol"]


def test_amendment_manifest_branch_falls_back_to_configured_base_branch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".omac").mkdir()
    (tmp_path / ".omac" / "config.yaml").write_text("base_branch: feature/constellation\n", encoding="utf-8")
    manifest_path = tmp_path / ".omac" / "demo.yaml"
    manifest = Manifest(meta={"name": "demo"}, nodes={
        "a": Node(id="a", worker="alice", contract=Contract(objective="a", pr_base="branch-a")),
        "b": Node(id="b", worker="bob", contract=Contract(objective="b", pr_base="branch-b")),
    })
    save_manifest(manifest, str(manifest_path))
    assert amendment_mod._manifest_branch(str(manifest_path)) == "feature/constellation"


# ── real bare-git integration tests ──────────────────────────────────────────

@pytest.mark.integration
def test_git_codehost_full_lifecycle_on_custom_base_branch(tmp_path):
    """Push -> readiness -> check in isolated worktree -> merge -> observe on feature/constellation."""
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    # Leave the user's controller checkout dirty and on an unrelated branch to prove isolation
    _git(controller, "checkout", "-b", "local/wip")
    (controller / "local_dirty.txt").write_text("do not touch\n", encoding="utf-8")

    head_sha = _push_feature_branch(
        worker, base_branch, "feat/node-1",
        {"feature.py": "VALUE = 42\n"},
        message="feat: add feature module",
    )

    host = GitCodeHost(base_branch=base_branch, remote="origin", repo_root=controller)

    # 1. Readiness passes for plain branch, prefixed ref, and intranet URL formats
    for delivery_ref in (
        "feat/node-1",
        "branch:feat/node-1",
        "origin/feat/node-1",
        "https://git.example.test/team/repo/-/tree/feat/node-1",
    ):
        readiness = host.read_pull_request_readiness(delivery_ref)
        assert isinstance(readiness, PullRequestReadiness)
        assert readiness.is_draft is False
        assert readiness.state == "OPEN"
        assert readiness.head_sha == head_sha

    # 2. Observe before merge -> OPEN, not conflicting
    before = host.observe_pull_request("feat/node-1")
    assert before.state is PullRequestState.OPEN
    assert before.conflicting is False

    # 3. Check command runs inside isolated worktree at pushed commit (sees feature.py, not local_dirty.txt)
    check_ok = host.check_pull_request(
        "feat/node-1",
        "test -f feature.py && test ! -f local_dirty.txt && grep -q 'VALUE = 42' feature.py",
        timeout_seconds=30,
    )
    assert check_ok.succeeded is True
    assert check_ok.exit_code == 0

    check_fail = host.check_pull_request("feat/node-1", "grep -q 'MISSING' feature.py", timeout_seconds=30)
    assert check_fail.succeeded is False
    assert check_fail.exit_code == 1

    check_pending = host.check_pull_request("feat/node-1", "exit 8", timeout_seconds=30, pending_exit_code=8)
    assert check_pending.succeeded is False
    assert check_pending.pending is True

    # Empty check command skips/passes cleanly
    assert host.check_pull_request("feat/node-1", "", timeout_seconds=30).succeeded is True

    # 4. Request merge onto origin/feature/constellation
    merged = host.request_pull_request_merge("feat/node-1", "", timeout_seconds=30)
    assert merged.succeeded is True, merged.output

    # 5. Observe after merge -> MERGED with timestamp; remote base has feature.py
    after = host.observe_pull_request("feat/node-1")
    assert after.state is PullRequestState.MERGED
    assert after.merged_at

    # Controller checkout was never switched or cleaned, and no leftover temporary worktrees remain
    assert _git(controller, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "local/wip"
    assert (controller / "local_dirty.txt").read_text(encoding="utf-8") == "do not touch\n"
    wt_list = _git(controller, "worktree", "list", "--porcelain").stdout
    assert "omac-git-" not in wt_list


@pytest.mark.integration
def test_git_codehost_squash_strategy_and_subsequent_push(tmp_path):
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    head_v1 = _push_feature_branch(worker, base_branch, "feat/squash-me", {"s.txt": "v1\n"})
    host = GitCodeHost(base_branch=base_branch, repo_root=controller, merge_strategy="squash")

    assert host.observe_pull_request("feat/squash-me").state is PullRequestState.OPEN
    result = host.request_pull_request_merge("feat/squash-me", "", timeout_seconds=30)
    assert result.succeeded is True, result.output

    obs = host.observe_pull_request("feat/squash-me")
    assert obs.state is PullRequestState.MERGED
    assert obs.merged_at

    # Readiness after merge returns MERGED with exact head_sha (enables crash recovery while rejecting new submits)
    readiness_after = host.read_pull_request_readiness("feat/squash-me")
    assert isinstance(readiness_after, PullRequestReadiness)
    assert readiness_after.state == "MERGED"
    assert readiness_after.head_sha == head_v1

    # Pushing a brand-new commit to the same branch must NOT be falsely treated as merged
    (worker / "s.txt").write_text("v2\n", encoding="utf-8")
    _git(worker, "add", "s.txt")
    _git(worker, "commit", "-m", "follow-up commit")
    _git(worker, "push", "origin", "feat/squash-me")
    assert host.observe_pull_request("feat/squash-me").state is PullRequestState.OPEN


@pytest.mark.integration
def test_git_codehost_parallel_merge_and_ff_only_behavior(tmp_path):
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    # Both branches start from the same base commit and touch different files
    _push_feature_branch(worker, base_branch, "feat/a", {"a.txt": "a\n"})
    _git(worker, "checkout", f"origin/{base_branch}")
    _push_feature_branch(worker, base_branch, "feat/b", {"b.txt": "b\n"})

    host_merge = GitCodeHost(base_branch=base_branch, repo_root=controller, merge_strategy="merge")
    assert host_merge.request_pull_request_merge("feat/a", "", timeout_seconds=30).succeeded is True
    assert host_merge.observe_pull_request("feat/a").state is PullRequestState.MERGED

    # ff-only rejects diverged branch feat/b
    host_ff = GitCodeHost(base_branch=base_branch, repo_root=controller, merge_strategy="ff-only")
    assert host_ff.request_pull_request_merge("feat/b", "", timeout_seconds=30).succeeded is False
    assert host_ff.observe_pull_request("feat/b").state is PullRequestState.OPEN

    # Default merge strategy cleanly 3-way merges feat/b onto moved base
    assert host_merge.request_pull_request_merge("feat/b", "", timeout_seconds=30).succeeded is True
    assert host_merge.observe_pull_request("feat/b").state is PullRequestState.MERGED


@pytest.mark.integration
def test_git_codehost_fail_closed_edge_cases(tmp_path):
    """Unpushed, empty, self-targeted, missing-base, and conflicting branches fail closed."""
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    host = GitCodeHost(base_branch=base_branch, repo_root=controller)

    # 1. Unpushed / nonexistent branch
    missing = host.read_pull_request_readiness("feat/does-not-exist")
    assert isinstance(missing, PullRequestReadinessFailure)
    assert missing.category is PullRequestReadinessFailureKind.COMMAND
    assert host.observe_pull_request("feat/does-not-exist").state is PullRequestState.UNKNOWN

    # 2. Branch equal to base_branch
    same = host.read_pull_request_readiness(base_branch)
    assert isinstance(same, PullRequestReadinessFailure)
    assert host.observe_pull_request(base_branch).state is PullRequestState.UNKNOWN

    # 3. Invalid branch ref
    assert isinstance(host.read_pull_request_readiness("--bad-ref"), PullRequestReadinessFailure)
    assert host.observe_pull_request("--bad-ref").state is PullRequestState.UNKNOWN

    # 4. Nonexistent base branch
    bad_base_host = GitCodeHost(base_branch="feature/no-such-base", repo_root=controller)
    _push_feature_branch(worker, base_branch, "feat/real", {"real.txt": "ok\n"})
    assert isinstance(bad_base_host.read_pull_request_readiness("feat/real"), PullRequestReadinessFailure)
    assert bad_base_host.observe_pull_request("feat/real").state is PullRequestState.UNKNOWN

    # 5. Empty branch (0 commits ahead of base) -> rejected by handoff validation
    _git(worker, "checkout", "-B", "feat/empty", f"origin/{base_branch}")
    _git(worker, "push", "-u", "origin", "feat/empty")
    with pytest.raises(ValidationError, match="not OPEN"):
        dispatch._validate_pr_ready_for_handoff(host, "feat/empty")

    # 6. Conflicting branch -> readiness returns CONFLICTING (rejected at handoff), observe reports conflicting=True, merge fails
    _push_feature_branch(worker, base_branch, "feat/conflict-a", {"app.txt": "side-a\n"})
    _push_feature_branch(worker, base_branch, "feat/conflict-b", {"app.txt": "side-b\n"})
    assert host.request_pull_request_merge("feat/conflict-a", "", timeout_seconds=30).succeeded is True

    conflict_readiness = host.read_pull_request_readiness("feat/conflict-b")
    assert isinstance(conflict_readiness, PullRequestReadiness)
    assert conflict_readiness.state == "CONFLICTING"
    with pytest.raises(ValidationError, match="merge conflicts"):
        dispatch._validate_pr_ready_for_handoff(host, "feat/conflict-b")

    conflict_obs = host.observe_pull_request("feat/conflict-b")
    assert conflict_obs.state is PullRequestState.OPEN
    assert conflict_obs.conflicting is True

    merge_res = host.request_pull_request_merge("feat/conflict-b", "", timeout_seconds=30)
    assert merge_res.succeeded is False
    assert host.observe_pull_request("feat/conflict-b").state is PullRequestState.OPEN
    assert "omac-git-" not in _git(controller, "worktree", "list", "--porcelain").stdout


@pytest.mark.integration
def test_git_codehost_custom_merge_command_and_delivery_pipeline_e2e(tmp_path):
    """End-to-end delivery.advance_delivery + delivery.run_merge_delivery on custom base_branch."""
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    head_sha = _push_feature_branch(
        worker, base_branch, "feat/delivery-e2e",
        {"delivered.txt": "hello intranet\n"},
    )
    host = GitCodeHost(base_branch=base_branch, repo_root=controller)

    # Validate handoff readiness captures exact head_sha
    readiness = dispatch._validate_pr_ready_for_handoff(host, "feat/delivery-e2e")
    assert readiness is not None and readiness.head_sha == head_sha

    # Minimal in-memory WorkItemStore/Runtime for delivery CI + merge gates
    item = WorkItem(
        id="wi-1",
        workspace_id="ws-1",
        title="Deliver node",
        description="",
        status=WorkItemStatus.IN_REVIEW,
        kind=TaskKind.DEVELOP,
        phase=TaskPhase.REVIEW,
        dag_key="node-1",
        worker="alice",
        reviewer="bob",
        artifacts={"pr_url": "feat/delivery-e2e", "head_sha": head_sha},
        bounces=Bounces(),
    )

    class _FakeStore:
        def __init__(self, work_item: WorkItem):
            self.item = work_item
            self.comments: list[str] = []

        def get_work_item(self, item_id: str) -> WorkItem:
            assert item_id == self.item.id
            return self.item

        def update_status(self, item_id: str, status: WorkItemStatus) -> None:
            self.item.status = status

        def add_comment(self, item_id: str, content: str) -> None:
            self.comments.append(content)

        def update_work_item_metadata(self, item_id: str, **kwargs) -> None:
            pass

    store = _FakeStore(item)
    runtime = SimpleNamespace(wake=lambda *a, **k: None)
    manifest = Manifest(meta={"name": "intranet-dag", "pr_base": base_branch}, nodes={
        "node-1": Node(id="node-1", worker="alice", reviewer="bob", work_item_id="wi-1", status="in_review"),
    })
    manifest_path = str(tmp_path / "intranet-dag.yaml")
    save_manifest(manifest, manifest_path)

    cfg = {
        "code_host": "git",
        "base_branch": base_branch,
        "ci": {"check_command": "grep -q 'hello intranet' delivered.txt"},
    }
    ci_outcome = delivery.advance_delivery(
        cfg, manifest, "node-1", store, runtime, host,
        retry_limits={"ci": 2, "merge": 2}, project_root=str(controller), manifest_path=manifest_path,
    )
    assert ci_outcome == "pass"

    merge_outcome = delivery.run_merge_delivery(
        cfg, manifest, "node-1", store, runtime, host,
        retry_limits={"ci": 2, "merge": 2}, manifest_path=manifest_path,
    )
    assert merge_outcome == "pass"
    assert manifest.nodes["node-1"].merged is True
    assert manifest.nodes["node-1"].merged_at

    # Custom merge.command template receives {branch} and {base_branch}
    _push_feature_branch(worker, base_branch, "feat/custom-cmd", {"custom.txt": "yes\n"})
    marker = tmp_path / "merge-marker.txt"
    res = host.request_pull_request_merge(
        "feat/custom-cmd",
        f"echo '{{branch}}->{{base_branch}}@{{remote}}' > {marker}",
        timeout_seconds=30,
    )
    assert res.succeeded is True
    assert marker.read_text(encoding="utf-8").strip() == f"feat/custom-cmd->{base_branch}@origin"


@pytest.mark.integration
def test_ensure_config_synced_pushes_to_custom_base_branch(tmp_path):
    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, bare = repos["controller"], repos["bare"]

    cfg_path = controller / ".omac" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(f"engine: multica\ncode_host: git\nbase_branch: {base_branch}\n", encoding="utf-8")

    ensure_config_synced(".omac/config.yaml", branch=base_branch, repo_root=str(controller), engine_type="multica")

    remote_blob = _git(bare, "show", f"{base_branch}:.omac/config.yaml").stdout
    assert f"base_branch: {base_branch}" in remote_blob


def test_init_check_rejects_invalid_code_host_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".omac").mkdir()
    (tmp_path / ".omac" / "config.yaml").write_text(
        "engine: multica\nworkspace: ws-1\nproject: proj-1\ncode_host: svn\n"
        "roles:\n  planner: alice\n  orchestrator: bob\n  workers: [alice]\n  reviewers: [bob]\n",
        encoding="utf-8",
    )
    assert main(["init", "--check"]) == exit_codes.VALIDATION
    captured = capsys.readouterr()
    assert "code_host" in (captured.out + captured.err)


@pytest.mark.integration
@pytest.mark.parametrize("run_from", ["repo", "sandbox-parent"])
def test_work_submit_cli_uses_configured_git_code_host_and_records_head_sha(tmp_path, monkeypatch, run_from):
    from omac.cli.commands import work as work_cmd
    from omac.pipeline.dispatch import SubmitResult

    base_branch = "feature/constellation"
    repos = _setup_intranet_repo(tmp_path, base_branch=base_branch)
    controller, worker = repos["controller"], repos["worker"]

    head_sha = _push_feature_branch(worker, base_branch, "feat/cli-submit", {"cli.txt": "ok\n"})
    (controller / ".omac").mkdir(exist_ok=True)
    (controller / ".omac" / "config.yaml").write_text(
        f"engine: multica\nworkspace: ws-1\nproject: proj-1\ncode_host: git\nbase_branch: {base_branch}\n",
        encoding="utf-8",
    )
    # sandbox-parent: cwd is the sandbox workdir and the repo is one level down (workdir/<repo>/)
    monkeypatch.chdir(controller if run_from == "repo" else tmp_path)

    fake_store = SimpleNamespace(
        config=EngineConfig(engine_type="multica", workspace_id="ws-1", project_id="proj-1"),
        list_members=lambda _ws: ["alice", "bob"],
    )
    captured = {}

    def fake_submit(store, issue_id, **kwargs):
        captured["code_host"] = kwargs["code_host"]
        readiness = kwargs["code_host"].read_pull_request_readiness(kwargs["pr_url"])
        captured["readiness"] = readiness
        return SubmitResult(TaskKind.DEVELOP, TaskPhase.AUTHORING, "verification", WorkItemStatus.DONE)

    monkeypatch.setattr(work_cmd, "_resolve_store", lambda: fake_store)
    monkeypatch.setattr(work_cmd, "submit", fake_submit)

    ev = controller / "ev.yaml"
    ev.write_text("pr_base: feature/constellation\n", encoding="utf-8")
    rc = main(["work", "submit", "wi-1", "--pr-url", "feat/cli-submit", "--verification-file", str(ev)])
    assert rc == exit_codes.OK
    assert isinstance(captured["code_host"], GitCodeHost)
    assert captured["code_host"].base_branch == base_branch
    assert captured["code_host"].repo_root == str(controller)
    assert isinstance(captured["readiness"], PullRequestReadiness)
    assert captured["readiness"].head_sha == head_sha


def test_plan_create_syncs_config_to_configured_base_branch(tmp_path, monkeypatch):
    from omac.pipeline import plan as plan_mod

    synced = []
    monkeypatch.setattr(
        plan_mod, "ensure_config_synced",
        lambda path, branch="main", **kw: synced.append((path, branch, kw.get("remote"))),
    )
    ctx = plan_mod.PlanContext(
        engine=SimpleNamespace(store=SimpleNamespace(config=EngineConfig(engine_type="multica", workspace_id="ws-1"))),
        workspace_id="ws-1",
        planner="alice",
        orchestrator="bob",
        reviewers=["carol"],
        max_revisions=1,
        no_review=True,
        no_acceptance=True,
        members={"alice", "bob", "carol"},
        base_branch="feature/constellation",
        remote="intranet",
    )
    with pytest.raises(ValidationError):
        plan_mod.plan_create(ctx, "demo", doc_path=str(tmp_path / "missing.md"))
    assert synced == [(config_mod.CONFIG_PATH, "feature/constellation", "intranet")]


def test_dag_tick_syncs_config_to_configured_base_branch(tmp_path, monkeypatch):
    from omac.cli.commands import dag as dag_cmd

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".omac").mkdir()
    (tmp_path / ".omac" / "config.yaml").write_text(
        "engine: multica\nworkspace: ws-1\nproject: proj-1\n"
        "base_branch: feature/constellation\n"
        "code_host:\n  type: git\n  remote: intranet\n",
        encoding="utf-8",
    )
    manifest_path = tmp_path / ".omac" / "demo.yaml"
    save_manifest(Manifest(meta={"name": "demo", "pr_base": "feature/constellation"}, nodes={
        "a": Node(id="a", worker="alice", reviewer="bob", status="done", merged=True,
                  contract=Contract(objective="a", pr_base="feature/constellation")),
    }), str(manifest_path))

    synced = []
    monkeypatch.setattr(dag_cmd, "ensure_on_branch", lambda **_k: "feature/constellation")
    monkeypatch.setattr(
        dag_cmd, "ensure_config_synced",
        lambda path, branch="main", **kw: synced.append((branch, kw.get("remote"))),
    )
    monkeypatch.setattr(dag_cmd, "ensure_state_pushed", lambda *_a, **_k: None)
    fake_engine = SimpleNamespace(
        store=SimpleNamespace(config=EngineConfig(engine_type="multica", workspace_id="ws-1", project_id="proj-1")),
        runtime=SimpleNamespace(),
        code_host=GitCodeHost(base_branch="feature/constellation", remote="intranet"),
    )
    monkeypatch.setattr(dag_cmd, "_assemble_engine", lambda _args: (fake_engine, fake_engine.store.config))
    from omac.pipeline.loop import TickResult
    monkeypatch.setattr(
        dag_cmd, "_scheduled_tick",
        lambda *_a, **_k: TickResult(state="converged", done=["a"]),
    )

    rc = main(["dag", "tick", str(manifest_path)])
    assert rc == exit_codes.OK
    assert synced == [("feature/constellation", "intranet")]


