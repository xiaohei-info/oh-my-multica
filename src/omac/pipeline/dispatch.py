"""dispatch — 协议文本、submit 模板与左移校验入口(docs/design/README.md §7.4)。

work show 按(kind × phase × 身份)输出任务上下文与执行协议。
协议文本与 submit 参数在此集中定义,供 work show 与 work submit 共享,
避免双份拷贝导致漂移(验收标准:submit 模板与实际参数一致)。

work submit 的左移参数门 + 证据校验 + 原子 metadata 写入 + 阶段推进,
由 cli.commands.work 调用;复用 P2.2 evidence validators 与 core/lint。
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from omac.core import evidence as evidence_mod
from omac.core.acceptance import load_acceptance_doc, load_acceptance_doc_file
from omac.core.contract_boundaries import (
    CONTRACT_BOUNDARY_SCHEMA,
    responsibility_summary,
)
from omac.core.lint import lint as lint_manifest, lint_increment
from omac.core.manifest import Contract, _dump_contract, _load_contract, load_manifest, loads_manifest
from omac.core.project_rules import END_MARKER, START_MARKER
from omac.core.retry_budget import bounce_budget_projection
from omac.core.review_convergence import (
    REVIEW_PROTOCOL_VERSION,
    advance_review_ledger,
    open_blockers,
    required_closures,
)
from omac.core.submit_rejection import (
    FAILURE_CLASS_METADATA_BUDGET, SubmitRejection, format_submit_rejection,
)
from omac.core.taskmeta import TaskKind, TaskPhase, current_review_ledger
from omac.core.workitem import (
    PullRequestReadiness,
    PullRequestReadinessFailure,
    PullRequestReadinessFailureKind,
    WorkItem,
    WorkItemPayload,
    WorkItemStatus,
)
from omac.engines.store import WorkItemStore, reviewer_dispatch_stopped
from omac.errors import AuthError, MetadataBudgetError, NeedsDecision, OmacError, PlatformError, ValidationError
from omac.i18n import CN, EN, t, ui
from ..engines.codehost import CodeHost
from .convergence import ConvergenceResolution, ResolutionState, resolve_convergence
from .apply import Ports, apply
from .decide_effects import AddComment, UpdateMetadata
from .decide_worker import head_proves_new_delivery
from .decide_transitions import advance_to_review, block_with_decision, finish_with_delivery




# 注入到 project description 的常驻 Agent 路由。这里只说明入口和权威顺序，
# 不复制具体角色协议；当前任务的动态事实由 work show 生成。
OMAC_PROJECT_DESCRIPTION = """本 project 由 omac 编排。**判据:只有标题带 `[DAG:...]` 前缀的 issue 是 omac 派发的
执行任务**,需经 omac 处理;无此前缀的 issue 按其 body 常规处理(不要把它当被派发任务、
不要对它跑 omac work show/submit —— 但若 body 明确要求你运行 omac 命令,照 body 执行)。

被指派到 `[DAG:...]` 任务时(无论你的角色是 planner/orchestrator/worker/reviewer/acceptor),
omac CLI 已在 PATH 上。第一步只运行:

  omac work show <该 issue id> --output json

把返回的 task/context/protocol/authority 当作当前实例事实;按 guide_refs 只读取本任务需要的
静态 guide,静态 guide 不得覆盖实例事实。完成后执行返回的精确 submit 命令。
不要编造参数,也不要手改 issue metadata 或平台状态。
"""


def project_description(language: str = EN) -> str:
    return ui(
        """This project is orchestrated by OMAC. Only issues whose titles start with `[DAG:...]` are OMAC-dispatched tasks. Handle other issues normally unless their body explicitly asks you to run an OMAC command.

When assigned a `[DAG:...]` task, first run:

  omac work show <issue-id> --output json

Treat the returned task, context, protocol, and authority as current instance facts. Load only the topics listed in guide_refs; static guides never override instance facts. Finish with the exact submit command returned by work show. Do not invent arguments or edit issue metadata, assignees, or platform status manually.
""",
        OMAC_PROJECT_DESCRIPTION,
        language=language,
    )


# work show 的「现在做什么」——严格按当前这件任务(kind × phase)收窄,不 role-mix。
# 静态深度(交付文件 schema、铁律清单)全在 guide,协议不再内联复制;show 只给一句话
# 动作。对应 guide topic 通过独立的 guide_refs 字段返回,避免把命令混进动作语义。
_AUTHORING_ACTION_KEYS = {
    TaskKind.PLAN: "work.protocol.plan",
    TaskKind.ACCEPTANCE: "work.protocol.acceptance",
    TaskKind.DECOMPOSE: "work.protocol.decompose",
    TaskKind.AMENDMENT: "work.protocol.decompose",
    TaskKind.DEVELOP: "work.protocol.develop",
    TaskKind.FINAL_ACCEPTANCE: "work.protocol.final_acceptance",
}


def _next_action(kind: TaskKind, phase: TaskPhase, language: str) -> str:
    """「现在做什么」:只陈述当前动作,不混入静态 guide 命令。"""
    if phase == TaskPhase.REVIEW:
        action = t("work.protocol.review", language=language)
    else:
        key = _AUTHORING_ACTION_KEYS.get(kind)
        action = t(key, language=language) if key else ""
    safe_content = (
        t("work.protocol.review_safe_content", language=language)
        if kind == TaskKind.DEVELOP and phase == TaskPhase.REVIEW
        else ""
    )
    role_guard = (
        t("work.protocol.reviewer_role_guard", language=language)
        if phase == TaskPhase.REVIEW
        else ""
    )
    control = t("work.protocol.control", language=language)
    terminal = _command_terminal_protocol(language)
    return "\n".join(
        part for part in (action, safe_content, role_guard, control, terminal)
        if part)


def _command_terminal_protocol(language: str) -> str:
    """OMAC CLI 调用共享同一条终态判定，避免 show/submit 规则漂移。"""
    return t("work.protocol.command_terminal", language=language)


# ==================== submit 参数(单一事实源,防漂移) ====================

# 全部 submit 参数名 → argparse 注册 kwargs
SUBMIT_PARAM_SPECS: Dict[str, Dict[str, Any]] = {
    "--plan-file": {},
    "--project-rules-file": {},
    "--acceptance-file": {},
    "--manifest-file": {},
    "--amendment-file": {},
    "--pr-url": {},
    "--verification-file": {},
    "--verdict": {"choices": ["pass", "pass-with-nits", "reject"]},
    "--report-file": {},
    "--acceptance-results-file": {},
}

# (kind, phase) → 该组合使用的 submit 参数名(有序)
SUBMIT_PARAMS_BY_KIND_PHASE: Dict[Tuple[TaskKind, TaskPhase], List[str]] = {
    (TaskKind.PLAN, TaskPhase.AUTHORING): [
        "--plan-file", "--project-rules-file"],
    (TaskKind.PLAN, TaskPhase.REVIEW): ["--verdict", "--report-file"],
    (TaskKind.ACCEPTANCE, TaskPhase.AUTHORING): ["--acceptance-file"],
    (TaskKind.ACCEPTANCE, TaskPhase.REVIEW): ["--verdict", "--report-file"],
    (TaskKind.DECOMPOSE, TaskPhase.AUTHORING): ["--manifest-file"],
    (TaskKind.AMENDMENT, TaskPhase.AUTHORING): ["--amendment-file"],
    (TaskKind.AMENDMENT, TaskPhase.REVIEW): ["--verdict", "--report-file"],
    (TaskKind.DECOMPOSE, TaskPhase.REVIEW): ["--verdict", "--report-file"],
    (TaskKind.DEVELOP, TaskPhase.AUTHORING): ["--pr-url", "--verification-file"],
    (TaskKind.DEVELOP, TaskPhase.REVIEW): ["--verdict", "--report-file"],
    (TaskKind.FINAL_ACCEPTANCE, TaskPhase.AUTHORING): ["--acceptance-results-file"],
}


_REVIEW_BASIS = frozenset({
    WorkItemPayload.CONTRACT,
    WorkItemPayload.REVIEW_OBLIGATIONS,
    WorkItemPayload.REVIEW_LEDGER,
})

SUBMIT_HYDRATION_BY_KIND_PHASE = {
    (TaskKind.DEVELOP, TaskPhase.AUTHORING): frozenset({
        WorkItemPayload.CONTRACT,
    }),
    (TaskKind.DEVELOP, TaskPhase.REVIEW): _REVIEW_BASIS,
    (TaskKind.PLAN, TaskPhase.AUTHORING): frozenset(),
    (TaskKind.PLAN, TaskPhase.REVIEW): _REVIEW_BASIS | frozenset({
        WorkItemPayload.DELIVERABLE,
        WorkItemPayload.PROJECT_RULES,
    }),
    (TaskKind.ACCEPTANCE, TaskPhase.AUTHORING): frozenset(),
    (TaskKind.ACCEPTANCE, TaskPhase.REVIEW): _REVIEW_BASIS | frozenset({
        WorkItemPayload.DELIVERABLE,
    }),
    (TaskKind.DECOMPOSE, TaskPhase.AUTHORING): frozenset({WorkItemPayload.CONTRACT}),   # an incremental decomposition is linted against its base manifest
    (TaskKind.DECOMPOSE, TaskPhase.REVIEW): _REVIEW_BASIS | frozenset({
        WorkItemPayload.DELIVERABLE,
    }),
    (TaskKind.AMENDMENT, TaskPhase.AUTHORING): frozenset(),
    (TaskKind.AMENDMENT, TaskPhase.REVIEW): _REVIEW_BASIS | frozenset({
        WorkItemPayload.DELIVERABLE,
    }),
    (TaskKind.FINAL_ACCEPTANCE, TaskPhase.AUTHORING): frozenset({
        WorkItemPayload.CONTRACT,
    }),
}


def submit_hydration_plan(
    kind: TaskKind, phase: TaskPhase,
) -> frozenset[WorkItemPayload]:
    """Return the attachment bodies required by one submit validation path."""
    try:
        return SUBMIT_HYDRATION_BY_KIND_PHASE[(kind, phase)]
    except KeyError as exc:
        raise ValidationError(ui(
            f"Unsupported delivery combination: {kind.value} × {phase.value}",
            f"未支持的交付组合: {kind.value} × {phase.value}",
        )) from exc


# Agent 消费内容的权威顺序。越靠前越具体、越接近当前实例。
_AUTHORITY_KEYS = (
    "work.authority.current",
    "work.authority.contract",
    "work.authority.role",
    "work.authority.artifact",
    "work.authority.workflow",
)


def authority_order(language: str = EN) -> List[str]:
    return [t(key, language=language) for key in _AUTHORITY_KEYS]


# 当前 kind × phase 所需的最小静态知识集合。保持命令完整,Agent 可直接执行。
GUIDE_REFS_BY_KIND_PHASE: Dict[Tuple[TaskKind, TaskPhase], List[str]] = {
    (TaskKind.PLAN, TaskPhase.AUTHORING): [
        "omac guide role planner", "omac guide artifact design"],
    (TaskKind.PLAN, TaskPhase.REVIEW): [
        "omac guide role reviewer", "omac guide artifact design"],
    (TaskKind.ACCEPTANCE, TaskPhase.AUTHORING): [
        "omac guide role planner", "omac guide artifact acceptance"],
    (TaskKind.ACCEPTANCE, TaskPhase.REVIEW): [
        "omac guide role reviewer", "omac guide artifact acceptance"],
    (TaskKind.DECOMPOSE, TaskPhase.AUTHORING): [
        "omac guide role orchestrator", "omac guide artifact manifest"],
    (TaskKind.DECOMPOSE, TaskPhase.REVIEW): [
        "omac guide role reviewer", "omac guide artifact manifest"],
    (TaskKind.AMENDMENT, TaskPhase.AUTHORING): [
        "omac guide role orchestrator", "omac guide artifact manifest"],
    (TaskKind.AMENDMENT, TaskPhase.REVIEW): [
        "omac guide role reviewer", "omac guide artifact manifest"],
    (TaskKind.DEVELOP, TaskPhase.AUTHORING): [
        "omac guide role worker", "omac guide artifact evidence"],
    (TaskKind.DEVELOP, TaskPhase.REVIEW): [
        "omac guide role reviewer", "omac guide artifact evidence"],
    (TaskKind.FINAL_ACCEPTANCE, TaskPhase.AUTHORING): [
        "omac guide role acceptor",
        "omac guide artifact acceptance",
        "omac guide artifact evidence",
    ],
}


SUBMIT_CONFIRMATION = {
    "may_run_long": True,
    "terminal_result_required": True,
    "wait_when": [
        "running",
        "session",
        "missing_tool_result",
        "incomplete_output",
        "unknown_result",
    ],
    "success_requires": {
        "exit_code": 0,
        "json": {
            "ok": True,
            "terminal": True,
            "next_action": "stop",
        },
    },
    "validation_error": "fix-and-resubmit",
}


def guide_refs_for(kind: TaskKind, phase: TaskPhase) -> List[str]:
    """返回当前任务所需 guide 命令的副本,防止调用方修改单一事实源。"""
    return list(GUIDE_REFS_BY_KIND_PHASE.get((kind, phase), []))


def submit_params_for(kind: TaskKind, phase: TaskPhase) -> List[str]:
    """按(kind × phase)返回 submit 参数名列表(与 work submit 注册一致)。"""
    return SUBMIT_PARAMS_BY_KIND_PHASE.get((kind, phase), [])


def submit_template_for(kind: TaskKind, phase: TaskPhase, issue_id: str) -> str:
    """按(kind × phase)生成精确的 submit 命令模板(参数带路径占位)。"""
    params = submit_params_for(kind, phase)
    if not params:
        return f"omac work submit {issue_id}"
    parts = [f"omac work submit {issue_id}"]
    for p in params:
        if p == "--verdict":
            parts.append(f"{p} <pass|pass-with-nits|reject>")
        else:
            # 取占位名:去掉 --,替换 - 为 _
            placeholder = p[2:].replace("-", "_")
            parts.append(f"{p} <{placeholder}>")
    return " ".join(parts)


# ==================== show 输出构建 ====================

def _env_setup_checklist(item: Any) -> Optional[List[str]]:
    """develop×review:从 worker 的 verification 提取 env_setup 复跑清单。"""
    verification = getattr(item, "verification", None)
    if not verification or not isinstance(verification, dict):
        return None
    env_setup = verification.get("env_setup")
    if not env_setup or not isinstance(env_setup, list):
        return None
    return list(env_setup)


def _previous_review_context(item: Any) -> Optional[Dict[str, Any]]:
    from ..core.taskmeta import review_feedback_is_current
    handoff = getattr(item, "worker_handoff", None)
    if not review_feedback_is_current(item, handoff):
        return None
    report = getattr(item, "review_report", None)
    report_ref = getattr(item, "review_report_ref", None)
    comment = getattr(item, "review_comment", None)
    if not report and not report_ref and not comment:
        handoff = getattr(item, "worker_handoff", None)
        if (
            getattr(handoff, "gate", None)
            not in {"review", "review-nits", "operator-retry"}
            or not handoff.is_causally_bound()
        ):
            return None
        feedback = getattr(handoff, "source_review_feedback", None)
        if not isinstance(feedback, dict) or not feedback:
            return None
        previous = {}
        verdict = feedback.get("verdict")
        if verdict:
            previous["verdict"] = verdict
        source_report_ref = feedback.get("report_ref")
        if isinstance(source_report_ref, dict) and source_report_ref:
            previous["report_ref"] = source_report_ref
        ledger_ref = feedback.get("ledger_ref")
        if isinstance(ledger_ref, dict) and ledger_ref:
            previous["ledger_ref"] = ledger_ref
        nits = feedback.get("nits")
        if isinstance(nits, list) and nits:
            previous["nits"] = list(nits)
        blockers = feedback.get("blockers")
        if isinstance(blockers, list) and blockers:
            previous["blockers"] = list(blockers)
        source_comment = feedback.get("comment")
        if isinstance(source_comment, str) and source_comment:
            previous["comment"] = source_comment
        return previous or None

    previous: Dict[str, Any] = {}
    verdict = getattr(item, "review_verdict", None)
    if not verdict and isinstance(report, dict):
        verdict = report.get("verdict")
    if verdict:
        previous["verdict"] = verdict
    if report:
        previous["report"] = report
    if report_ref:
        previous["report_ref"] = report_ref
    if comment:
        previous["comment"] = comment
    return previous


def _operator_retry_context(item: Any) -> Optional[Dict[str, Any]]:
    """Expose an explicit retry as current execution fact, not persisted state."""
    handoff = getattr(item, "worker_handoff", None)
    gate = (
        handoff.get("gate")
        if isinstance(handoff, Mapping)
        else getattr(handoff, "gate", None)
    )
    if gate != "operator-retry":
        return None
    return {
        "gate": "operator-retry",
        "requires_fresh_submission": True,
        "previous_verification_is_baseline_only": True,
    }

def _show_task(item: Any, kind: TaskKind, phase: TaskPhase, identity: str) -> Dict[str, Any]:
    task = {
        "kind": kind.value,
        "phase": phase.value,
        "status": (
            item.status.value
            if hasattr(item.status, "value")
            else str(item.status)
        ),
        "dag_key": item.dag_key,
        "issue_id": item.id,
        "issue_key": getattr(item, "identifier", None),
        "title": item.title,
        "worker": item.worker,
        "reviewer": item.reviewer,
        "identity": identity,
        "blocked_by": list(getattr(item, "blocked_by", None) or []),
        "wave": getattr(item, "wave", None),
        "bounces": (
            item.bounces.as_dict()
            if hasattr(getattr(item, "bounces", None), "as_dict")
            else {}
        ),
    }
    bounce_budget = bounce_budget_projection(item)
    if bounce_budget is not None:
        task["bounce_budget"] = bounce_budget
    return task


# Optional item attributes copied into the show context verbatim when present.
_SHOW_PASSTHROUGH = (
    "contract_ref", "decision_required", "review_nits_acceptance", "review_continuation",
    "amendment_attempt",
)


def _show_base_context(item: Any, kind: TaskKind, historical: bool) -> Dict[str, Any]:
    contract = getattr(item, "contract", None)
    if isinstance(contract, dict):
        contract_payload = contract
    elif contract is not None:
        contract_payload = _dump_contract(contract)
    else:
        contract_payload = None

    context: Dict[str, Any] = {
        "issue_description": getattr(item, "description", ""),
        "contract": contract_payload,
    }
    if historical:
        for field in ("artifacts", "verification", "verification_ref", "deliverable", "deliverable_ref"):
            value = getattr(item, field, None)
            if value is not None:
                context[field] = value
        if getattr(item, "review_ledger", None) is not None:
            context["review_history"] = {
                "ledger": deepcopy(item.review_ledger),
                "ledger_ref": getattr(item, "review_ledger_ref", None),
                "validation": "unverified-history",
                "active_convergence_evidence": False,
            }
    responsibility = responsibility_summary(contract)
    if responsibility is not None:
        context["responsibility"] = responsibility
    if kind in {TaskKind.DECOMPOSE, TaskKind.AMENDMENT}:
        context["contract_boundary_schema"] = deepcopy(CONTRACT_BOUNDARY_SCHEMA)
    for field in _SHOW_PASSTHROUGH:
        value = getattr(item, field, None)
        if value is not None:
            context[field] = value
    machine_feedback = getattr(item, "machine_feedback", None)
    if machine_feedback is not None:
        context["machine_feedback"] = machine_feedback
        machine_feedback_ref = getattr(item, "machine_feedback_ref", None)
        if machine_feedback_ref is not None:
            context["machine_feedback_ref"] = machine_feedback_ref
    return context


def _show_authoring_context(item: Any, context: Dict[str, Any], retry: Any, ledger: Any,
                            resolution: Any) -> None:
    if retry is not None:
        context["retry"] = retry
    previous_review = _previous_review_context(item)
    if previous_review is not None:
        context["previous_review"] = previous_review
    if isinstance(ledger, dict):
        context["review_state"] = resolution.review_state(ledger)
        closures = required_closures(ledger)
        if closures:
            context["required_closures"] = closures
        ledger_ref = getattr(item, "review_ledger_ref", None)
        if ledger_ref:
            context["review_ledger_ref"] = ledger_ref


_REVIEWER_ROLE_GUARD = {
    "role": "reviewer-only",
    "reviewer_only": True,
    "allowed_actions": [
        "inspect current facts and declared verification",
        "generate a structured review report",
        (
            "omac work submit <issue-id> --verdict "
            "<pass|pass-with-nits|reject> --report-file <report-file>"
        ),
    ],
    "forbidden_actions": [
        "omac dag amend propose",
        "omac dag amend accept",
        "modify the manifest",
        "modify platform state",
        "modify platform metadata, assignee, rerun, or cancel",
        "perform operator recovery",
        "perform operator retry",
    ],
}


def _show_review_context(item: Any, context: Dict[str, Any], ledger: Any, resolution: Any) -> None:
    """review 阶段:评审对象(deliverable) + contract + worker 的 env_setup。"""
    context["reviewer_role_guard"] = deepcopy(_REVIEWER_ROLE_GUARD)
    context["deliverable"] = item.deliverable
    for key in (
        "deliverable_ref",
        "project_rules",
        "project_rules_ref",
        "artifacts",
        "verification",
        "verification_ref",
    ):
        value = getattr(item, key, None)
        if value is not None:
            context[key] = value
    env_setup = _env_setup_checklist(item)
    if env_setup is not None:
        context["env_setup"] = env_setup
    obligations = getattr(item, "review_obligations", None)
    if obligations:
        context["review_protocol"] = REVIEW_PROTOCOL_VERSION
        context["review_obligations"] = list(obligations)
        obligations_ref = getattr(item, "review_obligations_ref", None)
        if obligations_ref:
            context["review_obligations_ref"] = obligations_ref
        context["prior_open_blockers"] = open_blockers(ledger)
        context["review_state"] = resolution.review_state(ledger)
        ledger_ref = getattr(item, "review_ledger_ref", None)
        if ledger_ref:
            context["review_ledger_ref"] = ledger_ref


def _show_blocker_control(item: Any, kind: TaskKind, phase: TaskPhase, control: Dict[str, Any]) -> None:
    if kind == TaskKind.DEVELOP and phase == TaskPhase.AUTHORING:
        control["report_blocker"] = f"omac work block {item.id} --report-file <blocker.yaml>"
        from .worker_blocker import blocker_template
        template = blocker_template(item)
        if template is not None:
            control["blocker_report_template"] = template
        if item.owner_answer:
            control["owner_answer"] = deepcopy(item.owner_answer)
    elif kind == TaskKind.AMENDMENT and phase == TaskPhase.AUTHORING:
        from .amendment_scope_gap import scope_gap_template
        control["report_blocker"] = f"omac work block {item.id} --report-file <scope-gap.yaml>"
        control["blocker_report_template"] = scope_gap_template(item)


def build_show_output(
    item: Any, identity: str, *, language: str = EN, code_host_type: str = "github",
) -> Dict[str, Any]:
    """构建 work show 的 Agent-first 完整事实包。

    参数:
        item: WorkItem(来自 store.get_work_item)
        identity: 当前 agent 的身份描述(如 "worker:alice" 或 "reviewer:bob")

    返回 dict:
        task: 任务标识(kind/phase/status/dag_key/issue_id/title/worker/reviewer)
        context: 完整上下文(contract 全量 or 评审对象 + env_setup)
        protocol: 该 kind×phase 的执行协议
        submit: 精确的 submit 命令模板
        authority: 冲突时的内容权威顺序
        guide_refs: 当前任务所需的最小静态知识集合
    """
    kind: TaskKind = item.kind
    phase: TaskPhase = _resolve_phase(item, item.phase)
    ledger = current_review_ledger(item)
    historical = item.status == WorkItemStatus.DONE
    if historical:
        resolution = ConvergenceResolution(ResolutionState.VALID)
        ledger = None
    else:
        resolution = resolve_convergence(item, node_id=getattr(item, "dag_key", None))
    resolution.raise_if_invalid(ValidationError, item.id)

    context = _show_base_context(item, kind, historical)
    retry = None
    if phase == TaskPhase.AUTHORING:
        if kind == TaskKind.DEVELOP:
            retry = _operator_retry_context(item)
        _show_authoring_context(item, context, retry, ledger, resolution)
    else:
        _show_review_context(item, context, ledger, resolution)

    source_refs = normalize_source_refs(getattr(item, "source_refs", None))
    if source_refs:
        context["source_issues"] = source_refs

    if code_host_type == "git" and kind == TaskKind.DEVELOP and phase == TaskPhase.AUTHORING:
        protocol = t("work.protocol.develop_git", language=language) + "\n" + t(
            "work.protocol.command_terminal", language=language)
    else:
        protocol = _next_action(kind, phase, language)
        if code_host_type == "git" and kind == TaskKind.DEVELOP and phase == TaskPhase.REVIEW:
            protocol += "\n" + t("work.protocol.review_git", language=language)
    issue_key = getattr(item, "identifier", None)
    if (
        code_host_type != "git"
        and kind == TaskKind.DEVELOP
        and phase == TaskPhase.AUTHORING
        and issue_key
    ):
        protocol += "\n" + t(
            "work.protocol.pr_link", language=language, issue_key=issue_key)
    if retry is not None:
        protocol += "\n" + t(
            "work.protocol.operator_retry", language=language)

    output = {
        "task": _show_task(item, kind, phase, identity),
        "context": context,
        "protocol": protocol,
        "control": {
            "platform_writes": "omac-only",
            "submit_is_terminal": True,
            "post_submit_actions": [],
            "submit_confirmation": deepcopy(SUBMIT_CONFIRMATION),
        },
        "submit": submit_template_for(kind, phase, item.id),
        "authority": authority_order(language),
        "guide_refs": guide_refs_for(kind, phase),
    }
    if not historical:
        _show_blocker_control(item, kind, phase, output["control"])
    resolution.apply_to_show(output, context)
    if historical:
        output["submit"] = None
    return output


# ==================== work submit 左移校验(P2.4) ====================

ALL_PARAMS = (
    "plan_file",
    "project_rules_file",
    "acceptance_file",
    "manifest_file",
    "amendment_file",
    "pr_url",
    "verification_file",
    "verdict",
    "report_file",
    "acceptance_results_file",
)

# kind * phase → 该组合合法且必填的参数名。
SPECS: Dict[TaskKind, Dict[TaskPhase, tuple]] = {
    TaskKind.PLAN: {
        TaskPhase.AUTHORING: ("plan_file", "project_rules_file"),
        TaskPhase.REVIEW: ("verdict", "report_file"),
    },
    TaskKind.ACCEPTANCE: {
        TaskPhase.AUTHORING: ("acceptance_file",),
        TaskPhase.REVIEW: ("verdict", "report_file"),
    },
    TaskKind.DECOMPOSE: {
        TaskPhase.AUTHORING: ("manifest_file",),
        TaskPhase.REVIEW: ("verdict", "report_file"),
    },
    TaskKind.AMENDMENT: {
        TaskPhase.AUTHORING: ("amendment_file",),
        TaskPhase.REVIEW: ("verdict", "report_file"),
    },
    TaskKind.DEVELOP: {
        TaskPhase.AUTHORING: ("pr_url", "verification_file"),
        TaskPhase.REVIEW: ("verdict", "report_file"),
    },
    TaskKind.FINAL_ACCEPTANCE: {
        TaskPhase.AUTHORING: ("acceptance_results_file",),
    },
}


def _kind(value: Any) -> TaskKind:
    if isinstance(value, TaskKind):
        return value
    try:
        return TaskKind(str(value))
    except ValueError:
        raise ValidationError(ui(
            f"Unknown task type {value!r}. Expected: {', '.join(k.value for k in TaskKind)}",
            f"未知的任务类型 {value!r} —— 应为: {', '.join(k.value for k in TaskKind)}"))


def _phase(value: Any) -> TaskPhase:
    if isinstance(value, TaskPhase):
        return value
    try:
        return TaskPhase(str(value))
    except ValueError:
        raise ValidationError(ui(
            f"Unknown phase {value!r}. Expected: {', '.join(p.value for p in TaskPhase)}",
            f"未知的阶段 {value!r} —— 应为: {', '.join(p.value for p in TaskPhase)}"))


def _param_cli_name(param: str) -> str:
    return "--" + param.replace("_", "-")


def validate_params(kind: TaskKind, phase: TaskPhase, provided: Dict[str, Any]) -> None:
    """参数按 kind×phase 校验:缺 / 多 / 错 → raise ValidationError(报错即教学)。"""

    if kind not in SPECS or phase not in SPECS[kind]:
        available = ", ".join(p.value for p in SPECS.get(kind, {})) or ui("none", "无")
        raise ValidationError(ui(
            f"{kind.value} has no {phase.value} delivery. Available phases: {available}",
            f"{kind.value} 没有 {phase.value} 阶段的交付 —— 该 kind 可用的阶段为: {available}"))

    expected = set(SPECS[kind][phase])
    given = {name for name, value in provided.items() if value is not None}

    missing = sorted(expected - given)
    extra = sorted(given - expected)

    if not missing and not extra:
        return

    spec_human = " + ".join(_param_cli_name(p) for p in sorted(expected))
    lines = []
    if missing:
        lines.append(ui(
            f"Missing parameters required by {kind.value} × {phase.value}: ",
            f"缺少参数({kind.value} × {phase.value} 需要): ")
            + ", ".join(_param_cli_name(m) for m in missing))
    if extra:
        lines.append(ui(
            f"Unexpected parameters for {kind.value} × {phase.value}: ",
            f"多余参数({kind.value} × {phase.value} 不需要): ")
            + ", ".join(_param_cli_name(e) for e in extra))
    lines.append(ui(
        f"Usage: omac work submit <issue-id> {spec_human}",
        f"正确用法: omac work submit <issue-id> {spec_human}"))
    raise ValidationError("\n".join(lines))


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        raise ValidationError(ui(f"File not found: {path}", f"文件不存在: {path}"))
    except OSError as exc:
        raise ValidationError(ui(
            f"Could not read file {path}: {exc}", f"无法读取文件 {path}: {exc}"))


def _parse_structured(path: str) -> Any:
    """交付结构文件统一解析:优先 JSON,失败回退 YAML;plan 交付不在此列(纯文本)。"""
    text = _read_text(path)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        if data is None:
            raise ValidationError(ui(
                f"{path} is empty (null)", f"{path} 内容为空(null)"))
        return data
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValidationError(ui(
            f"{path} is neither valid JSON nor valid YAML: {exc}\nFix the file and retry.",
            f"{path} 既不是合法 JSON 也不是合法 YAML: {exc}\n请修正文件内容后重试"))
    if data is None:
        raise ValidationError(ui(f"{path} is empty", f"{path} 内容为空"))
    return data


def _contract_from_item(item: WorkItem) -> Any:
    """把 work item 上的 contract 统一成 Contract 对象(若已是则透传)。

    multica 落在 metadata 里,get 回的是 dict;测试替身可能直接把 Contract 挂回 item。
    """
    from ..core.manifest import Contract as _Contract

    raw = getattr(item, "contract", None)
    if raw is None:
        return None
    if isinstance(raw, _Contract):
        return raw
    return _load_contract(raw)


# 供左移校验用的轻量 node / item 形态(P2.2 validators 只看这几个属性)。
class _Node:
    def __init__(self, contract: Any):
        self.contract = contract


class _Item:
    def __init__(
        self,
        artifacts: Optional[Dict[str, Any]] = None,
        verification: Optional[Dict[str, Any]] = None,
        review_verdict: Optional[str] = None,
        review_report: Optional[Dict[str, Any]] = None,
        review_obligations: Optional[List[Dict[str, Any]]] = None,
        review_ledger: Optional[Dict[str, Any]] = None,
        review_subject_digest: Optional[str] = None,
    ):
        self.artifacts = artifacts
        self.verification = verification
        self.review_verdict = review_verdict
        self.review_report = review_report
        self.review_obligations = review_obligations
        self.review_ledger = review_ledger
        self.review_subject_digest = review_subject_digest


def _validate_plan_authoring(
    plan_file: str, project_rules_file: str,
) -> tuple[str, str]:
    """plan 两份交付原子校验:文件存在且非空。"""
    plan_content = _read_text(plan_file)
    if not plan_content.strip():
        raise ValidationError(ui(
            f"Plan file is empty: {plan_file}", f"plan 文件为空: {plan_file}"))
    project_rules = _read_text(project_rules_file)
    if not project_rules.strip():
        raise ValidationError(ui(
            f"Project rules file is empty: {project_rules_file}",
            f"project-rules 文件为空: {project_rules_file}"))
    if START_MARKER in project_rules or END_MARKER in project_rules:
        raise ValidationError(ui(
            "Project rules must not contain OMAC markers; submit only the Markdown body. "
            "OMAC adds the managed markers when it updates AGENTS.md.",
            "project-rules 不得包含 OMAC 标记；只提交 Markdown 正文。"
            "OMAC 更新 AGENTS.md 时会自行添加管理标记。"))
    return plan_content, project_rules


def _validate_acceptance_authoring(acceptance_file: str) -> str:
    """acceptance 交付按验收文档 schema 校验。返回文件内容。"""
    try:
        load_acceptance_doc_file(acceptance_file)
    except (ValueError, OSError) as exc:
        raise ValidationError(ui(
            f"Acceptance file validation failed: {exc}",
            f"acceptance 文件校验失败: {exc}"))
    return _read_text(acceptance_file)


def _validate_decompose_authoring(
    manifest_file: str, pool: Set[str], base_manifest: Any = None,
) -> str:
    """decompose 交付做基础结构校验 + manifest 过 lint。返回文件内容。

    base_manifest 提供时(增量 decompose),用 lint_increment 校验(允许引用既有节点);
    否则 standalone lint(整图必须自洽)。
    """
    content = Path(manifest_file).read_text(encoding="utf-8")
    try:
        manifest = load_manifest(manifest_file)
    except (ValueError, OSError) as exc:
        raise ValidationError(ui(
            f"Could not parse manifest: {exc}", f"manifest 解析失败: {exc}"))
    if base_manifest is not None:
        errors = lint_increment(manifest, base_manifest, pool)
    else:
        errors = lint_manifest(manifest, pool)
    if errors:
        raise ValidationError(ui(
            "Manifest lint failed:\n  - " + "\n  - ".join(errors),
            "manifest lint 失败:\n  - " + "\n  - ".join(errors)))
    return content


def _validate_amendment_authoring(amendment_file: str) -> str:
    from ..core.amendment import parse_proposal, SCHEMA

    content = _read_text(amendment_file)
    proposal = parse_proposal(content)
    if proposal.get("schema") != SCHEMA:
        raise ValidationError(ui(
            f"Amendment schema must be {SCHEMA}",
            f"amendment schema 必须是 {SCHEMA}"))
    if not isinstance(proposal.get("operations"), list) or not proposal["operations"]:
        raise ValidationError(ui(
            "Amendment operations must be a non-empty list.",
            "amendment operations 必须是非空列表。"))
    return content


def _validate_develop_authoring(
    code_host: CodeHost | None, pr_url: str, verification_file: str, item: WorkItem
) -> tuple[Dict[str, Any], PullRequestReadiness]:
    """develop × authoring 左移校验:复用 P2.2 validate_worker_evidence。"""
    readiness = _validate_pr_ready_for_handoff(code_host, pr_url)
    verification = _parse_structured(verification_file)
    node = _Node(_contract_from_item(item))
    probe = _Item(artifacts={"pr_url": pr_url}, verification=verification)
    errors = evidence_mod.validate_worker_evidence(node, probe)
    if errors:
        raise ValidationError(ui(
            "Verification evidence validation failed:\n  - " + "\n  - ".join(errors),
            "verification 证据校验失败:\n  - " + "\n  - ".join(errors)))
    return verification, readiness


def _is_github_pr_url(pr_url: str) -> bool:
    return isinstance(pr_url, str) and pr_url.startswith("https://github.com/") and "/pull/" in pr_url


def _validate_pr_ready_for_handoff(
    code_host: CodeHost | None, pr_url: str,
) -> PullRequestReadiness:
    """worker 交付前置门:校验代码托管侧交付对象已就绪(非 draft、OPEN、无冲突)且有 head。

    Fail-closed:Loop 只把带 head_sha 的提交算作交付(decide_worker.handoff_has_new_delivery),
    无法核实或没有 head 的交付在这里就拒绝,不写入元数据。
    """
    if code_host is None:
        raise ValidationError(ui(
            "A develop delivery needs a code host to check its pull request, but none was provided.",
            "develop 交付需要代码托管适配器来检查 PR，但未提供。"))
    checker = getattr(code_host, "requires_readiness_check", None)
    if not (checker(pr_url) if callable(checker) else _is_github_pr_url(pr_url)):
        raise ValidationError(ui(
            f"The configured code host cannot verify this delivery reference: {pr_url}\n"
            "A GitHub code host accepts only https://github.com/<owner>/<repo>/pull/<n>. For a Git branch "
            "delivery (`branch:<name>`), no `code_host: git` configuration was found: run omac inside the "
            "repository that holds .omac/config.yaml (e.g. `cd <repo> && omac work submit ...`), "
            "or set it with `omac config set code_host git`.",
            f"当前代码托管适配器无法核实该交付引用: {pr_url}\n"
            "GitHub 适配器只接受 https://github.com/<owner>/<repo>/pull/<n>。Git 分支交付(`branch:<name>`)"
            "未找到 `code_host: git` 配置:请在含 .omac/config.yaml 的仓库目录内运行 omac"
            "(如 `cd <repo> && omac work submit ...`),或用 `omac config set code_host git` 配置。"))
    readiness = code_host.read_pull_request_readiness(pr_url)
    if isinstance(readiness, PullRequestReadinessFailure):
        if readiness.category == PullRequestReadinessFailureKind.MISSING_CLI:
            if _is_github_pr_url(pr_url):
                raise ValidationError(ui(
                    "PR readiness checks require gh CLI. Install it, sign in, and retry: "
                    "brew install gh && gh auth login",
                    "PR ready 检查需要 gh CLI。请安装并登录后重试: "
                    "brew install gh && gh auth login"))
            raise ValidationError(ui(
                f"PR/branch readiness check failed because required CLI is missing: {readiness.detail}",
                f"PR/分支 ready 检查失败，缺少必需 CLI: {readiness.detail}"))
        if readiness.category == PullRequestReadinessFailureKind.TIMEOUT:
            raise ValidationError(ui(
                f"PR/branch readiness check timed out: {pr_url}. Verify network and remote access.",
                f"PR/分支 ready 检查超时: {pr_url}。请确认网络和远端仓库可达后重试。"))
        if readiness.category in {
            PullRequestReadinessFailureKind.COMMAND,
            PullRequestReadinessFailureKind.MALFORMED,
        }:
            raise ValidationError(ui(
                f"PR/branch readiness check failed: {pr_url}\n{readiness.detail}",
                f"PR/分支 ready 检查失败: {pr_url}\n{readiness.detail}"))
        raise ValidationError(ui(
            f"PR/branch readiness result is unknown and cannot be trusted: {pr_url}",
            f"PR/分支 readiness 结果类型未知，不能信任: {pr_url}"))
    if not isinstance(readiness, PullRequestReadiness):
        raise ValidationError(ui(
            f"PR/branch readiness result is malformed and cannot be trusted: {pr_url}",
            f"PR/分支 readiness 结果格式错误，不能信任: {pr_url}"))
    if readiness.is_draft:
        raise ValidationError(ui(
            f"PR is still a draft and cannot enter CI/review/merge: {pr_url}\n"
            "Run `gh pr ready <pr-url>` or mark it ready for review before submitting.",
            f"PR 仍是 draft,不能交付给下游 CI/review/merge: {pr_url}\n"
            "请先执行 `gh pr ready <pr-url>` 或标记为 ready for review 后重试。"))
    state = readiness.state
    if state == "CONFLICTING":
        raise ValidationError(ui(
            f"Delivery branch has merge conflicts with its base branch and cannot be delivered: {pr_url}\n"
            "Rebase or merge the base branch, resolve conflicts, push, and submit again.",
            f"交付分支与基线分支存在合并冲突，不能交付: {pr_url}\n"
            "请先 rebase/merge 基线分支解决冲突并推送后再提交。"))
    if state and state != "OPEN":
        raise ValidationError(ui(
            f"Delivery PR/branch is not OPEN and cannot be delivered: {pr_url} (state={state})",
            f"交付 PR/分支状态不是 OPEN,不能交付: {pr_url} (state={state})"))
    if not str(readiness.head_sha or "").strip():
        raise ValidationError(ui(
            f"Could not read the head commit of the delivery: {pr_url}. A delivery without a head SHA "
            "cannot be handed off; push the branch and submit again.",
            f"读不到交付的 head commit: {pr_url}。没有 head SHA 的交付不能交接;请推送分支后重新提交。"))
    return readiness


def _validate_review(
    kind: TaskKind, verdict: str, report_file: str, item: WorkItem
) -> Dict[str, Any]:
    """review 阶段(各 kind 共用)左移校验:复用 P2.2 validate_review_evidence。"""
    if kind in (
        TaskKind.PLAN, TaskKind.ACCEPTANCE, TaskKind.DECOMPOSE, TaskKind.AMENDMENT,
    ) and not item.deliverable:
        raise ValidationError(ui(
            "Review target is missing because authoring was not submitted successfully. "
            "Ask the author to rerun `omac work submit`.",
            "评审对象缺失:产出正文未提交或提交失败,不能写 review verdict。"
            "请让产出者重新执行 omac work submit。"))
    if kind == TaskKind.PLAN and not item.project_rules:
        raise ValidationError(ui(
            "Plan review target is missing project rules. Ask the planner to submit both "
            "--plan-file and --project-rules-file before review.",
            "plan 评审对象缺少项目规范。请让 planner 同时提交 "
            "--plan-file 与 --project-rules-file 后再评审。"))
    report = _parse_structured(report_file)
    node = _Node(_contract_from_item(item))
    probe = _Item(
        review_verdict=verdict,
        review_report=report,
        review_obligations=getattr(item, "review_obligations", None),
        review_ledger=current_review_ledger(item),
        review_subject_digest=getattr(item, "review_subject_digest", None),
    )
    errors = evidence_mod.validate_review_evidence(node, probe)
    if errors:
        raise ValidationError(ui(
            "Review report validation failed:\n  - " + "\n  - ".join(errors),
            "review report 校验失败:\n  - " + "\n  - ".join(errors)))
    return report


def _validate_final_acceptance_authoring(
    results_file: str, item: WorkItem
) -> Dict[str, Any]:
    """final-acceptance × authoring 左移校验:复用 P2.2 validate_acceptance_results。"""
    results = _parse_structured(results_file)

    raw_doc = None
    contract = getattr(item, "contract", None)
    if isinstance(contract, dict):
        raw_doc = contract.get("acceptance_doc")
    elif contract is not None:
        raw_doc = getattr(contract, "acceptance_doc", None)

    if raw_doc is None:
        raise ValidationError(ui(
            "final-acceptance is missing acceptance_doc. Attach it at "
            "contract.acceptance_doc before submitting.",
            "final-acceptance 缺少关联的 acceptance_doc —— "
            "需先在 contract.acceptance_doc 中挂载验收文档(参见 §8)"))

    try:
        acceptance_doc = load_acceptance_doc(raw_doc) if isinstance(raw_doc, dict) else raw_doc
    except ValueError as exc:
        raise ValidationError(ui(
            f"Linked acceptance_doc is invalid: {exc}",
            f"关联的 acceptance_doc 不合法: {exc}"))

    errors = evidence_mod.validate_acceptance_results(acceptance_doc, results)
    if errors:
        raise ValidationError(ui(
            "Acceptance results validation failed:\n  - " + "\n  - ".join(errors),
            "acceptance-results 校验失败:\n  - " + "\n  - ".join(errors)))
    return results


def _resolve_phase(item: WorkItem, declared: TaskPhase) -> TaskPhase:
    """把 work item 的阶段归一化为可路由的 phase。

    docs/design/README.md §7.4:平台状态(status)由 loop / plan 流水线驱动,phase 只是
    metadata 的快拍。当 status 已经是 IN_REVIEW 时(无论 phase 字段是否更新),
    按审稿阶段路由 —— 否则同一张 issue 上后续 work submit 会被误派为 authoring。
    """
    status = getattr(item, "status", None)
    if status == WorkItemStatus.IN_REVIEW and declared == TaskPhase.AUTHORING:
        return TaskPhase.REVIEW
    return declared


def _submit_payload_is_materialized(
    payload: WorkItemPayload, value: Any,
) -> bool:
    if payload is WorkItemPayload.CONTRACT:
        return isinstance(value, Contract) or (
            isinstance(value, Mapping) and bool(value))
    if payload in {WorkItemPayload.DELIVERABLE, WorkItemPayload.PROJECT_RULES}:
        return isinstance(value, str) and bool(value.strip())
    if payload is WorkItemPayload.REVIEW_OBLIGATIONS:
        return isinstance(value, list)
    if payload is WorkItemPayload.REVIEW_LEDGER:
        return isinstance(value, Mapping)
    return isinstance(value, Mapping) and bool(value)


def _require_submit_payloads_materialized(
    projection, plan: frozenset[WorkItemPayload], item: WorkItem,
) -> None:
    missing = [
        payload.value
        for payload in plan & projection.deferred_payloads
        if not _submit_payload_is_materialized(
            payload, getattr(item, payload.value, None))
    ]
    if missing:
        raise PlatformError(ui(
            "Could not hydrate required work item payloads: "
            + ", ".join(sorted(missing)),
            "无法物化 work item 必需附件: " + ", ".join(sorted(missing)),
        ))


def load_submit_context(
    store: WorkItemStore, issue_id: str,
) -> tuple[WorkItem, TaskKind, TaskPhase]:
    """Read one control snapshot, then hydrate only this submit path's evidence."""
    projection = store.observe_work_item_control(issue_id)
    control = projection.work_item
    kind = _kind(
        control.kind.value if hasattr(control.kind, "value") else control.kind)
    declared = _phase(
        control.phase.value if hasattr(control.phase, "value") else control.phase)
    phase = _resolve_phase(control, declared)
    plan = submit_hydration_plan(kind, phase)
    item = store.hydrate_work_item_evidence(projection, plan)
    _require_submit_payloads_materialized(projection, plan, item)
    return item, kind, phase


class SubmitResult:
    """submit 成功结果；phase 是本次提交阶段，next_phase 是推进后的阶段。"""

    def __init__(
        self,
        kind: TaskKind,
        phase: TaskPhase,
        deliverable_key: str,
        advanced_to: WorkItemStatus,
        next_phase: Optional[TaskPhase] = None,
        message: Optional[str] = None,
        deliverable_keys: Optional[tuple[str, ...]] = None,
    ):
        self.kind = kind
        self.phase = phase
        self.deliverable_key = deliverable_key
        self.advanced_to = advanced_to
        self.next_phase = next_phase
        self.message = message
        self.deliverable_keys = deliverable_keys or (deliverable_key,)


def report_worker_blocker(store: WorkItemStore, issue_id: str, report_file: str, *, runtime=None) -> dict:
    """Persist a typed prerequisite failure; never interpret Agent final prose."""
    from ..core.taskmeta import DECISION_REQUIRED_SCHEMA, develop_node_id, review_context_binding
    report = _parse_structured(report_file)
    if isinstance(report, dict) and report.get("schema") == "omac.amendment-scope-gap/v1":
        from .amendment_scope_gap import report_scope_gap
        return report_scope_gap(store, runtime, issue_id, report)
    if isinstance(report, dict) and report.get("schema") in {"omac.worker-blocker/v2", "omac.worker-blocker/v3"}:
        from .worker_blocker import report_decision
        return report_decision(store, runtime, issue_id, report)
    fields = {"schema", "reason_code", "upstream_issue_id", "operation", "exit_code"}
    if (
        not isinstance(report, dict) or set(report) != fields
        or report.get("schema") != "omac.worker-blocker/v1"
        or report.get("reason_code") != "upstream-unreadable"
        or report.get("operation") not in {"work-show", "work-read"}
        or type(report.get("exit_code")) is not int or report["exit_code"] != 5
        or not isinstance(report.get("upstream_issue_id"), str)
        or not report["upstream_issue_id"].strip()
        or len(report["upstream_issue_id"].encode("utf-8")) > 256
    ):
        raise ValidationError(
            "Invalid worker blocker: use omac.worker-blocker/v1 with reason_code "
            "upstream-unreadable, upstream_issue_id, operation work-show/work-read, "
            "and exit_code 5; run omac work block --help")
    item = store.get_work_item(issue_id)
    if item.kind != TaskKind.DEVELOP or item.phase != TaskPhase.AUTHORING or item.status == WorkItemStatus.DONE:
        raise ValidationError("Worker blockers require active develop authoring; run omac work show " + issue_id)
    decision = {
        "schema": DECISION_REQUIRED_SCHEMA,
        "reason_code": "worker-precondition-blocked",
        "kind": item.kind.value, "phase": TaskPhase.AUTHORING.value,
        "gate": "worker", "resume_issue_id": item.id,
        "blocker": report, "review_context_binding": review_context_binding(item),
        "next_action": "Repair the upstream read, then run omac node retry <manifest> " + develop_node_id(item.dag_key),
    }
    if item.decision_required not in (None, {}, decision):
        raise NeedsDecision("An existing decision must be resolved first", report=item.decision_required)
    # Decision first: an interrupted status write still prevents redispatch.
    apply(block_with_decision(item.id, decision), Ports(store=store))
    return {"ok": False, "exit_code": 20, "terminal": True,
            "decision_required": decision, "next_action": "stop"}


@dataclass(frozen=True)
class _SubmitArgs:
    """Everything `omac work submit` hands to one kind×phase handler."""
    code_host: CodeHost | None
    plan_file: Optional[str]
    project_rules_file: Optional[str]
    acceptance_file: Optional[str]
    manifest_file: Optional[str]
    amendment_file: Optional[str]
    pr_url: Optional[str]
    verification_file: Optional[str]
    verdict: Optional[str]
    report_file: Optional[str]
    acceptance_results_file: Optional[str]
    pool: Set[str]
    base_manifest: Optional[Any]


def _advance_authoring_to_review(store: WorkItemStore, issue_id: str, **metadata: Any) -> None:
    apply(advance_to_review(issue_id, metadata), Ports(store=store))


def _authoring_done_message() -> str:
    return ui(
        "Authoring is complete. Do not submit a verdict or follow the reviewer protocol; "
        "wait for the OMAC loop to assign a reviewer or for human confirmation.",
        "产出阶段已结束；不要提交 verdict，不要执行 reviewer 协议。等待 omac loop 转派 reviewer 或人工确认。")


def _worker_control_moved(current: Any, reference: Any) -> bool:
    return (current.phase != reference.phase or current.worker_handoff != reference.worker_handoff
            or current.contract_ref != reference.contract_ref
            or current.review_generation != reference.review_generation)


def _refuse_unmoved_head(current, pr_head_sha: Optional[str]) -> None:
    """Refuse, with the reason, a resubmission the Loop could only count as "no delivery" (and charge to the budget)."""
    intent = current.worker_handoff
    if intent is None or not pr_head_sha or head_proves_new_delivery(intent, pr_head_sha):
        return
    raise ValidationError(ui(
        f"PR head {pr_head_sha[:12]} is the head this rework was asked to change "
        f"(baseline {str(intent.baseline_pr_head_sha)[:12]}); submitting it again cannot count as a delivery. "
        "Push a new commit to the PR branch (for a merge conflict or CI failure: rebase onto the base branch and push) "
        "and submit again. If no code change is possible, run `omac work block` and say why.",
        f"PR head {pr_head_sha[:12]} 正是本轮返工要求改动的 head（基线 {str(intent.baseline_pr_head_sha)[:12]}），"
        "再次提交不会被计为交付。请向 PR 分支推送新提交（合并冲突或 CI 失败时：rebase 到 base 分支后推送）再提交；"
        "若确实无法改动代码，请执行 `omac work block` 并说明原因。"))


def _submit_develop(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    with store.worker_control_lock(issue_id):
        current = store.observe_work_item_control(issue_id).work_item
        if current.decision_required:
            raise NeedsDecision('Resolve the current Worker decision before submitting', report=current.decision_required)
        if _worker_control_moved(current, item):
            raise ValidationError('Worker control changed; re-read work show before submitting')
        verification, readiness = _validate_develop_authoring(
            a.code_host, a.pr_url, a.verification_file, item)
        verification_source = _read_text(a.verification_file)
        pr_head_sha = readiness.head_sha
        _refuse_unmoved_head(current, pr_head_sha)
        artifacts = {"pr_url": a.pr_url, "head_sha": pr_head_sha}
        fresh = store.observe_work_item_control(issue_id).work_item
        if fresh.decision_required:
            raise NeedsDecision('Resolve the current Worker decision before submitting', report=fresh.decision_required)
        if _worker_control_moved(fresh, current):
            raise ValidationError('Worker control changed during verification; re-read work show')
        apply(finish_with_delivery(issue_id, {
            'artifacts': artifacts,
            'verification': verification,
            'verification_source': verification_source,
        }), Ports(store=store))
        return SubmitResult(kind, phase, "verification", WorkItemStatus.DONE)


def _review_ledger_metadata(item, kind: TaskKind, report: Any, verdict: Optional[str]) -> Dict[str, Any]:
    """Advance the convergence ledger for a protocol-bound review; empty for legacy items."""
    if not getattr(item, "review_obligations", None):
        return {}
    resolution = resolve_convergence(
        item, for_next_cycle=True, kind=kind.value,
        node_id=getattr(item, "dag_key", None))
    resolution.raise_if_invalid(ValidationError, item.id)
    if resolution.state is ResolutionState.NEEDS_DECISION:
        raise NeedsDecision(ui(
            f"Review history cannot be verified: {resolution.reason}. "
            f"Re-split the task with `{resolution.decision['next_action']}`; do not "
            "retry or rewrite legacy facts.",
            f"无法验证历史 review facts：{resolution.reason}。请用 "
            f"`{resolution.decision['next_action']}` 重新拆分任务；不要重试或改写 "
            "legacy facts。",
        ), report=resolution.decision)
    ledger = advance_review_ledger(
        current_review_ledger(item),
        report,
        verdict=verdict,
        subject_digest=item.review_subject_digest or "unknown",
        round_index=max(1, item.bounces.review + 1),
    )
    return {
        "review_ledger": ledger,
        "review_ledger_source": yaml.safe_dump(ledger, allow_unicode=True, sort_keys=False),
        "review_ledger_generation": getattr(item, "review_generation", None) or "",
    }


def _record_rejected_review_submit(store, issue_id, item, verdict, error) -> MetadataBudgetError:
    """Leave the rejection where the Loop can read it (a comment, not metadata); return the error to raise."""
    try:
        apply([AddComment(issue_id, format_submit_rejection(SubmitRejection(
            failure_class=FAILURE_CLASS_METADATA_BUDGET, phase=TaskPhase.REVIEW.value,
            subject_digest=item.review_subject_digest or "", verdict=verdict or "",
            detail=str(error))))], Ports(store=store))
        recorded = True
    except OmacError:
        recorded = False
    return MetadataBudgetError(ui(
        f"{error}\nThe review was NOT stored. "
        + ("OMAC recorded the rejection on the issue; the Loop will block the stage with "
           "`platform-metadata-budget` and print the recovery command. " if recorded else
           "Recording the rejection also failed. ")
        + "Stop now: do not retry the submit or write anything else to the platform.",
        f"{error}\n评审结果未保存。"
        + ("OMAC 已把拒绝原因记录在 issue 上,Loop 会以 `platform-metadata-budget` 阻塞该阶段并给出恢复命令。"
           if recorded else "记录拒绝原因也失败了。")
        + "请立即停止：不要重试 submit,也不要再写平台。"))


def _submit_review(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    report = _validate_review(kind, a.verdict, a.report_file, item)
    metadata = _review_ledger_metadata(item, kind, report, a.verdict)
    try:
        apply([
            UpdateMetadata(issue_id, {
                'review_comment': "",
                'machine_feedback': {},
                'review_report': report,
                'review_report_source': _read_text(a.report_file),
                'review_verdict': a.verdict,
                'phase': TaskPhase.REVIEW,
                **metadata,
            }),
        ], Ports(store=store))
    except MetadataBudgetError as exc:
        raise _record_rejected_review_submit(store, issue_id, item, a.verdict, exc) from exc
    # 状态保持 IN_REVIEW,由 loop / plan 流水线收割判定 done / blocked。
    return SubmitResult(
        kind, phase, "review_report", WorkItemStatus.IN_REVIEW,
        message=ui(
            "Review submission is complete. Stop now. Do not add an issue comment, "
            "change status, reassign, rerun, or perform any other platform write; "
            "the OMAC loop will route the verdict.",
            "评审提交已完成，请立即停止。不要再添加 issue comment、修改状态、"
            "重新分配、rerun 或执行任何平台写入；由 OMAC loop 收割并路由 verdict。",
        ),
    )


def _submit_final_acceptance(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    _validate_final_acceptance_authoring(a.acceptance_results_file, item)
    apply(finish_with_delivery(issue_id, {'deliverable': _read_text(a.acceptance_results_file)}),
          Ports(store=store))
    return SubmitResult(kind, phase, "acceptance_results", WorkItemStatus.DONE)


def _submit_plan(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    content, project_rules = _validate_plan_authoring(a.plan_file, a.project_rules_file)
    _advance_authoring_to_review(
        store, issue_id, deliverable=content, project_rules=project_rules)
    return SubmitResult(
        kind, phase, "plan", WorkItemStatus.IN_REVIEW,
        next_phase=TaskPhase.REVIEW,
        message=_authoring_done_message(),
        deliverable_keys=("plan", "project_rules"),
    )


def _submit_acceptance(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    content = _validate_acceptance_authoring(a.acceptance_file)
    _advance_authoring_to_review(store, issue_id, deliverable=content)
    return SubmitResult(
        kind, phase, "acceptance", WorkItemStatus.IN_REVIEW,
        next_phase=TaskPhase.REVIEW, message=_authoring_done_message())


def _incremental_base_manifest(item) -> Any:
    """The manifest an incremental decomposition extends: the issue's own contract carries it (None for a first decomposition)."""
    contract = item.contract if isinstance(item.contract, dict) else {}
    base = contract.get("manifest")
    if contract.get("mode") != "incremental" or not isinstance(base, dict):
        return None
    return loads_manifest(yaml.safe_dump(base, sort_keys=False, allow_unicode=True))


def _submit_decompose(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    content = _validate_decompose_authoring(
        a.manifest_file, a.pool, base_manifest=a.base_manifest or _incremental_base_manifest(item))
    _advance_authoring_to_review(store, issue_id, deliverable=content)
    return SubmitResult(
        kind, phase, "manifest", WorkItemStatus.IN_REVIEW,
        next_phase=TaskPhase.REVIEW, message=_authoring_done_message())


def _submit_amendment(store, issue_id, item, kind, phase, a: _SubmitArgs) -> SubmitResult:
    with store.worker_control_lock(issue_id):
        current = store.get_work_item(issue_id)
        if current.decision_required:
            raise NeedsDecision("Resolve the terminal amendment decision before submitting", report=current.decision_required)
        if (current.kind != kind or current.phase != item.phase
                or current.worker != item.worker or current.review_generation != item.review_generation
                or current.contract_ref != item.contract_ref):
            raise ValidationError("Amendment control changed before submission; read work show again")
        content = _validate_amendment_authoring(a.amendment_file)
        fresh = store.get_work_item(issue_id)
        if fresh != current:
            raise ValidationError("Amendment control changed during submission; read work show again")
        _advance_authoring_to_review(store, issue_id, deliverable=content)
    return SubmitResult(
        kind, phase, "amendment", WorkItemStatus.IN_REVIEW,
        next_phase=TaskPhase.REVIEW,
        message=ui(
            "Amendment authoring is complete. Wait for the independent Reviewer; "
            "human confirmation happens only after Reviewer pass.",
            "amendment 产出已完成；等待独立 Reviewer，只有 Reviewer pass 后才进入人工确认。"),
    )


_AUTHORING_SUBMITTERS = {
    TaskKind.DEVELOP: _submit_develop,
    TaskKind.FINAL_ACCEPTANCE: _submit_final_acceptance,
    TaskKind.PLAN: _submit_plan,
    TaskKind.ACCEPTANCE: _submit_acceptance,
    TaskKind.DECOMPOSE: _submit_decompose,
    TaskKind.AMENDMENT: _submit_amendment,
}


def submit(
    store: WorkItemStore,
    issue_id: str,
    *,
    code_host: CodeHost | None = None,
    plan_file: Optional[str] = None,
    project_rules_file: Optional[str] = None,
    acceptance_file: Optional[str] = None,
    manifest_file: Optional[str] = None,
    amendment_file: Optional[str] = None,
    pr_url: Optional[str] = None,
    verification_file: Optional[str] = None,
    verdict: Optional[str] = None,
    report_file: Optional[str] = None,
    acceptance_results_file: Optional[str] = None,
    agent_pool: Optional[Set[str]] = None,
    base_manifest: Optional[Any] = None,
    read_errors_as_validation: bool = False,
) -> SubmitResult:
    """work submit 的核心入口。

    按 kind×phase 校验参数 → 左移证据校验 → 原子写 metadata + 阶段推进。
    任何校验失败统一 raise ValidationError(调用方转 exit 5),不做任何
    metadata 写入(原子性)。

    base_manifest: decompose 增量模式时既有 manifest 基线。提供时,decompose 用
    lint_increment(含对既有+增量全集的依赖引用校验)替代 standalone lint。
    """

    try:
        item, kind, phase = load_submit_context(store, issue_id)
    except (PlatformError, AuthError) as exc:
        if not read_errors_as_validation:
            raise
        raise ValidationError(ui(
            f"Could not read work item '{issue_id}': {exc}",
            f"无法读取 work item '{issue_id}' —— {exc}")) from exc

    args = _SubmitArgs(
        code_host=code_host, plan_file=plan_file, project_rules_file=project_rules_file,
        acceptance_file=acceptance_file, manifest_file=manifest_file,
        amendment_file=amendment_file, pr_url=pr_url, verification_file=verification_file,
        verdict=verdict, report_file=report_file,
        acceptance_results_file=acceptance_results_file,
        pool=set(agent_pool) if agent_pool is not None else set(),
        base_manifest=base_manifest,
    )
    validate_params(kind, phase, {
        "plan_file": plan_file,
        "project_rules_file": project_rules_file,
        "acceptance_file": acceptance_file,
        "manifest_file": manifest_file,
        "amendment_file": amendment_file,
        "pr_url": pr_url,
        "verification_file": verification_file,
        "verdict": verdict,
        "report_file": report_file,
        "acceptance_results_file": acceptance_results_file,
    })

    handler = (
        _submit_review if phase == TaskPhase.REVIEW
        else _AUTHORING_SUBMITTERS.get(kind) if phase == TaskPhase.AUTHORING else None)
    if handler is None:
        raise ValidationError(ui(
            f"Unsupported delivery combination: {kind.value} × {phase.value}",
            f"未支持的交付组合: {kind.value} × {phase.value}"))
    return handler(store, issue_id, item, kind, phase, args)


# ==================== Human-first 派发 issue body ====================


# 任务类型 → 角色 / 角色说明文本(同源 guide;模板只引用 guide 不复制其内容)
KIND_ROLE = {
    TaskKind.PLAN: "planner",
    TaskKind.ACCEPTANCE: "planner",
    TaskKind.DECOMPOSE: "orchestrator",
    TaskKind.AMENDMENT: "orchestrator",
    TaskKind.DEVELOP: "worker",
    TaskKind.FINAL_ACCEPTANCE: "acceptor",
}

KIND_GUIDE = {
    # 各 issue 类型指向对应的角色 guide topic;模板与 guide 同源、不重复
    TaskKind.PLAN: "role planner",
    TaskKind.ACCEPTANCE: "role planner",
    TaskKind.DECOMPOSE: "role orchestrator",
    TaskKind.AMENDMENT: "role orchestrator",
    TaskKind.DEVELOP: "role worker",
    TaskKind.FINAL_ACCEPTANCE: "role acceptor",
}

KIND_LABEL = {
    TaskKind.PLAN: "plan",
    TaskKind.ACCEPTANCE: "acceptance",
    TaskKind.DECOMPOSE: "decompose",
    TaskKind.AMENDMENT: "amendment",
    TaskKind.DEVELOP: "develop",
    TaskKind.FINAL_ACCEPTANCE: "final-acceptance",
}

KIND_HUMAN_LABEL = {
    TaskKind.PLAN: "设计方案",
    TaskKind.ACCEPTANCE: "验收定义",
    TaskKind.DECOMPOSE: "任务拆解",
    TaskKind.AMENDMENT: "运行中 DAG 修订",
    TaskKind.DEVELOP: "开发实现",
    TaskKind.FINAL_ACCEPTANCE: "最终验收",
}

ROLE_HUMAN_LABEL = {
    "planner": "方案规划者",
    "orchestrator": "任务编排者",
    "worker": "开发执行者",
    "reviewer": "独立评审者",
    "acceptor": "最终验收者",
}

KIND_HUMAN_LABEL_EN = {
    TaskKind.PLAN: "Design",
    TaskKind.ACCEPTANCE: "Acceptance definition",
    TaskKind.DECOMPOSE: "Task decomposition",
    TaskKind.AMENDMENT: "Running DAG amendment",
    TaskKind.DEVELOP: "Implementation",
    TaskKind.FINAL_ACCEPTANCE: "Final acceptance",
}

ROLE_HUMAN_LABEL_EN = {
    "planner": "Planner",
    "orchestrator": "Orchestrator",
    "worker": "Implementer",
    "reviewer": "Independent reviewer",
    "acceptor": "Final acceptor",
}


def _contract_summary(contract, key, fallback):
    """从 contract 取字段摘要,缺失 gives 占位(人可读)。"""
    if contract is None:
        return fallback
    value = contract.get(key) if isinstance(contract, Mapping) else getattr(contract, key, None)
    if isinstance(value, list):
        return value if value else fallback
    return value if value not in (None, "") else fallback


def _command_env_prefix(engine_env: Optional[Dict[str, str]] = None) -> str:
    if not engine_env:
        return ""
    parts = []
    for key in ("OMAC_ENGINE", "OMAC_WORKSPACE_ID", "OMAC_PROJECT_ID"):
        value = engine_env.get(key)
        if value:
            parts.append(f"{key}={value}")
    return (" ".join(parts) + " ") if parts else ""


def normalize_source_refs(
    source_refs=None,
    *,
    labels: Optional[List[str]] = None,
    engine_env: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """把上游 issue 引用规整成稳定小对象;只存引用,不存上游正文。"""
    refs: List[Dict[str, Any]] = []
    for idx, raw in enumerate(source_refs or []):
        if isinstance(raw, dict):
            issue_id = str(raw.get("issue_id") or raw.get("id") or raw.get("ref") or "").strip()
            if not issue_id:
                continue
            ref: Dict[str, Any] = {"issue_id": issue_id}
            for key in (
                "label", "kind", "url", "content_sha256", "delivery_key",
                "issue_key", "relation", "report_sha256", "docs_sha256",
                "source_changed_from_sha256", "source_sha256", "previous_delivery_sha256",
            ):
                value = raw.get(key)
                if value:
                    ref[key] = str(value)
            if raw.get("content_externalized") is True:
                ref["content_externalized"] = True
            content_bytes = raw.get("content_bytes")
            if isinstance(content_bytes, int) and content_bytes >= 0:
                ref["content_bytes"] = content_bytes
            refs.append(ref)
        else:
            issue_id = str(raw).strip()
            if issue_id:
                ref = {"issue_id": issue_id}
                if labels and idx < len(labels):
                    ref["label"] = labels[idx]
                refs.append(ref)
    for ref in refs:
        if "url" not in ref and engine_env:
            if engine_env.get("OMAC_ENGINE") == "multica" and engine_env.get("OMAC_WORKSPACE_SLUG"):
                ref["url"] = f"mention://issue/{ref['issue_id']}"
    return refs


def _source_ref_label(ref: Dict[str, str]) -> str:
    return ref.get("label") or ref.get("kind") or "source"


def _source_ref_link(ref: Dict[str, str]) -> str:
    issue_id = ref["issue_id"]
    if ref.get("url"):
        return f"[{issue_id}]({ref['url']})"
    if issue_id.startswith("#"):
        return f"`{issue_id}`"
    if issue_id.isdigit():
        return f"`#{issue_id}`"
    return f"`{issue_id}`"


def render_source_refs_section(
    source_refs=None,
    *,
    engine_env: Optional[Dict[str, str]] = None,
    include_commands: bool = True,
    language: str = CN,
) -> str:
    """渲染上游 issue 链接;Agent 视图可附带可复制的 work show 命令。"""
    refs = normalize_source_refs(source_refs, engine_env=engine_env)
    if not refs:
        return ""
    env_prefix = _command_env_prefix(engine_env)
    lines = [
        f"## {t('work.source.title', language=language)}",
        t("work.source.body", language=language),
    ]
    for ref in refs:
        label = _source_ref_label(ref)
        issue_id = ref["issue_id"]
        link = _source_ref_link(ref)
        prefix = f"- {label}: " if label != "source" else "- "
        lines.append(f"{prefix}{link}")
        if include_commands:
            lines.append(
                f"```bash\n{env_prefix}omac work show {issue_id} --output json\n```"
            )
    return "\n".join(lines)


def _issue_bootstrap(kind: TaskKind, issue_id: str, env_prefix: str, language: str) -> str:
    if kind == TaskKind.DEVELOP:
        bootstrap = ui(
            "> **OMAC-controlled run. Your first action must be exactly:**\n\n",
            "> **OMAC 控制的执行。第一动作必须严格执行：**\n\n",
            language=language,
        ) + f"```bash\n{env_prefix}omac work show {issue_id} --output json\n```\n\n" + (
            f"> {_command_terminal_protocol(language)}\n\n"
        ) + ui(
            "> Until that exact `omac work show` command exits with code 0 and returns parseable JSON, do not run any other Issue query (including `multica issue get`, `multica issue comment list`, or metadata queries) and do not analyze the task content. After work show succeeds, use read-only Issue queries only when required by the returned context. All `multica issue` write operations that create, modify, or delete Issue state are forbidden. This is a semantic boundary, not an exhaustive command list; forbidden examples include `multica issue status`, `multica issue assign`, `multica issue comment`, `multica issue metadata`, `multica issue rerun`, `multica issue cancel-task`, `multica issue update`, `multica issue create`, `multica issue label`, `multica issue property`, `multica issue reorder`, and `multica issue subscriber`. The exact `omac work show` command shown above and the exact `omac work submit` command returned by work show are the only OMAC control commands allowed. Existing manual attachments or verification without `delivery_identity` are unsealed and must also be sealed through that submit command.",
            "> 在上方精确的 `omac work show` 命令以退出码 0 成功返回可解析 JSON 前，不得执行任何其他 Issue 查询（包括 `multica issue get`、`multica issue comment list` 或 metadata 查询），也不得开始分析任务内容。work show 成功后，只能在返回上下文确有需要时使用只读 Issue 查询。禁止任何会创建、修改或删除 Issue 状态的 `multica issue` 写操作。这是语义边界，不是穷举命令清单；禁止示例包括 `multica issue status`、`multica issue assign`、`multica issue comment`、`multica issue metadata`、`multica issue rerun`、`multica issue cancel-task`、`multica issue update`、`multica issue create`、`multica issue label`、`multica issue property`、`multica issue reorder` 和 `multica issue subscriber`。只允许使用上方给出的精确 `omac work show` 命令，以及 work show 返回的精确 `omac work submit` 命令作为 OMAC 控制命令；已有手工附件或 verification 但缺少 `delivery_identity` 时也必须通过该 submit 命令封存。",
            language=language,
        )
    else:
        bootstrap = ui(
            "> **Agent entry:** Read the authoritative JSON context for this task first.\n\n",
            "> **Agent 入口:** 先读取当前任务的权威 JSON 上下文。\n\n",
            language=language,
        ) + f"```bash\n{env_prefix}omac work show {issue_id} --output json\n```"
    return bootstrap


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def _bullet_section(heading: str, values: Any, fmt: str = "- {}") -> str:
    """`## heading` plus one bullet per value; empty string when the contract has no values."""
    if not values:
        return ""
    return f"## {heading}\n" + "\n".join(fmt.format(v) for v in _as_list(values))


def _task_summary(node, contract, kind: TaskKind, role: str, title: str, issue_id: str,
                  language: str) -> str:
    label = KIND_LABEL.get(kind, kind.value)
    kind_names = KIND_HUMAN_LABEL_EN if language == EN else KIND_HUMAN_LABEL
    role_names = ROLE_HUMAN_LABEL_EN if language == EN else ROLE_HUMAN_LABEL
    summary_lines = [
        ui(
            f"- Type: {kind_names.get(kind, label)} (`{label}`)",
            f"- 类型: {kind_names.get(kind, label)}（`{label}`）",
            language=language,
        ),
        ui(
            f"- Execution role: {role_names.get(role, role)} (`{role}`)",
            f"- 执行角色: {role_names.get(role, role)}（`{role}`）",
            language=language,
        ),
    ]
    objective = _contract_summary(contract, "objective", None)
    if objective:
        summary_lines.append(ui(
            f"- Objective: {objective}", f"- 目标: {objective}", language=language))
    source_of_truth = _contract_summary(contract, "source_of_truth", None)
    if source_of_truth:
        summary_lines.extend(ui(
            f"- Source of truth: `{value}`", f"- 依据: `{value}`", language=language)
            for value in _as_list(source_of_truth))
    return f"# {title}\n\n## {ui('Task summary', '任务摘要', language=language)}\n" + "\n".join(summary_lines)


_BOUNDARY_ZH = {
    "transitional-upstream": (
        "consumes 处于过渡期未声明状态：只允许传递上游输入；非上游和下游"
        "产物仍不属于当前 contract。"),
    "none": "不允许任何外部输入。",
    "allowlist": (
        "只允许 consumes 明确声明的外部输入；非上游或下游节点产物不属于"
        "当前 contract。"),
    "invalid": "consumes 已声明但不是列表；该 contract 必须先修复。",
}


def _responsibility_boundary_section(contract, language: str) -> str:
    responsibility = responsibility_summary(contract)
    if responsibility is None:
        return ""
    boundary_lines = [ui(
        f"- Evidence mode: `{responsibility['evidence_mode']}`",
        f"- 证据模式: `{responsibility['evidence_mode']}`",
        language=language,
    )]
    input_policy = responsibility["input_policy"]
    boundary_lines.append(ui(
        f"- Input policy: `{input_policy}`",
        f"- 输入策略: `{input_policy}`",
        language=language,
    ))
    for value in responsibility["allowed_inputs"] or []:
        boundary_lines.append(ui(
            f"- Allowed input: `{value['artifact_id']}` from "
            f"`{value['producer']}` (`{value['evidence_mode']}`)",
            f"- 允许输入: `{value['artifact_id']}`，来自 "
            f"`{value['producer']}`（`{value['evidence_mode']}`）",
            language=language,
        ))
    if responsibility["produces"]:
        outputs = ", ".join(
            f"`{artifact_id}`" for artifact_id in responsibility["produces"])
        boundary_lines.append(ui(
            f"- Produces: {outputs}", f"- 产物: {outputs}",
            language=language,
        ))
    boundary_lines.append(ui(
        f"- Boundary: {responsibility['boundary_rule']}",
        f"- 边界: {_BOUNDARY_ZH[input_policy]}",
        language=language,
    ))
    return (
        f"## {ui('Responsibility boundary', '责任边界', language=language)}\n"
        + "\n".join(boundary_lines)
    )


def _delivery_constraints_section(contract, kind: TaskKind, issue_key, language: str) -> str:
    constraints = []
    pr_base = _contract_summary(contract, "pr_base", None)
    if pr_base:
        constraints.append(ui(
            f"- PR base: `{pr_base}`", f"- PR 基线: `{pr_base}`", language=language))
    coverage_gate = _contract_summary(contract, "coverage_gate", None)
    if kind == TaskKind.DEVELOP and coverage_gate is not None:
        constraints.append(ui(
            f"- Changed-branch coverage: `≥ {coverage_gate}%`",
            f"- 改动分支覆盖率: `≥ {coverage_gate}%`",
            language=language,
        ))
    if kind == TaskKind.DEVELOP and issue_key:
        constraints.append(ui(
            f"- PR link key: `{issue_key}`", f"- PR 关联标识: `{issue_key}`",
            language=language))
    if not constraints:
        return ""
    return f"## {ui('Delivery constraints', '交付约束', language=language)}\n" + "\n".join(constraints)


def render_issue_body(node, contract, kind, issue_id, source_refs=None, engine_env=None,
                      issue_key=None, language: str = CN,
                      phase: TaskPhase = TaskPhase.AUTHORING):
    """渲染 Human-first issue body,顶部仅保留一个 Agent JSON 入口。"""
    role = "reviewer" if phase == TaskPhase.REVIEW else KIND_ROLE.get(kind, "worker")
    title = getattr(node, "title", None) or getattr(node, "id", issue_id)
    summary = lambda key: _contract_summary(contract, key, None)  # noqa: E731

    description = (getattr(node, "description", "") or "").strip()
    detail = f"## {ui('Task details', '任务详情', language=language)}\n{description}" if description else ""
    origin = render_source_refs_section(
        source_refs, engine_env=engine_env, include_commands=False,
        language=language)

    note = (getattr(node, "retry_note", None) or "").strip() if phase == TaskPhase.AUTHORING else ""
    operator_note = f"## {ui('Operator note for this retry', '本次重试的操作员说明', language=language)}\n{note}" if note else ""

    return "\n\n".join(
        p for p in [
            _issue_bootstrap(kind, issue_id, _command_env_prefix(engine_env), language),
            _task_summary(node, contract, kind, role, title, issue_id, language),
            _bullet_section(ui('Completion criteria', '完成标准', language=language), summary("acceptance")),
            detail,
            operator_note,
            _bullet_section(ui('Non-goals', '非目标', language=language), summary("non_goals")),
            _bullet_section(ui('Primary code ownership', '主要代码归属范围', language=language),
                            summary("scope_paths"), "- `{}`"),
            _responsibility_boundary_section(contract, language),
            _delivery_constraints_section(contract, kind, issue_key, language),
            _bullet_section(ui('Target repositories', '目标仓库', language=language),
                            summary("repo_urls"), "- `{}`"),
            origin,
        ] if p)


def render_review_rollout_comment(node, contract, verdict: Optional[str], report=None,
                                  item_id=None, kind: TaskKind = TaskKind.DEVELOP):
    """review 转派评论模板(docs/design/README.md §7.4 阶段交接)。

    包含:阶段变更说明 + 评审对象定位。三种语境:
      - verdict=None:产出者交付完毕,转派 reviewer 接手(进入 review);
      - pass / pass-with-nits:reviewer 给出通过结论(含 nits);
      - reject:转回产出者返工,附 review_goals + blockers + nits,让其朝目标修。
    report 缺省视为空结构;item_id 用于定位评审对象(缺省用节点 id)。
    kind 决定 submit 模板:develop→--pr-url;plan/acceptance/decompose→--plan-file 等
    (与 work show 同源,不写死,避免给产出者发错重交命令)。
    """
    report = report or {}
    reviewer = getattr(node, "reviewer", "reviewer")
    location = item_id if item_id is not None else getattr(node, "id", "issue")
    review_submit = submit_template_for(kind, TaskPhase.REVIEW, location)
    author_submit = submit_template_for(kind, TaskPhase.AUTHORING, location)

    def _bul(label, items):
        if not items:
            return ""
        return label + "\n" + "\n".join(f"  - {x}" for x in items)

    if verdict is None:
        heading = "阶段变更:产出者交付完毕,转派 reviewer 进入 review"
        body = (
            f"评审对象(本 issue={location}):交付物 / contract / 复跑清单(如有) "
            f"(reviewer={reviewer})。先 omac work show {location} --output json 取权威上下文,\n"
            f"独立复跑后 {review_submit}"
        )
        return f"## {heading}\n{body}"

    if verdict in ("pass", "pass-with-nits"):
        heading = f"verdict={verdict}: reviewer 评审通过"
        body_lines = [f"评审对象(issue={location})交付通过(reviewer={reviewer})。"]
        if verdict == "pass-with-nits":
            n = _bul("nits(建议项,不阻塞):", report.get("nits") or [])
            if n:
                body_lines.append(n)
        body_lines.append("由 loop 推进下一步(节点完成 / 后续节点解锁)。")
        return "## {}\n{}".format(heading, "\n".join(body_lines))

    # reject → 回转产出者
    heading = "verdict=reject: 转回产出者返工(朝评审目标修,不只是列出的问题)"
    goals = report.get("review_goals") or ["独立复跑验证 + 验收映射 + 契约遵守"]
    blockers = report.get("blockers") or []
    nits = report.get("nits") or []
    body_lines = [
        f"评审对象(issue={location})未通过(reviewer={reviewer}),回转产出者返工。"
    ]
    body_lines.append(_bul("评审目标(review_goals):", goals))
    if blockers:
        body_lines.append(_bul("阻塞项(blockers):", blockers))
    if nits:
        body_lines.append(_bul("建议项(nits):", nits))
    body_lines.append(f"请按评审目标修完后重新 {author_submit}")
    return "## {}\n{}".format(heading, "\n".join(body_lines))
