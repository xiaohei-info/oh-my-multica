"""运行中 DAG amendment 的 Orchestrator → Reviewer → Human 流水线。"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from ..core.acceptance import load_acceptance_doc_file
from ..core.config import load_config, resolve_base_branch
from ..core.amendment import (
    amendment_review_binding, apply_amendment as _apply_amendment, manifest_digest as full_manifest_digest, authoring_recovery_node_ids,
    build_reviewed_amendment, parse_proposal, validate_affected, validate_proposal,
)
from ..core.manifest import Contract, load_manifest
from ..core.pathrefs import persist_path
from ..core.repository_files import revision_directory_files
from ..core.review_convergence import (
    REVIEW_CONVERGENCE_MIN_NON_REDUCING_STREAK,
    review_subject_digest,
)
from ..core.taskmeta import (
    AMENDMENT_REVIEW_NITS_ACCEPTANCE_SCHEMA,
    DECISION_REQUIRED_SCHEMA,
    TaskKind,
    TaskPhase,
    amendment_review_evidence_ref_is_valid,
    amendment_review_nits_acceptance_is_valid,
    current_review_ledger,
)
from ..core.workitem import WorkItemStatus
from ..errors import NeedsDecision, PlatformError, ValidationError
from ..i18n import ui
from .tasks import _review_subject_digest as task_review_subject_digest, run_task
from .apply import ManifestState, Ports, apply, apply_one
from .decide_transitions import finish_clearing_decision
from .decide_effects import SaveState, SetDagFact, UpdateMetadata
from .stage_recovery import prepare_stage_recovery


def apply_amendment(*args, **kwargs):
    """``core.amendment.apply_amendment`` with the stage-recovery writer that runs its writes through ``apply``."""
    return _apply_amendment(*args, recover=prepare_stage_recovery, **kwargs)


def default_amendment_path(manifest_path: str) -> str:
    path = Path(manifest_path)
    return str(path.with_name(f"{path.stem}.amendment.yaml"))


def _resume_command(
    manifest_path: str,
    *,
    report_file: str,
    docs: list[str],
    blocked_nodes: list[str],
    resume_issue_id: str,
    output_file: str | None,
) -> str:
    args = [
        "omac", "dag", "amend", "propose", manifest_path,
        "--report-file", report_file,
    ]
    for path in docs:
        args.extend(["--docs", path])
    for node_id in blocked_nodes:
        args.extend(["--blocked-node", node_id])
    args.extend(["--resume-issue-id", resume_issue_id])
    if output_file:
        args.extend(["--output-file", output_file])
    args.extend(["--output", "json"])
    return shlex.join(args)


def _new_attempt_command(
    manifest_path: str,
    *,
    report_file: str,
    docs: list[str],
    blocked_nodes: list[str],
    supersedes_issue_id: str,
    output_file: str | None,
) -> str:
    args = [
        "omac", "dag", "amend", "propose", manifest_path,
        "--report-file", report_file,
    ]
    for path in docs:
        args.extend(["--docs", path])
    for node_id in blocked_nodes:
        args.extend(["--blocked-node", node_id])
    args.extend([
        "--new-attempt", "--supersedes-issue-id", supersedes_issue_id,
    ])
    if output_file:
        args.extend(["--output-file", output_file])
    args.extend(["--output", "json"])
    return shlex.join(args)


def _attempt_context(
    manifest_path: str,
    *,
    report: str,
    docs_snapshot: dict[str, Any],
    blocked_nodes: list[str],
    superseded_issue,
) -> dict[str, Any]:
    report_digest = hashlib.sha256(report.encode("utf-8")).hexdigest()
    manifest_digest = full_manifest_digest(load_manifest(manifest_path))
    request_digest = hashlib.sha256(json.dumps({
        "manifest_sha256": manifest_digest,
        "report_sha256": report_digest,
        "docs_sha256": docs_snapshot["docs_sha256"],
        "blocked_nodes": sorted(blocked_nodes),
        "supersedes_issue_id": superseded_issue.id,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "schema": "omac.amendment-attempt/v1",
        "attempt_id": request_digest[:16],
        "request_digest": request_digest,
        "manifest_sha256": manifest_digest,
        "report_sha256": report_digest,
        "docs_sha256": docs_snapshot["docs_sha256"],
        "docs_file_count": len(docs_snapshot["docs_files"]),
        "supersedes_issue_id": superseded_issue.id,
        "supersedes_issue_key": superseded_issue.identifier or "",
    }


WORKER_DECISION_REASON = "worker-decision-required"


def _validate_amendment_admission(
    engine: Any,
    manifest: Any,
    manifest_path: str,
    blocked_nodes: list[str],
    *,
    new_attempt: bool = False,
    supersedes_issue_id: str | None = None,
) -> None:
    """Reject an amendment when an explicit decision still calls for recovery.

    Older manifests may not persist a decision, so the check is additive for
    compatibility.  Once a decision exists, only a convergence, typed
    contract-boundary or worker decision (answered by the recovery, see
    ``validate_affected``) can authorize a DAG-definition change; no-submit,
    budget, and Runner errors stay on their own recovery paths.
    """
    allowed = {
        "contract-boundary-conflict",
    }
    for node_id in blocked_nodes:
        node = manifest.nodes.get(node_id)
        if node is None or not node.work_item_id:
            continue
        item = engine.store.get_work_item(node.work_item_id)
        decision = getattr(item, "decision_required", None)
        if not isinstance(decision, dict) or not decision:
            continue
        if (
            decision.get("schema") != DECISION_REQUIRED_SCHEMA
            or decision.get("resume_issue_id") != item.id
        ):
            raise ValidationError(
                "Amendment admission found a malformed decision_required on "
                f"node {node_id}; inspect `omac work show {item.id} --output json` "
                "before retrying.")
        reason_code = decision.get("reason_code")
        # Some legacy manifests point at the superseded amendment issue itself
        # rather than the develop node. Its own no-submit decision is handled by
        # the explicit --new-attempt path, not by DAG-definition admission.
        item_kind = getattr(getattr(item, "kind", None), "value", None)
        if item_kind is None:
            item_kind = getattr(item, "kind", None)
        if (
            item_kind == TaskKind.AMENDMENT.value
            and new_attempt
            and supersedes_issue_id == item.id
        ):
            continue
        if reason_code == WORKER_DECISION_REASON:
            # The operator named this node with --blocked-node, so the amendment is meant to answer its decision. Whether the
            # amendment really recovers the node is only known once it exists: validate_affected checks it when the proposal is
            # produced and again at accept, and an amendment that does not recover the node is refused there (设计 批量修复 2).
            continue
        if reason_code == "review-convergence-scope-expanding":
            convergence = decision.get("convergence")
            owner_keys = (
                convergence.get("blocker_owner_keys")
                if isinstance(convergence, dict) else None
            )
            valid_owner_keys = (
                isinstance(owner_keys, list)
                and all(isinstance(owner, str) and owner.strip() for owner in owner_keys)
                and len(set(owner_keys)) >= 2
            )
            if not isinstance(convergence, dict) or (
                convergence.get("cross_owner") is not True
                or not valid_owner_keys
                or not isinstance(convergence.get("non_reducing_streak"), int)
                or isinstance(convergence.get("non_reducing_streak"), bool)
                or convergence["non_reducing_streak"] < (
                    REVIEW_CONVERGENCE_MIN_NON_REDUCING_STREAK
                )
            ):
                raise ValidationError(
                    "Amendment admission requires a scope-expanding decision with "
                    "two non-reducing blocker transitions and explicit cross-owner evidence")
            continue
        if (
            isinstance(reason_code, str)
            and (
                reason_code.startswith("review-convergence-")
                or reason_code in allowed
            )
        ):
            continue
        raise ValidationError(
            "Amendment admission is not authorized by the blocked node's "
            f"decision ({reason_code or 'unknown'}). Resolve the existing "
            f"decision with `omac node retry {manifest_path} {node_id}` or the exact recovery "
            "command in `omac work show` before proposing a DAG amendment."
        )


def superseded_amendment_problem(item: Any, runs: list) -> str | None:
    """Pure: why ``item`` is not a terminal amendment that a new attempt may supersede; ``None`` when it is."""
    pass_confirmation = (
        item.phase == TaskPhase.CONFIRMATION
        and item.review_verdict == "pass"
    )
    decision = getattr(item, "decision_required", None)
    failed_closed_decision = (
        item.status in {WorkItemStatus.BLOCKED, WorkItemStatus.DONE}
        and isinstance(decision, dict)
        and decision.get("schema") == DECISION_REQUIRED_SCHEMA
        and isinstance(decision.get("reason_code"), str)
        and bool(decision["reason_code"].strip())
        and decision.get("kind") == TaskKind.AMENDMENT.value
        and decision.get("phase") == item.phase.value
        and decision.get("resume_issue_id") == item.id
    )
    if not (pass_confirmation or failed_closed_decision):
        return (
            "--supersedes-issue-id must reference a terminal amendment: "
            "Reviewer-pass human confirmation or failed-closed "
            "decision-required")
    active_runs = [run for run in runs if run.active]
    if active_runs:
        return (
            "--supersedes-issue-id amendment still has an active Agent Run: "
            + ", ".join(run.id for run in active_runs))
    unknown_runs = [run for run in runs if not run.terminal]
    if unknown_runs:
        return (
            "--supersedes-issue-id amendment Runs are not explicitly terminal: "
            + ", ".join(
                f"{run.id}={run.status or '(missing)'}" for run in unknown_runs))
    return None


def _validate_superseded_amendment(engine: Any, item: Any) -> None:
    problem = superseded_amendment_problem(item, engine.runtime.list_runs(item.id))
    if problem:
        raise ValidationError(problem)


def _historical_identity_to_supersede(engine: Any, dag_key: str):
    """The earlier amendment issue of this identity when it is terminal, so a new proposal is its next attempt without a flag.

    A live (not terminal) issue returns ``None``: that identity conflict still needs a person (设计 批量修复 2026-11-13).
    """
    existing = engine.store.find_work_item_by_dag_key(engine.store.config.workspace_id, dag_key)
    if existing is None or existing.kind != TaskKind.AMENDMENT:
        return None
    if superseded_amendment_problem(existing, engine.runtime.list_runs(existing.id)) is not None:
        return None
    return existing


def _read_document_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValidationError(
            f"Could not read authoritative docs input {path}: {exc}") from exc


def _reject_symlink_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    for component in (absolute, *absolute.parents):
        if component.is_symlink():
            raise ValidationError(
                f"Authoritative docs input must not traverse a symlink: {path}")


def _manifest_project_root(manifest_path: str) -> Path:
    try:
        manifest = Path(manifest_path).resolve(strict=True)
    except OSError as exc:
        raise ValidationError(f"Could not resolve manifest {manifest_path}: {exc}") from exc
    return manifest.parent.parent if manifest.parent.name == ".omac" else manifest.parent


def _resolve_docs_input(raw_path: str, project_root: Path) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = project_root / candidate
    _reject_symlink_components(candidate)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValidationError(
            f"Could not resolve authoritative docs input {raw_path}: {exc}") from exc
    try:
        resolved.relative_to(project_root)
    except ValueError as exc:
        raise ValidationError(
            "Authoritative docs input is outside the manifest project: "
            f"{raw_path}") from exc
    return resolved


def _project_logical_path(path: Path, project_root: Path) -> str:
    try:
        return path.resolve(strict=True).relative_to(project_root).as_posix()
    except (OSError, ValueError) as exc:
        raise ValidationError(
            f"Input is outside the manifest project: {path}") from exc


def _docs_snapshot(
    paths: list[str], *, project_root: Path,
) -> dict[str, Any]:
    project_root = project_root.resolve(strict=True)
    entries: dict[str, bytes] = {}
    for raw_path in sorted(set(paths)):
        resolved = _resolve_docs_input(raw_path, project_root)
        if resolved.is_file():
            entries[_project_logical_path(resolved, project_root)] = (
                _read_document_bytes(resolved))
            continue
        if not resolved.is_dir():
            raise ValidationError(
                f"Authoritative docs input is not a regular file or directory: {raw_path}")
        for source in revision_directory_files(
                resolved, repository_root=project_root):
            entries[source.logical_path] = source.content
    if not entries:
        raise ValidationError("Authoritative docs inputs contain no readable files")
    digest = hashlib.sha256()
    for logical_path, content in sorted(entries.items()):
        encoded_path = logical_path.encode("utf-8")
        digest.update(len(encoded_path).to_bytes(8, "big"))
        digest.update(encoded_path)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return {
        "docs_sha256": digest.hexdigest(),
        "docs_files": sorted(entries),
    }


def _write_yaml_atomic(path: str, payload: dict[str, Any], *, as_json: bool = False) -> None:
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(target)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if as_json:
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            else:
                yaml.safe_dump(payload, stream, allow_unicode=True, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def load_amendment_file(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as stream:
            value = yaml.safe_load(stream)
    except FileNotFoundError as exc:
        raise ValidationError(ui(
            f"Amendment file not found: {path}", f"amendment 文件不存在: {path}")) from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ValidationError(ui(
            f"Could not read amendment file {path}: {exc}",
            f"无法读取 amendment 文件 {path}: {exc}")) from exc
    return parse_proposal(value)


def _acceptance_for_manifest(manifest, manifest_path: str):
    configured = manifest.meta.get("acceptance_file")
    if not configured:
        return None
    path = os.path.join(os.path.dirname(manifest_path), configured)
    try:
        return load_acceptance_doc_file(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValidationError(ui(
            f"Could not load the authoritative acceptance document {path}: {exc}",
            f"无法读取权威 acceptance 文档 {path}: {exc}")) from exc


def _validate_inputs(
    manifest_path: str, report_file: str, docs: list[str], blocked_nodes: list[str],
) -> tuple[str, list[str], Path]:
    if not os.path.exists(manifest_path):
        raise ValidationError(f"Manifest file not found: {manifest_path}")
    project_root = _manifest_project_root(manifest_path)
    try:
        report = Path(report_file).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"Could not read Reviewer report {report_file}: {exc}") from exc
    if not report.strip():
        raise ValidationError("Reviewer report must not be empty")
    resolved_docs = [
        str(_resolve_docs_input(path, project_root)) for path in docs]
    manifest = load_manifest(manifest_path)
    unknown = [node for node in blocked_nodes if node not in manifest.nodes]
    if unknown:
        raise ValidationError("Blocked node not found in manifest: " + ", ".join(unknown))
    return report, resolved_docs, project_root


def _manifest_branch(manifest_path: str) -> str:
    """The branch the manifest is committed on: ``meta.pr_base``, else the nodes' single ``pr_base``, else configured ``base_branch``."""
    manifest = load_manifest(manifest_path)
    explicit = str(manifest.meta.get("pr_base") or "").strip()
    bases = {n.contract.pr_base for n in manifest.nodes.values() if n.contract and n.contract.pr_base}
    return explicit or (next(iter(bases)) if len(bases) == 1 else resolve_base_branch(load_config()))


def _contract(
    manifest_path: str,
    docs: list[str],
    blocked_nodes: list[str],
    report_file: str,
    *,
    project_root: Path,
) -> Contract:
    manifest_source = _project_logical_path(Path(manifest_path), project_root)
    sources = [
        manifest_source,
        *(_project_logical_path(Path(path), project_root) for path in docs),
    ]
    return Contract(
        objective=(
            "Produce the smallest structured running-DAG amendment that resolves the "
            "reported contract or topology defect without rewriting runtime facts."
        ),
        source_of_truth=sources,
        acceptance=[
            "The amendment is schema-valid and changes only the minimum required nodes",
            "Done/merged facts and unaffected node runtime state remain immutable",
            "The output states why each changed node resumes at review, authoring, or merging",
        ],
        non_goals=[
            "Do not implement project code",
            "Do not edit the live manifest directly",
            "Do not regenerate the whole plan or reset unaffected nodes",
        ],
        verification_commands=[
            f"omac dag check {manifest_source} --no-review",
        ],
        integration_gates=[{
            "name": "running-dag-amendment",
            "layer": "control-plane",
            "delivery_goal": "reviewable minimal manifest diff",
            "source_of_truth": sources,
            "covers": blocked_nodes or ["reported blocker"],
            "acceptance_refs": ["amendment schema and invariant validation"],
            "commands": [f"omac dag show {manifest_source} --output json"],
        }],
        pr_base=_manifest_branch(manifest_path),
        coverage_gate=0,
    )


def _amendment_description(manifest_path: str, docs: list[str], blocked_nodes: list[str],
                           report: str, project_root) -> str:
    return (
        "A DAG already approved and running has exposed a contract/topology defect. "
        "Read every design document under each supplied docs path, the current manifest, "
        "and the Reviewer report. Submit one YAML object using schema "
        "omac.dag-amendment/v1 with reason and operations. Supported operations are "
        "update/add/remove/resume/update-responsibility. Never patch runtime fields. "
        "Done/merged nodes are immutable except update-responsibility with explicit "
        "historical_contract_correction=true and an operation reason. Use "
        "update-responsibility for every acceptance responsibility migration: carry only "
        "acceptance_claims, acceptance_contributions, acceptance_refs, explicit legacy "
        "acceptance clearing, and optional named integration-gate acceptance_refs patches; "
        "never copy a complete contract. Use migration.ownership_transfer=true plus a reason when an "
        "executed node changes worker or scope_paths. For an acceptance responsibility migration that needs recovery, set its optional resume_stage "
        "to review, authoring, or merging on that same update-responsibility operation; "
        "never add a second resume operation for the same node. "
        "A contract update is a complete "
        "replacement: preserve every intended acceptance_claims, "
        "acceptance_contributions, and acceptance_refs responsibility field and use only "
        "flow/action identities from the authoritative acceptance document. If the "
        "existing contract has typed boundary fields, preserve only the boundary fields "
        "actually present. An omitted consumes must remain omitted unless the amendment "
        "explicitly changes the input policy. To clear the whole boundary, set top-level "
        "clear_contract_boundary: true and omit every boundary field. "
        "Do not edit "
        "the live manifest.\n\n"
        f"Current manifest: "
        f"{_project_logical_path(Path(manifest_path), project_root)}\n"
        f"Authoritative docs paths (read every design document under each path): "
        f"{', '.join(_project_logical_path(Path(path), project_root) for path in docs)}\n"
        f"Blocked nodes: {', '.join(blocked_nodes) or '(derive from report)'}\n\n"
        "Reviewer report:\n\n" + report
    )


def _check_propose_flags(resume_issue_id, restart_authoring: bool, new_attempt: bool,
                         supersedes_issue_id) -> None:
    if restart_authoring and not resume_issue_id:
        raise ValidationError(ui(
            "--restart-authoring requires --resume-issue-id",
            "--restart-authoring 必须与 --resume-issue-id 一起使用"))
    if new_attempt and not supersedes_issue_id:
        raise ValidationError(ui(
            "--new-attempt requires --supersedes-issue-id",
            "--new-attempt 必须与 --supersedes-issue-id 一起使用"))
    if supersedes_issue_id and not new_attempt:
        raise ValidationError(ui(
            "--supersedes-issue-id requires --new-attempt",
            "--supersedes-issue-id 必须与 --new-attempt 一起使用"))
    if new_attempt and (resume_issue_id or restart_authoring):
        raise ValidationError(ui(
            "--new-attempt cannot be combined with --resume-issue-id or --restart-authoring",
            "--new-attempt 不能与 --resume-issue-id 或 --restart-authoring 同用"))


def _restart_authoring_unsupported(engine, manifest_path: str, *, report_file, docs, blocked_nodes,
                                   resume_issue_id, output_file) -> NeedsDecision:
    next_action = _new_attempt_command(
        manifest_path,
        report_file=report_file,
        docs=docs,
        blocked_nodes=blocked_nodes,
        supersedes_issue_id=resume_issue_id,
        output_file=output_file,
    )
    return NeedsDecision(
        ui(
            "The selected engine cannot safely restart this confirmation in place; create a new amendment attempt",
            "当前引擎无法安全原地重开该 confirmation；请创建新的 amendment attempt"),
        report={
            "reason_code": "atomic-restart-unsupported",
            "engine": engine.store.config.engine_type,
            "resume_issue_id": resume_issue_id,
            "next_action": next_action,
        },
    )


def _new_attempt_plan(engine, manifest_path: str, *, report, docs_snapshot, blocked_nodes,
                      supersedes_issue_id, title: str, dag_key: str):
    """--new-attempt: bind the new issue to the superseded one. Returns (attempt, source_refs, dag_key, title)."""
    superseded = engine.store.get_work_item(supersedes_issue_id)
    if superseded.kind != TaskKind.AMENDMENT:
        raise ValidationError("--supersedes-issue-id must reference an amendment issue")
    _validate_superseded_amendment(engine, superseded)
    attempt = _attempt_context(
        manifest_path,
        report=report,
        docs_snapshot=docs_snapshot,
        blocked_nodes=blocked_nodes,
        superseded_issue=superseded,
    )
    suffix = attempt["attempt_id"]
    superseded_ref = {
        "issue_id": superseded.id,
        "label": (
            f"superseded amendment {superseded.identifier}"
            if superseded.identifier else "superseded amendment"
        ),
        "kind": "amendment",
        "relation": "supersedes",
        "report_sha256": attempt["report_sha256"],
        "docs_sha256": attempt["docs_sha256"],
    }
    if superseded.identifier:
        superseded_ref["issue_key"] = superseded.identifier
    return (attempt, [superseded_ref], f"{dag_key}-attempt-{suffix}",
            f"{title} [attempt {suffix}]")


def _identity_conflict(manifest_path: str, existing, *, report_file, docs, blocked_nodes,
                       output_file) -> NeedsDecision:
    return NeedsDecision(
        ui(
            "The amendment issue identity already exists; create an explicit new attempt",
            "amendment issue 身份已存在；请显式创建新的 attempt"),
        report={
            "reason_code": "amendment-identity-conflict",
            "existing_issue_id": existing.id,
            "existing_issue_key": existing.identifier,
            "next_action": _new_attempt_command(
                manifest_path,
                report_file=report_file,
                docs=docs,
                blocked_nodes=blocked_nodes,
                supersedes_issue_id=existing.id,
                output_file=output_file,
            ),
        },
    )


def _run_amendment_task(engine, manifest_path: str, *, manifest, acceptance, pool, payload,
                        orchestrator, reviewers, max_revisions, poll, dag_key, source_refs,
                        attempt, new_attempt: bool, resume_issue_id, report_file, requested_docs,
                        blocked_nodes, output_file, project_root) -> dict:
    def guard(item) -> list[str]:
        if not item.deliverable:
            return ["amendment deliverable is empty"]
        proposal = parse_proposal(item.deliverable)
        errors = validate_proposal(manifest, proposal, pool, acceptance=acceptance)
        if errors:
            return errors
        validate_affected(load_manifest(manifest_path), proposal, engine.store)
        return []

    try:
        return run_task(
            engine,
            TaskKind.AMENDMENT,
            payload,
            orchestrator,
            reviewers=reviewers,
            max_revisions=max_revisions,
            poll=poll or (lambda: time.sleep(engine.store.config.polling_interval)),
            guard=guard,
            confirm=True,
            pause_at_confirmation=True,
            source_refs=source_refs,
            dag_key=dag_key,
            resume_item_id=resume_issue_id,
            amendment_attempt=attempt,
            reuse_dag_key=new_attempt,
            review_acceptance_doc=acceptance,
            review_amendment_manifest=manifest,
        )
    except NeedsDecision as exc:
        if exc.report.get("reason_code") == "amendment-resume-contract-drift":
            manifest_source = _project_logical_path(Path(manifest_path), project_root)
            persisted_docs = [
                source for source in exc.report.get("persisted_source_of_truth", [])
                if source != manifest_source
            ]
            if persisted_docs and resume_issue_id:
                exc.report["next_action"] = _resume_command(
                    manifest_path,
                    report_file=report_file,
                    docs=persisted_docs,
                    blocked_nodes=blocked_nodes,
                    resume_issue_id=resume_issue_id,
                    output_file=output_file,
                )
        raise
    except PlatformError as exc:
        if resume_issue_id or new_attempt or "conflict" not in str(exc).lower():
            raise
        conflict_item = engine.store.find_work_item_by_dag_key(
            engine.store.config.workspace_id, dag_key)
        supersedes = (
            conflict_item.id if conflict_item is not None
            else "<existing-amendment-issue-id>"
        )
        raise NeedsDecision(
            "Amendment issue creation conflicted with an existing identity",
            report={
                "reason_code": "amendment-identity-conflict",
                "next_action": _new_attempt_command(
                    manifest_path,
                    report_file=report_file,
                    docs=requested_docs,
                    blocked_nodes=blocked_nodes,
                    supersedes_issue_id=supersedes,
                    output_file=output_file,
                ),
            },
        ) from exc


def _write_reviewed_amendment(engine, manifest, manifest_path: str, outcome: dict, pool,
                              acceptance, output_file) -> dict[str, Any]:
    issue = engine.store.get_work_item(outcome["item_id"])
    if issue.phase != TaskPhase.CONFIRMATION or issue.review_verdict not in {
        "pass", "pass-with-nits",
    }:
        raise ValidationError(
            "Amendment did not reach Reviewer-pass or pass-with-nits confirmation")

    reviewed = build_reviewed_amendment(
        manifest,
        outcome["delivery"]["amendment"],
        engine.store,
        issue_id=issue.id,
        reviewer_verdict=issue.review_verdict,
        agent_pool=pool,
        acceptance=acceptance,
        runtime=engine.runtime,
    )
    target = output_file or default_amendment_path(manifest_path)
    _write_yaml_atomic(target, reviewed)
    # Until this file is applied the definition must not move under it: upstream-defect routing only queues (设计 §7.5).
    apply([SetDagFact("pending_human_amendment", {"amendment_id": reviewed["amendment_id"], "file": persist_path(target, manifest_path)}),
           SaveState()], Ports(), ManifestState(manifest, manifest_path))
    if issue.review_verdict == "pass-with-nits":
        state = "pending_operator_nits_acceptance"
        next_action = f"omac dag amend accept-nits {manifest_path} {target}"
    else:
        state = "pending_human_confirmation"
        next_action = f"omac dag amend accept {manifest_path} {target}"
    return {
        "state": state,
        "manifest": manifest_path,
        "amendment_file": target,
        "amendment_id": reviewed["amendment_id"],
        "issue_id": issue.id,
        "reviewer_verdict": issue.review_verdict,
        "analysis": reviewed["analysis"],
        "next_action": next_action,
    }


def propose_amendment(
    engine: Any,
    manifest_path: str,
    *,
    report_file: str,
    docs: list[str],
    blocked_nodes: list[str],
    orchestrator: str,
    reviewers: list[str],
    max_revisions: int,
    output_file: str | None = None,
    resume_issue_id: str | None = None,
    restart_authoring: bool = False,
    new_attempt: bool = False,
    supersedes_issue_id: str | None = None,
    poll=None,
) -> dict[str, Any]:
    requested_docs = list(docs)
    _check_propose_flags(resume_issue_id, restart_authoring, new_attempt, supersedes_issue_id)
    if restart_authoring:
        raise _restart_authoring_unsupported(
            engine, manifest_path, report_file=report_file, docs=docs,
            blocked_nodes=blocked_nodes, resume_issue_id=resume_issue_id,
            output_file=output_file)
    report, docs, project_root = _validate_inputs(
        manifest_path, report_file, docs, blocked_nodes)
    docs_snapshot = _docs_snapshot(docs, project_root=project_root)
    if not orchestrator:
        raise ValidationError("An Orchestrator agent is required")
    if not reviewers:
        raise ValidationError("At least one Reviewer agent is required")

    manifest = load_manifest(manifest_path)
    acceptance = _acceptance_for_manifest(manifest, manifest_path)
    pool = set(engine.store.list_members(engine.store.config.workspace_id))
    missing_agents = [
        agent for agent in [orchestrator, *reviewers] if agent not in pool
    ]
    if missing_agents:
        raise ValidationError(
            "Amendment agents are not in the workspace pool: "
            + ", ".join(sorted(set(missing_agents))))
    dag_key = f"amend-{Path(manifest_path).stem}"
    if not new_attempt and resume_issue_id is None:
        historical = _historical_identity_to_supersede(engine, dag_key)
        if historical is not None:
            new_attempt, supersedes_issue_id = True, historical.id
    _validate_amendment_admission(
        engine, manifest, manifest_path, blocked_nodes,
        new_attempt=new_attempt, supersedes_issue_id=supersedes_issue_id,
    )

    title = f"Running DAG amendment: {Path(manifest_path).name}"
    attempt = None
    source_refs = None
    if new_attempt:
        attempt, source_refs, dag_key, title = _new_attempt_plan(
            engine, manifest_path, report=report, docs_snapshot=docs_snapshot,
            blocked_nodes=blocked_nodes, supersedes_issue_id=supersedes_issue_id,
            title=title, dag_key=dag_key)
    elif resume_issue_id is None:
        existing = engine.store.find_work_item_by_dag_key(
            engine.store.config.workspace_id, dag_key)
        if existing is not None:
            raise _identity_conflict(
                manifest_path, existing, report_file=report_file, docs=requested_docs,
                blocked_nodes=blocked_nodes, output_file=output_file)

    payload = {
        "title": title,
        "description": _amendment_description(
            manifest_path, docs, blocked_nodes, report, project_root),
        "contract": _contract(
            manifest_path, docs, blocked_nodes, report_file, project_root=project_root),
    }
    outcome = _run_amendment_task(
        engine, manifest_path, manifest=manifest, acceptance=acceptance, pool=pool,
        payload=payload, orchestrator=orchestrator, reviewers=reviewers,
        max_revisions=max_revisions, poll=poll, dag_key=dag_key, source_refs=source_refs,
        attempt=attempt, new_attempt=new_attempt, resume_issue_id=resume_issue_id,
        report_file=report_file, requested_docs=requested_docs, blocked_nodes=blocked_nodes,
        output_file=output_file, project_root=project_root)
    return _write_reviewed_amendment(
        engine, manifest, manifest_path, outcome, pool, acceptance, output_file)


def _amendment_nits_marker(
    amendment: dict[str, Any], issue: Any, reason: str,
) -> dict[str, Any]:
    binding = amendment_review_binding(issue)
    return {
        "schema": AMENDMENT_REVIEW_NITS_ACCEPTANCE_SCHEMA,
        "issue_id": issue.id,
        "amendment_id": amendment.get("amendment_id"),
        **binding,
        "verdict": "pass-with-nits",
        "reason": reason,
    }


def _amendment_nits_binding_matches(
    amendment: dict[str, Any], issue: Any,
) -> bool:
    review = amendment.get("review") or {}
    binding = amendment_review_binding(issue)
    if not all(field in review for field in binding):
        return False
    return all(review.get(field) == value for field, value in binding.items())


def _ensure_no_active_amendment_direct_run(engine: Any, issue: Any) -> None:
    unsafe = [
        run for run in engine.runtime.list_runs(issue.id)
        if run.kind == "direct" and (run.active or not run.terminal)
    ]
    if not unsafe:
        return
    details = ", ".join(
        f"{run.id}={run.status or '(missing)'}" for run in unsafe)
    raise ValidationError(ui(
        "Amendment operator acceptance is blocked by an active or unknown direct "
        f"Run ({details}); wait for it to become explicitly terminal, then repeat "
        "the same command.",
        "amendment operator acceptance 被 active 或状态未知的 direct Run 阻断（"
        f"{details}）；请等待其明确终止后重复同一个命令。",
    ))


def _validate_amendment_nits_state(
    engine: Any,
    manifest_path: str,
    amendment: dict[str, Any],
    *,
    reason: str,
    require_marker: bool,
) -> tuple[Any, dict[str, Any]]:
    try:
        load_manifest(manifest_path)
    except (OSError, ValueError) as exc:
        raise ValidationError(
            f"Could not load current manifest for amendment nits acceptance: {manifest_path}"
        ) from exc
    review = amendment.get("review")
    if not isinstance(review, dict) or not review.get("issue_id"):
        raise ValidationError("Amendment review.issue_id is missing")
    if review.get("verdict") != "pass-with-nits":
        raise ValidationError(
            "Amendment operator nits acceptance requires the Reviewer verdict pass-with-nits")
    issue = engine.store.get_work_item(review["issue_id"])
    issue_kind = getattr(getattr(issue, "kind", None), "value", None)
    if issue_kind is None:
        issue_kind = getattr(issue, "kind", None)
    if issue_kind != TaskKind.AMENDMENT.value:
        raise ValidationError(
            "Amendment review.issue_id must reference an amendment work item")
    if issue.phase != TaskPhase.CONFIRMATION:
        raise ValidationError(ui(
            "Amendment pass-with-nits must be in confirmation before operator "
            "acceptance; do not edit the issue verdict.",
            "amendment pass-with-nits 必须先处于 confirmation 才能由 operator 接受；"
            "不要修改 issue verdict。",
        ))
    existing_marker = getattr(issue, "review_nits_acceptance", None)
    if issue.status not in {WorkItemStatus.IN_REVIEW, WorkItemStatus.BLOCKED} and not (
        require_marker
        and issue.status == WorkItemStatus.DONE
        and amendment_review_nits_acceptance_is_valid(existing_marker)
    ):
        raise ValidationError(ui(
            "The amendment review issue is not in the confirmation acceptance state; "
            "refusing to write an operator marker.",
            "amendment review issue 不处于 confirmation 接受状态；拒绝写入 operator marker。",
        ))
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError("Operator acceptance reason must not be empty")
    if len(reason.encode("utf-8")) > 1024:
        raise ValidationError("Operator acceptance reason must be at most 1024 bytes")
    if not amendment.get("amendment_id"):
        raise ValidationError("Amendment amendment_id is missing")
    if not isinstance(issue.deliverable, str) or not issue.deliverable:
        raise ValidationError(
            "Amendment pass-with-nits requires the current non-empty deliverable")
    report = issue.review_report
    if not isinstance(report, dict):
        raise ValidationError(
            "Amendment pass-with-nits requires the complete persisted review report")
    blockers = report.get("blockers") or []
    if not isinstance(blockers, list) or blockers:
        raise ValidationError(
            "Amendment pass-with-nits requires an empty blockers list")
    nits = report.get("nits")
    if not isinstance(nits, list) or not nits or any(
        not isinstance(nit, str) or not nit.strip() for nit in nits
    ):
        raise ValidationError(
            "Amendment pass-with-nits requires at least one non-empty nit")
    if not amendment_review_evidence_ref_is_valid(issue.review_report_ref):
        raise ValidationError(
            "Amendment pass-with-nits requires a sealed review report reference")
    if not isinstance(issue.review_ledger_ref, dict) or not issue.review_ledger_ref:
        raise ValidationError(
            "Amendment pass-with-nits requires a sealed review ledger reference")
    if not isinstance(current_review_ledger(issue), dict):
        raise ValidationError(
            "Amendment pass-with-nits requires the current review ledger")
    round_index = max(1, issue.bounces.review + 1)
    expected_subjects = {
        # Current run_task review cycles use the task-local digest.  The
        # cross-kind digest remains accepted for legacy amendment issues that
        # were sealed before the shared review-subject projection was adopted.
        task_review_subject_digest(TaskKind.AMENDMENT, issue, round_index),
        review_subject_digest(issue, round_index),
    }
    if issue.review_subject_digest not in expected_subjects:
        raise ValidationError(ui(
            "The amendment pass-with-nits verdict is bound to a stale review subject; "
            "generate and review a fresh amendment.",
            "amendment pass-with-nits verdict 绑定的 review subject 已过期；请重新生成并评审 amendment。",
        ))
    if not _amendment_nits_binding_matches(amendment, issue):
        raise ValidationError(
            "Amendment pass-with-nits review subject/report/ledger/deliverable "
            "does not match the current issue")

    _ensure_no_active_amendment_direct_run(engine, issue)
    marker = _amendment_nits_marker(amendment, issue, reason)
    existing = existing_marker
    if existing not in (None, {}):
        if not amendment_review_nits_acceptance_is_valid(existing):
            raise ValidationError(
                "The existing amendment nits acceptance marker is malformed; "
                "refusing to overwrite it")
        immutable_fields = set(marker) - {"reason"}
        if any(existing.get(field) != marker.get(field) for field in immutable_fields):
            raise ValidationError(
                "The existing amendment nits acceptance marker does not match "
                "the current sealed review; refusing to overwrite it")
        marker = existing
    elif require_marker:
        raise ValidationError(
            "Amendment pass-with-nits requires explicit operator acceptance first; "
            "run `omac dag amend accept-nits` before `omac dag amend accept`")

    return issue, marker


def accept_amendment_nits(
    engine: Any,
    manifest_path: str,
    amendment_file: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Record explicit acceptance of amendment nits without applying the amendment."""
    amendment = load_amendment_file(amendment_file)
    issue, marker = _validate_amendment_nits_state(
        engine, manifest_path, amendment, reason=reason, require_marker=False)
    if getattr(issue, "review_nits_acceptance", None) in (None, {}):
        _ensure_no_active_amendment_direct_run(engine, issue)
        updated = apply_one(UpdateMetadata(issue.id, {'review_nits_acceptance': marker}), Ports(store=engine.store))
        if updated.review_nits_acceptance != marker:
            raise ValidationError(
                "Amendment operator acceptance marker was not persisted; "
                "refusing to continue")
        issue = updated
    _ensure_no_active_amendment_direct_run(engine, issue)
    final = engine.store.get_work_item(issue.id)
    if not amendment_review_nits_acceptance_is_valid(
        getattr(final, "review_nits_acceptance", None)
    ):
        raise ValidationError(
            "Amendment operator acceptance marker did not survive read-after-write")
    return {
        "state": "nits_accepted",
        "manifest": manifest_path,
        "amendment_file": amendment_file,
        "amendment_id": amendment["amendment_id"],
        "issue_id": issue.id,
        "reviewer_verdict": "pass-with-nits",
        "next_action": f"omac dag amend accept {manifest_path} {amendment_file}",
    }


def accept_amendment(
    engine: Any,
    manifest_path: str,
    amendment_file: str,
    *,
    reason: str,
    agent_pool: set[str],
) -> dict[str, Any]:
    amendment = load_amendment_file(amendment_file)
    review = amendment.get("review") or {}
    issue_id = review.get("issue_id")
    if not issue_id:
        raise ValidationError("Amendment review.issue_id is missing")
    issue = engine.store.get_work_item(issue_id)
    issue_kind = getattr(issue.kind, "value", issue.kind)
    if issue_kind != TaskKind.AMENDMENT.value:
        raise ValidationError(
            "Amendment review.issue_id must reference an amendment work item")
    current_manifest = load_manifest(manifest_path)
    already_applied = (
        current_manifest.meta.get("last_amendment_id")
        == amendment.get("amendment_id")
    )
    non_terminal_formal = []
    for node_id in authoring_recovery_node_ids(current_manifest, amendment):
        node = current_manifest.nodes.get(node_id)
        if node is None or not node.work_item_id:
            continue
        non_terminal_formal.extend(
            (node_id, run.id)
            for run in engine.runtime.list_runs(node.work_item_id)
            if run.formal and not run.terminal
        )
    if non_terminal_formal:
        details = ", ".join(
            f"{node_id}={run_id}" for node_id, run_id in non_terminal_formal)
        raise ValidationError(ui(
            "Amendment authoring recovery is blocked by active formal Agent "
            "Runs or formal Agent Runs without an explicit terminal state: "
            f"{details}. Wait for them to become explicitly terminal, "
            "then repeat the same accept command.",
            "amendment authoring 恢复被活跃 formal Agent Run 阻断："
            f"{details}。请等待这些 Run 明确终止后，重复同一个 accept 命令。",
        ))
    if issue.review_verdict == "pass-with-nits":
        # Revalidate the immutable operator marker immediately before apply.  A
        # marker accepted earlier is not permission to consume changed Store
        # facts or a newly active Reviewer Run.
        _validate_amendment_nits_state(
            engine, manifest_path, amendment, reason=reason,
            require_marker=True,
        )
    elif not already_applied and (
        issue.review_verdict != "pass" or issue.phase != TaskPhase.CONFIRMATION
    ):
        raise ValidationError(ui(
            "Human acceptance is allowed only after Reviewer pass and confirmation phase.",
            "只有 Reviewer pass 且进入 confirmation 后才能人工 accept。"))

    acceptance = (
        None if already_applied
        else _acceptance_for_manifest(current_manifest, manifest_path)
    )

    result = apply_amendment(
        manifest_path, amendment, engine.store, agent_pool,
        amendment_file=amendment_file, acceptance=acceptance, runtime=engine.runtime)
    amendment["human_confirmation"] = "applied"
    amendment["human_reason"] = reason
    amendment["apply_result"] = result
    _write_yaml_atomic(amendment_file, amendment)
    apply(finish_clearing_decision(issue_id), Ports(store=engine.store))
    return {**result, "issue_id": issue_id, "state": "applied"}
