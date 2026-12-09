"""omac dag — 确定性 loop 执行。"""
from __future__ import annotations
from typing import Optional

import argparse
import os
import signal
import sys
import threading
from dataclasses import dataclass, field, replace
import time

from .. import exit_codes
from ..output import add_output_flag, hint, print_json, print_table
from ...core.config import (
    CONFIG_DIR, CONFIG_PATH, DEFAULTS,
    load_config, resolve_base_branch, resolve_code_host, resolve_no_submit_runs,
    resolve_node_nits, resolve_hold_live, resolve_reconcile, resolve_retry,
)
from ...core.amendment import ensure_amendment_apply_complete
from ...core.acceptance import load_acceptance_doc_file
from ...core import logsetup
from ..queued_writes import drain_queued_writes
from ...core.graph import node_waves
from ...core.lint import lint
from ...core.manifest import load_manifest, manifest_write_lock
from pathlib import Path
from ...core.gitsync import ensure_config_synced, ensure_on_branch, ensure_state_pushed
from ...engines import engine_from_config
from ...errors import NeedsDecision, ValidationError
from ...i18n import current_language, ui
from ...pipeline.defects import advance as advance_defects, resume_system_amendment
from ...pipeline.loop import tick
from ...pipeline.reconcile_audit import record_successful_tick, should_full_scan
from ...pipeline.review import run_review
from ...pipeline.acceptance import (
    acceptance_doc_path, run_acceptance_loop,
)
from ...pipeline.followups import collect_followups
from ...pipeline.report import (
    build_manifest_status_report, build_status_report, pending_decisions, render_table,
)

log = logsetup.get_logger(__name__)

NAME = "dag"
SUMMARY = "manifest DAG 的检查、摘要、运行与受控修订"
DESCRIPTION = """manifest DAG 的检查、摘要与确定性执行。

子命令:
  check    对现成 manifest 运行 lint 机器门;配置 reviewers 且未 --no-review 时,
           追加 manifest review 阶段。exit 0 通过 / 5 lint 失败 / 20 review 拒绝。
  show     查看 manifest 摘要:meta、节点统计、按 wave/依赖的拓扑、契约覆盖率;
           支持 --output json。
  run      前台循环直到收敛或需决策。exit 0 = 全部节点 done 且总控验收 pass;
           exit 20 = 无法继续推进,stdout 输出结构化报告(失败节点、证据摘要、
           受阻下游、可执行的下一步动作命令)。
           循环幂等:任意中断后重跑即续跑,done 节点复用。
           节点生命周期:todo → in_progress → ci_check* → in_review → merging* → done
           (* 由 config 的 ci/merge 决定;三类回退一律转回 worker,各有界 ≤3 次)
  status   随时查看快照(reconcile + 各节点状态),不推进;正常退出 0，
           平台/网络错误退出 2，认证错误退出 3
  snapshot 只读取 manifest 生成状态快照;不创建 Engine、不 reconcile、不写文件
  decisions 只读列出 DAG 在等的决策(blocked/failed 节点、被挂起的节点),每条带 decision_key 与可复制命令;
           `run --wait-decisions` 按同一 decision_key 去重发 decision_pending 事件
  followups 只读聚合各已合并节点 pass-with-nits 的建议项(`<节点>#<序号>`);收尾节点的评审要求逐条处置(fix/defer/drop)
  tick     单轮推进后立即退出:exit 0 收敛 / 10 推进中 / 20 需决策(调试用)
  amend    对已运行 DAG 发起 Orchestrator→Reviewer→Human 的受控 amendment；
           Reviewer pass 后停在人工确认。accept 原子写 manifest，并用逐节点
           apply ledger 对跨 Store side effect 做 restart-safe 补偿；它不是跨系统事务。

有界运行:--max-rounds N / --max-minutes N(给不想长阻塞的 agent 调用者分段跑)
等待决策:--wait-decisions 在没有进行中节点且有待决策项时放开写锁等人处理(`node retry|release` 等),
决策后自动续跑;收敛 exit 0,到 --max-minutes 仍未收敛 exit 10(不再 exit 20)。
进度事件(走 stderr,不污染 stdout 数据线):默认人类文本,--json-logs /
--log-format json 出 JSON-lines 供上层机器/CI 解析(也可设 OMAC_LOG_FORMAT 环境变量)。
事件清单:dispatch / review_dispatch / verdict / revision(gate:worker|ci|review|guard)
/ node_done / node_failed / human_gate_wait / review_handoff_wait / cascade_blocked / unblock / converged
/ needs_decision。

硬约束:
  - 前台阻塞监督铁律:run 是前台进程,必须在本轮跑到它返回才算"在监督";
    禁止放后台、禁止寄望"未来某轮再看"、禁止在无活跃 run 时声称"持续监督中"。
  - 重试显式:节点不会自动重试,必须经 `omac node retry` 显式决策。
  - 失败隔离:某节点 failed → 其下游自动 blocked,不再派发;不可绕过。
  - reviewer pass 后默认执行 PR merge;merge.command 可覆盖默认 gh pr merge 命令。
  - manifest 唯一口径:全局状态只在 manifest + 平台,不依赖 checkpoint / event log。
"""


def _add_log_flags(parser):
    """允许 dag 子动作尾随日志 flag,同时不覆盖顶层同名 flag。"""
    parser.add_argument(
        "--log-format", choices=("text", "json"), default=argparse.SUPPRESS,
        help="进度事件格式:text 给人看(默认)/ json 给机器/CI 解析")
    parser.add_argument(
        "--json-logs", dest="log_format", action="store_const", const="json",
        default=argparse.SUPPRESS,
        help="--log-format json 的简写:进度事件出 JSON-lines(stderr)")


def _config_path_for_manifest(manifest_path: str) -> str:
    """按 manifest 定位同项目 config,缺省回退 cwd 的 .omac/config.yaml。"""
    abs_path = os.path.abspath(manifest_path)
    parent = os.path.dirname(abs_path)
    if os.path.basename(parent) == ".omac":
        candidate = os.path.join(parent, "config.yaml")
    else:
        candidate = os.path.join(parent, CONFIG_PATH)
    return candidate if os.path.exists(candidate) else CONFIG_PATH


def _load_config_for_manifest(manifest_path: str) -> dict:
    return load_config(_config_path_for_manifest(manifest_path))


def register(parser):
    sub = parser.add_subparsers(dest="action", metavar="<action>", required=True)

    check = sub.add_parser("check", help="lint + review 一份现成 manifest")
    check.add_argument("manifest", help="manifest 文件路径")
    check.add_argument("--no-review", action="store_true", help="跳过 manifest review 阶段(仅 lint)")
    check.add_argument("--engine", help="引擎类型(multica),缺省按 config.yaml / 环境变量 OMAC_ENGINE")
    check.add_argument("--workspace", help="工作空间 id,缺省按 config.yaml / 环境变量 OMAC_WORKSPACE_ID")
    add_output_flag(check)

    list_p = sub.add_parser("list", help="列出目录中的 DAG manifest 及进度")
    list_p.add_argument("--dir", default=CONFIG_DIR, help="manifest 所在目录(缺省 .omac)")
    add_output_flag(list_p)

    show = sub.add_parser("show", help="查看 manifest 摘要")
    show.add_argument("manifest", help="manifest 文件路径")
    add_output_flag(show)

    run_p = sub.add_parser("run", help="前台 loop 直到收敛或 exit 20")
    run_p.add_argument("manifest", help="manifest 文件路径")
    run_p.add_argument("--engine", help="引擎类型覆盖(缺省读 config/env)")
    run_p.add_argument("--workspace", help="workspace 覆盖(缺省读 config/env)")
    run_p.add_argument("--max-parallel", type=int, help="并发上限覆盖")
    run_p.add_argument("--max-rounds", type=int, help="最多跑 N 轮后退出(分段跑)")
    run_p.add_argument("--max-minutes", type=int, help="最多跑 N 分钟后退出(分段跑)")
    run_p.add_argument("--wait-decisions", action="store_true", help=ui(
        "When nothing is running and a decision is pending, release the write lock and wait for it "
        "(exit 0 on convergence, exit 10 at --max-minutes) instead of exiting 20",
        "没有进行中节点且有待决策项时放开写锁等待人处理(收敛 exit 0,到 --max-minutes exit 10),不再 exit 20"))
    add_output_flag(run_p)
    _add_log_flags(run_p)

    status = sub.add_parser(
        "status", help="查看快照,不推进(正常退出 0；平台/认证错误退出 2/3)")
    status.add_argument("manifest", help="manifest 文件路径")
    status.add_argument("--engine", help="引擎类型覆盖(缺省读 config/env)")
    status.add_argument("--workspace", help="workspace 覆盖(缺省读 config/env)")
    add_output_flag(status)
    _add_log_flags(status)

    decisions_p = sub.add_parser("decisions", help=ui(
        "List the decisions the DAG waits for (read-only, manifest only)",
        "列出 DAG 在等的决策(只读,仅读 manifest)"))
    decisions_p.add_argument("manifest", help="manifest 文件路径")
    add_output_flag(decisions_p)

    followups_p = sub.add_parser("followups", help=ui(
        "List the pass-with-nits follow-ups of the merged nodes (read-only)",
        "列出各已合并节点 pass-with-nits 留下的建议项(只读)"))
    followups_p.add_argument("manifest", help="manifest 文件路径")
    followups_p.add_argument("--engine", help="引擎类型覆盖(缺省读 config/env)")
    followups_p.add_argument("--workspace", help="workspace 覆盖(缺省读 config/env)")
    add_output_flag(followups_p)

    snapshot_p = sub.add_parser(
        "snapshot", help="只读 manifest 快照(不调用 Engine、不 reconcile)")
    snapshot_p.add_argument("manifest", help="manifest 文件路径")
    add_output_flag(snapshot_p)

    tick = sub.add_parser("tick", help="单轮推进后退出(exit 0/10/20)")
    tick.add_argument("manifest", help="manifest 文件路径")
    tick.add_argument("--engine", help="引擎类型覆盖(缺省读 config/env)")
    tick.add_argument("--workspace", help="workspace 覆盖(缺省读 config/env)")
    add_output_flag(tick)
    _add_log_flags(tick)

    amend = sub.add_parser(
        "amend", help="受控修订已运行 DAG，不丢失既有运行事实")
    amend_sub = amend.add_subparsers(
        dest="amend_action", metavar="<amend-action>", required=True)
    propose = amend_sub.add_parser(
        "propose", help="派发 Orchestrator 产出 amendment，经 Reviewer 后停在人工确认")
    propose.add_argument("manifest", help="当前运行 manifest 文件路径")
    propose.add_argument("--report-file", required=True, help="触发修订的 Reviewer/blocker 报告")
    propose.add_argument(
        "--docs", action="append", required=True,
        help="权威设计文档文件或目录；可重复，Agent 必须读取每个路径下全部设计文档")
    propose.add_argument(
        "--blocked-node", action="append", default=[],
        help="已确认受影响的节点 ID；可重复")
    propose.add_argument("--orchestrator", help="Orchestrator agent；缺省读 roles.orchestrator")
    propose.add_argument("--reviewer", action="append", help="Reviewer agent；可重复，缺省读 roles.reviewers")
    propose.add_argument("--max-revisions", type=int, help="Orchestrator↔Reviewer 最大修订轮次")
    propose.add_argument("--output-file", help="reviewed amendment 输出文件")
    propose.add_argument("--resume-issue-id", help="恢复已有 amendment issue，不新建")
    propose.add_argument(
        "--restart-authoring",
        action="store_true",
        help="与 --resume-issue-id 同用；当前引擎均失败关闭并提示 --new-attempt",
    )
    propose.add_argument(
        "--new-attempt",
        action="store_true",
        help="为同一 manifest/blocker 创建可审计的新 amendment attempt",
    )
    propose.add_argument(
        "--supersedes-issue-id",
        help="与 --new-attempt 同用：记录被替代的旧 amendment issue",
    )
    propose.add_argument("--engine", help="引擎类型覆盖")
    propose.add_argument("--workspace", help="workspace 覆盖")
    add_output_flag(propose, default="json")

    budget_preview = amend_sub.add_parser("budget-preview", help="Read-only existing recovery budgets and renewal comparison")
    budget_preview.add_argument("manifest")
    budget_preview.add_argument("proposal_file")
    budget_preview.add_argument("--engine")
    budget_preview.add_argument("--workspace")
    add_output_flag(budget_preview, default="json")

    accept = amend_sub.add_parser(
        "accept", help=ui(
            "Accept a Reviewer-approved amendment and apply it to the current manifest",
            "人工确认 Reviewer 已通过的 amendment，并应用到当前 manifest"))
    accept._help_key = "amend-accept"
    accept.add_argument("manifest", help="当前运行 manifest 文件路径")
    accept.add_argument("amendment_file", help="Reviewer 已通过的 amendment YAML")
    accept.add_argument("--reason", default="human approved after Reviewer pass", help="人工确认原因")
    accept.add_argument("--engine", help="引擎类型覆盖")
    accept.add_argument("--workspace", help="workspace 覆盖")
    add_output_flag(accept, default="json")

    accept_nits = amend_sub.add_parser(
        "accept-nits", help=ui(
            "Explicitly accept amendment nits without applying the amendment",
            "显式接受 amendment 建议项，但不应用 amendment"),
        description=ui(
            "Record explicit operator acceptance only; continue with `omac dag amend accept` to apply",
            "只记录 operator 明确接受；继续运行 `omac dag amend accept` 才会应用 amendment"),
    )
    accept_nits._help_key = "amend-accept-nits"
    accept_nits.add_argument("manifest", help="当前运行 manifest 文件路径")
    accept_nits.add_argument("amendment_file", help="Reviewer 返回 pass-with-nits 的 amendment YAML")
    accept_nits.add_argument(
        "--reason", default="human accepted amendment nits",
        help="人工确认原因")
    accept_nits.add_argument("--engine", help="引擎类型覆盖")
    accept_nits.add_argument("--workspace", help="workspace 覆盖")
    add_output_flag(accept_nits, default="json")



def _repo_root_for_config(config_path: str) -> str:
    abs_cfg = os.path.abspath(config_path)
    parent = os.path.dirname(abs_cfg)
    if os.path.basename(parent) == CONFIG_DIR:
        return os.path.dirname(parent)
    return "."


def _assemble_engine(args):
    """config.yaml < OMAC_* env < --engine/--workspace → Engine。

    返回 (engine, engine_config)。报错即教学(§2)。
    """
    config_path = _config_path_for_manifest(args.manifest)
    engine = engine_from_config(
        load_config(config_path),
        engine=getattr(args, "engine", None),
        workspace=getattr(args, "workspace", None),
        project=getattr(args, "project", None),
        engine_extra={"repo_root": _repo_root_for_config(config_path)})

    return engine, engine.store.config


def _default_max_parallel(args) -> int:
    override = getattr(args, "max_parallel", None)
    if override is not None:
        return override
    return _load_config_for_manifest(args.manifest).get("defaults", {}).get(
        "max_parallel", DEFAULTS["max_parallel"])


def check(args) -> int:
    path = args.manifest
    if not os.path.exists(path):
        raise ValidationError(ui(
            f"Manifest file not found: {path}. Check the path or run `omac plan create` first.",
            f"manifest 文件不存在: {path} —— 请确认路径或先 `omac plan create`"))

    manifest = load_manifest(path)
    name = manifest.meta.get("name") or os.path.basename(path)

    engine, _ = _assemble_engine(args)
    pool = set(engine.store.list_members(engine.store.config.workspace_id))
    acceptance = None
    acceptance_file = manifest.meta.get("acceptance_file")
    if acceptance_file:
        if not isinstance(acceptance_file, str) or not acceptance_file.strip():
            errs = ["Manifest meta.acceptance_file must be a non-empty string"]
        else:
            acceptance_path = os.path.join(os.path.dirname(path), acceptance_file)
            try:
                acceptance = load_acceptance_doc_file(acceptance_path)
            except (OSError, ValueError) as exc:
                errs = [f"Could not load acceptance document {acceptance_path}: {exc}"]
            else:
                errs = lint(manifest, pool, acceptance=acceptance)
    else:
        errs = lint(manifest, pool)

    if errs:
        if args.output == "json":
            print_json({"ok": False, "errors": errs})
        else:
            print(ui(
                f"Lint failed ({len(errs)} issues):",
                f"lint 失败({len(errs)} 项):"), flush=True)
            for e in errs:
                print(f"  - {e}")
            hint(ui(
                "Fix the issues, then rerun `omac dag check <file>`.",
                "修订后重跑 `omac dag check <file>` 重新过门"))
        return exit_codes.VALIDATION

    reviewers = (_load_config_for_manifest(path).get("roles") or {}).get("reviewers") or []
    reviewed = False
    if reviewers and not args.no_review:
        reviewer = reviewers[0]
        env_prefix = _work_env_prefix(engine)
        manifest_source = Path(path).read_text(encoding="utf-8")
        run_review(
            engine, engine.store.config.workspace_id,
            title=f"[dag-check] {name}",
            body=lambda issue_id: _review_body(
                manifest, path, issue_id, env_prefix, current_language()),
            reviewer=reviewer,
            deliverable=manifest_source,
            poll=lambda: time.sleep(1),
        )
        reviewed = True

    if args.output == "json":
        print_json({
            "ok": True,
            "lint_errors": 0,
            "review": "pass" if reviewed else "skipped",
        })
    else:
        print(ui(
            f"Lint passed ({len(manifest.nodes)} nodes)",
            f"lint 通过({len(manifest.nodes)} 节点)"))
        if reviewed:
            print(ui(
                f"Review passed (reviewer={reviewers[0]})",
                f"review 通过(reviewer={reviewers[0]})"))
        else:
            hint(ui(
                "No reviewers are configured, or --no-review was used; skipping manifest review.",
                "未配置 reviewers 或已 --no-review,跳过 manifest review 阶段"))
        hint(ui(
            "Next: run `omac dag run`.",
            "下一步:`omac dag run` 开始执行"))
    return exit_codes.OK


def _work_env_prefix(engine) -> str:
    config = engine.store.config
    values = [
        ("OMAC_ENGINE", config.engine_type),
        ("OMAC_WORKSPACE_ID", config.workspace_id),
        ("OMAC_PROJECT_ID", config.project_id),
    ]
    return " ".join(f"{key}={value}" for key, value in values if value)


def _review_body(manifest, path: str, issue_id: str, env_prefix: str,
                 language: str = "cn") -> str:
    """渲染 Human-first manifest review issue，顶部保留 Agent JSON 入口。"""
    node_lines = []
    for key, node in manifest.nodes.items():
        dependencies = ", ".join(node.blocked_by) if node.blocked_by else ui(
            "None", "无", language=language)
        node_lines.append(
            f"- `{key}`: worker=`{node.worker}`, blocked_by={dependencies}"
        )
    return ui(
        "> **Agent entry:** Read the authoritative JSON context for this review first.\n\n"
        f"```bash\n{env_prefix} omac work show {issue_id} --output json\n```\n\n"
        "# Manifest review\n\n"
        "## Task summary\n"
        "- Type: task-decomposition review (`decompose review`)\n"
        "- Execution role: independent reviewer (`reviewer`)\n"
        f"- Manifest: `{path}`\n"
        f"- Nodes: `{len(manifest.nodes)}`\n\n"
        "## Completion criteria\n"
        "- The DAG is acyclic and hard dependencies represent real runtime prerequisites.\n"
        "- Every node has a complete contract and can be implemented, verified, submitted, and reviewed independently.\n"
        "- Worker and reviewer assignments are valid; acceptance references and integration gates are executable.\n"
        "- The review contains an explicit verdict and lists blockers when rejecting.\n\n"
        "## Node overview\n" + "\n".join(node_lines),
        "> **Agent 入口:** 先读取当前评审任务的权威 JSON 上下文。\n\n"
        f"```bash\n{env_prefix} omac work show {issue_id} --output json\n```\n\n"
        "# Manifest 评审\n\n"
        "## 任务摘要\n"
        "- 类型: 任务拆解评审（`decompose review`）\n"
        "- 执行角色: 独立评审者（`reviewer`）\n"
        f"- Manifest: `{path}`\n"
        f"- 节点数: `{len(manifest.nodes)}`\n\n"
        "## 完成标准\n"
        "- DAG 无环，硬依赖只表达真实运行前置。\n"
        "- 每个节点 contract 完整，并能独立开发、验证、提交和评审。\n"
        "- worker/reviewer 成员有效，验收引用与集成门可执行。\n"
        "- 评审结论包含明确 verdict；reject 时列出 blockers。\n\n"
        "## 节点概览\n"
        + "\n".join(node_lines),
        language=language,
    )


def show(args) -> int:
    path = args.manifest
    if not os.path.exists(path):
        raise ValidationError(ui(
            f"Manifest file not found: {path}. Check the path.",
            f"manifest 文件不存在: {path} —— 请确认路径"))

    manifest = load_manifest(path)
    nodes = manifest.nodes
    total = len(nodes)
    with_contract = sum(
        1 for n in nodes.values()
        if n.contract and (
            n.contract.acceptance
            or n.contract.acceptance_claims
            or n.contract.acceptance_contributions
            or n.contract.acceptance_refs
        ))
    waves = node_waves(nodes)

    by_wave: dict[int, list[str]] = {}
    for key, wave in sorted(waves.items(), key=lambda kv: (kv[1], kv[0])):
        by_wave.setdefault(wave, []).append(key)

    by_status: dict[str, int] = {}
    for n in nodes.values():
        by_status[n.status] = by_status.get(n.status, 0) + 1

    edges = [[b, key] for key, n in nodes.items()
             for b in n.blocked_by if b in nodes]

    if args.output == "json":
        print_json({
            "meta": manifest.meta,
            "nodes": {
                "total": total,
                "with_contract": with_contract,
                "contract_coverage": f"{with_contract}/{total}",
                "by_status": by_status,
            },
            "topology": {
                "waves": {str(w): ks for w, ks in by_wave.items()},
                "edges": edges,
            },
        })
        return exit_codes.OK

    print(f"manifest: {os.path.basename(path)}")
    print(
        ui(
            f"Nodes: {total}  Contract coverage: {with_contract}/{total}  "
            f"Status: {', '.join(f'{k}={v}' for k, v in sorted(by_status.items()))}",
            f"节点:{total}  契约覆盖:{with_contract}/{total}  "
            f"状态:{', '.join(f'{k}={v}' for k, v in sorted(by_status.items()))}"))
    print_table(
        ["wave", "nodes"],
        [(str(w), ", ".join(ks)) for w, ks in sorted(by_wave.items())])
    dep_rows = [(b, "->", k) for b, k in edges]
    if dep_rows:
        print_table(["from", "", "to"], dep_rows)
    else:
        hint(ui(
            "No dependency edges; every node is a root.",
            "无依赖边(全部为根节点)"))
    return exit_codes.OK


def status(args) -> int:
    """Full reconcile + snapshot without advancing the runner audit schedule."""
    if not os.path.exists(args.manifest):
        raise ValidationError(ui(
            f"Manifest file not found: {args.manifest}\n"
            "  Generate it with `omac plan create --name <name>` or check the path.",
            f"manifest 文件不存在: {args.manifest}\n"
            f"  用 omac plan create --name <name> 生成,或检查路径"))
    engine, _ = _assemble_engine(args)
    manifest = load_manifest(args.manifest)
    report = build_status_report(manifest, engine.store, engine.code_host, args.manifest)

    if args.output == "json":
        print_json(report)
    else:
        import sys
        sys.stdout.write(render_table(report))
    return exit_codes.OK


def snapshot(args) -> int:
    """纯 manifest 快照；供只读观察面使用，绝不触发平台调用或写回。"""
    if not os.path.exists(args.manifest):
        raise ValidationError(ui(
            f"Manifest file not found: {args.manifest}\n"
            "  Generate it with `omac plan create --name <name>` or check the path.",
            f"manifest 文件不存在: {args.manifest}\n"
            f"  用 omac plan create --name <name> 生成,或检查路径"))
    report = build_manifest_status_report(
        load_manifest(args.manifest), args.manifest)
    if args.output == "json":
        print_json(report)
    else:
        import sys
        sys.stdout.write(render_table(report))
    return exit_codes.OK


def decisions(args) -> int:
    """The decisions the DAG waits for, from the manifest alone; the same records `dag run --wait-decisions` announces."""
    if not os.path.exists(args.manifest):
        raise ValidationError(ui(
            f"Manifest file not found: {args.manifest}. Check the path.",
            f"manifest 文件不存在: {args.manifest} —— 请确认路径"))
    rows = pending_decisions(load_manifest(args.manifest), args.manifest)
    if args.output == "json":
        print_json({"decisions": rows})
    else:
        print_table(["decision_key", "kind", "next action"], [[r["decision_key"], r["kind"], r["next_actions"][0]] for r in rows])
        if rows:
            hint(ui(
                "Look at a node with `omac node show <manifest> <node>`, decide, then rerun `omac dag run`.",
                "用 `omac node show <manifest> <node>` 查看证据链,决策后重跑 `omac dag run`"))
    return exit_codes.OK


def followups(args) -> int:
    """The nits of every merged node that passed with nits: what the closeout review must dispose of."""
    if not os.path.exists(args.manifest):
        raise ValidationError(ui(
            f"Manifest file not found: {args.manifest}. Check the path.",
            f"manifest 文件不存在: {args.manifest} —— 请确认路径"))
    engine, _ = _assemble_engine(args)
    manifest = load_manifest(args.manifest)
    rows = collect_followups(engine.store, manifest, exclude=manifest.meta.get("closeout_node"))
    if args.output == "json":
        print_json({"closeout_node": manifest.meta.get("closeout_node"), "followups": rows})
    else:
        print_table(["followup_id", "work_item_id", "nit"], [[r["followup_id"], r["work_item_id"], r["nit"]] for r in rows])
    return exit_codes.OK


def list_manifests(args) -> int:
    """DAG manifests under ``--dir`` (config and acceptance files and empty DAGs excluded) with their progress.

    A manifest that cannot be loaded fails the command with its teaching error instead of being skipped.
    """
    directory = Path(args.dir)
    rows = []
    for path in sorted(directory.glob("*.yaml")) if directory.is_dir() else []:
        if path.name == "config.yaml" or path.name.endswith(".acceptance.yaml"):
            continue
        manifest = load_manifest(str(path))
        if manifest.nodes:
            progress = build_manifest_status_report(manifest, str(path))["progress"]
            rows.append({"path": str(path), "name": path.stem, **progress})
    if args.output == "json":
        print_json(rows)
    else:
        print_table(["name", "done", "total", "path"], [[r["name"], r["done"], r["total"], r["path"]] for r in rows])
    return exit_codes.OK


def amend(args) -> int:
    if args.amend_action == "budget-preview":
        return _amend_locked(args)
    with manifest_write_lock(args.manifest):
        return _amend_locked(args)


def _amend_locked(args) -> int:
    from ...pipeline.amendment import (
        accept_amendment,
        accept_amendment_nits,
        propose_amendment,
    )

    engine, _ = _assemble_engine(args)
    config = _load_config_for_manifest(args.manifest)
    roles = config.get("roles") or {}
    if args.amend_action == "budget-preview":
        from pathlib import Path
        from ...core.amendment import preview_amendment_budgets
        try:
            proposal_source = Path(args.proposal_file).read_text()
        except OSError as exc:
            raise ValidationError("Could not read proposal; run omac dag amend budget-preview --help") from exc
        result = preview_amendment_budgets(load_manifest(args.manifest),
            proposal_source, engine.store,
            set(engine.store.list_members(engine.store.config.workspace_id)))
        print_json(result)
        return exit_codes.OK
    if args.amend_action == "propose":
        reviewers = args.reviewer or roles.get("reviewers") or []
        if isinstance(reviewers, str):
            reviewers = [reviewers]
        orchestrator = args.orchestrator or roles.get("orchestrator")
        if not orchestrator:
            workers = roles.get("workers") or []
            if isinstance(workers, str):
                workers = [workers]
            orchestrator = workers[0] if workers else None
        max_revisions = args.max_revisions
        if max_revisions is None:
            max_revisions = resolve_retry(config)["review"]
        try:
            report = propose_amendment(
                engine,
                args.manifest,
                report_file=args.report_file,
                docs=args.docs,
                blocked_nodes=args.blocked_node,
                orchestrator=orchestrator,
                reviewers=list(reviewers),
                max_revisions=max_revisions,
                output_file=args.output_file,
                resume_issue_id=args.resume_issue_id,
                restart_authoring=args.restart_authoring,
                new_attempt=args.new_attempt,
                supersedes_issue_id=args.supersedes_issue_id,
            )
        except NeedsDecision as exc:
            print_json(exc.report)
            raise
        print_json(report)
        raise NeedsDecision(ui(
            "Amendment passed Reviewer review and is waiting for human confirmation.",
            "amendment 已通过 Reviewer，正在等待人工确认。"), report=report)

    if args.amend_action == "accept-nits":
        result = accept_amendment_nits(
            engine,
            args.manifest,
            args.amendment_file,
            reason=args.reason,
        )
        print_json(result)
        hint(ui(
            "Amendment nits accepted; nothing was applied. Continue with `omac dag amend accept "
            f"{args.manifest} {args.amendment_file}`.",
            "amendment 建议项已接受；尚未应用任何变更。请继续运行 `omac dag amend accept "
            f"{args.manifest} {args.amendment_file}`。"))
        return exit_codes.OK
    if args.amend_action == "accept":
        result = accept_amendment(
            engine,
            args.manifest,
            args.amendment_file,
            reason=args.reason,
            agent_pool=set(engine.store.list_members(
                engine.store.config.workspace_id)),
        )
        print_json(result)
        hint(ui(
            f"Amendment applied. Resume with `omac dag run {args.manifest}`.",
            f"amendment 已应用；运行 `omac dag run {args.manifest}` 无缝续跑。"))
        return exit_codes.OK
    raise ValidationError(f"Unknown dag amend action: {args.amend_action}")


def _emit(result, manifest, args) -> None:
    """stdout 出数据:--output json 打完整 payload,否则 table 推进进度。

    run/tick 输出 loop 推进结果,schema 与 status 解耦(轻量、面向推进过程)。
    """
    payload = {
        "state": result.state,
        "done": result.done,
        "running": result.running,
        "failed": result.failed,
        "dispatched": result.dispatched,
    }
    payload["report"] = result.report or None

    if args.output == "json":
        print_json(payload)
        return

    headers = ("KEY", "STATUS", "WORKER", "WORK_ITEM_ID")
    rows = [
        (key, n.status, n.worker or "-", n.work_item_id or "-")
        for key, n in manifest.nodes.items()
    ]
    print_table(headers, rows)


def _maybe_acceptance(args, engine, config, manifest):
    """内层 loop 收敛后:如有验收文档且未禁用,跑总控验收外层循环。

    返回 AcceptanceOutcome(exit_code 0 全 pass / 20 耗尽仍 fail)或 None(无验收/禁用,由调用方 exit 0)。
    """
    manifest_path = args.manifest
    doc_path = _configured_acceptance_path(manifest, manifest_path)
    no_acceptance = getattr(args, "no_acceptance", False)
    if no_acceptance:
        return None
    if not os.path.exists(doc_path):
        if manifest.meta.get("acceptance_required"):
            raise ValidationError(ui(
                f"Acceptance document not found: {doc_path}\n"
                "Run `omac plan resume --plan-id <id>` to restore plan artifacts, "
                "or recover the file from the reviewed acceptance issue attachment.",
                f"验收文档缺失: {doc_path}\n"
                "提示:重新运行 `omac plan resume --plan-id <id>` 恢复计划产物,"
                "或从已评审 acceptance issue 附件恢复该文件。"))
        return None

    from ...core.acceptance import load_acceptance_doc_file as _load_doc
    try:
        doc = _load_doc(doc_path)
    except (ValueError, OSError) as exc:
        raise ValidationError(ui(
            f"Could not parse the acceptance document: {exc}",
            f"验收文档解析失败: {exc}"))

    log.info(logsetup.EVT_ACCEPTANCE_RUNNING, kind="develop", acceptance_doc=os.path.basename(doc_path))
    return run_acceptance_loop(
        engine, manifest, manifest_path, doc, config, no_acceptance=False,
        poll=lambda: _park_between_ticks(_poll_interval(config), stop_raises=True),
    )


def _configured_acceptance_path(manifest, manifest_path: str) -> str:
    configured = manifest.meta.get("acceptance_file")
    return (
        os.path.join(os.path.dirname(manifest_path), configured)
        if configured else acceptance_doc_path(manifest_path))


def _validate_execution_invariants(manifest, manifest_path: str) -> None:
    closeout_node = manifest.meta.get("closeout_node")
    if closeout_node and closeout_node not in manifest.nodes:
        raise ValidationError(ui(
            f"manifest meta.closeout_node references a missing node: {closeout_node}\n"
            "Restore the complete manifest from the reviewed decomposition deliverable, then rerun.",
            f"manifest meta.closeout_node 引用不存在的节点: {closeout_node}\n"
            "提示:从已评审的 decompose 交付物恢复完整 manifest 后再运行。"))
    if manifest.meta.get("acceptance_required"):
        doc_path = _configured_acceptance_path(manifest, manifest_path)
        if not os.path.exists(doc_path):
            raise ValidationError(ui(
                f"Acceptance document not found: {doc_path}\n"
                "Run `omac plan resume --plan-id <id>` to restore plan artifacts, "
                "or recover the file from the reviewed acceptance issue attachment.",
                f"验收文档缺失: {doc_path}\n"
                "提示:重新运行 `omac plan resume --plan-id <id>` 恢复计划产物,"
                "或从已评审 acceptance issue 附件恢复该文件。"))


_MAX_DEFECT_PASSES = 10


def _poll_interval(config: dict) -> float:
    return config.get("defaults", {}).get("poll_interval", DEFAULTS["poll_interval"])


def _node_statuses(manifest) -> dict:
    return {key: node.status for key, node in manifest.nodes.items()}


def _park_between_ticks(seconds: float, *, stop_raises: bool = False) -> None:
    """Sleep between two ticks that changed nothing. A stop signal ends the sleep: no write is in flight between ticks.

    ``stop_raises``: the caller is a nested wait (the final acceptance) that cannot return early, so a stop signal
    surfaces as ``_StopRequested`` instead of being swallowed.
    """
    _STOP.parked = True
    try:
        time.sleep(seconds)
    except _StopRequested:
        if stop_raises:
            raise
    finally:
        _STOP.parked = False


def _scheduled_tick(
    engine,
    manifest,
    manifest_path: str,
    *,
    max_parallel: int,
    retry_limits: dict,
    config: dict,
):
    """Run one tick with P3's explicit full-scan selection (schedule kept host-local, see reconcile_audit)."""
    def one_tick():
        full_scan = should_full_scan(manifest_path, resolve_reconcile(config))
        return tick(
            engine.store, engine.runtime, engine.code_host, manifest, manifest_path,
            max_parallel=max_parallel, retry_limits=retry_limits, config=config,
            full_scan=full_scan,
            after_successful_tick=lambda: record_successful_tick(
                manifest_path, full_scan=full_scan),
        )

    result = one_tick()
    # Between two ticks: route upstream-defect reports (fix nodes, stops); a changed DAG is observed again at once so the
    # exit-20 report never shows a defect that was already routed.
    for _ in range(_MAX_DEFECT_PASSES):
        if not advance_defects(engine, manifest, manifest_path, config):
            break
        result = one_tick()
    return result


@dataclass
class _Clock:
    """Wall clock and round count of one `dag run`, kept across the lock releases of --wait-decisions."""
    start: float = field(default_factory=lambda: time.monotonic())
    rounds: int = 0

    def minutes_up(self, max_minutes: Optional[int]) -> bool:
        return max_minutes is not None and (time.monotonic() - self.start) >= max_minutes * 60


@dataclass
class _Waiting:
    """The DAG stopped for a person's decision and nothing is running: the lock may go while --wait-decisions waits."""
    result: object
    keys: frozenset


class _StopRequested(Exception):
    """Raised by the stop handler only while the run is parked without the lock (nothing is half written)."""


class _Stop:
    """Graceful stop of ``dag run|tick``: SIGINT and SIGTERM both ask for it (设计 §7.3).

    The first signal finishes the tick in progress (state saved, nothing new dispatched) and exits 10 with the lock
    released; a second one is a forced KeyboardInterrupt. Installing the handler also revives SIGINT in a background
    job, where the shell starts the process with SIGINT ignored and Python therefore never maps it to Ctrl-C.
    """

    def __init__(self):
        self.requested = False
        self.parked = False           # waiting for a decision: no lock, no write in progress → leave at once
        self._saved: dict = {}

    def _handle(self, signum, _frame):
        if self.requested:
            raise KeyboardInterrupt
        self.requested = True
        print(ui(
            f"Signal {signum}: stopping after the current tick; send it again to abort at once.",
            f"收到信号 {signum}:当前 tick 结束后停止;再发一次则立即中止。"), file=sys.stderr)
        if self.parked:
            raise _StopRequested

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                self._saved[sig] = signal.signal(sig, self._handle)
        return self

    def __exit__(self, *_exc):
        for sig, previous in self._saved.items():
            signal.signal(sig, previous)


_STOP = _Stop()


def _loop_or_single(args, single_round: bool) -> int:
    global _STOP
    clock, notified = _Clock(), set()
    with _Stop() as _STOP:
        while True:
            with manifest_write_lock(args.manifest):
                try:
                    outcome = _loop_or_single_locked(args, single_round, clock, notified)
                finally:
                    drain_queued_writes(args.manifest)     # a write queued during the last tick is applied, not stranded
            if not isinstance(outcome, _Waiting):
                return outcome
            code = _wait_for_decision_change(args, outcome, clock)
            if code is not None:
                return code


def _apply_queued_writes(manifest, manifest_path: str):
    """Tick boundary: apply the `node` / `defect` writes queued while this run held the lock (cli/queued_writes.py).

    The commands load and save the manifest themselves, so the in-memory copy is read again when any was applied.
    """
    return load_manifest(manifest_path) if drain_queued_writes(manifest_path) else manifest


def _decision_keys(manifest, manifest_path: str) -> frozenset:
    return frozenset(d["decision_key"] for d in pending_decisions(manifest, manifest_path))


def _notify_decisions(manifest, manifest_path: str, notified: set) -> None:
    """One `decision_pending` event for each decision not announced before; a resolved decision is forgotten."""
    current = {d["decision_key"]: d for d in pending_decisions(manifest, manifest_path)}
    for key, decision in current.items():
        if key not in notified:
            log.info(logsetup.EVT_DECISION_PENDING, decision_key=key, node=decision["node"],
                     kind=decision["kind"], next_actions=decision["next_actions"])
    notified.clear()
    notified.update(current)


def _wait_for_decision_change(args, waiting: _Waiting, clock: _Clock) -> Optional[int]:
    """Poll without the lock until the set of decisions changes (a person acted); exit 10 when --max-minutes is up.

    Returns None to resume ticking. A manifest that cannot be read this instant (a writer is mid-save) is not a change.
    """
    max_minutes = getattr(args, "max_minutes", None)
    poll = _load_config_for_manifest(args.manifest).get("defaults", {}).get("poll_interval", DEFAULTS["poll_interval"])
    while True:
        if clock.minutes_up(max_minutes) or _STOP.requested:
            _emit(waiting.result, load_manifest(args.manifest), args)
            return exit_codes.IN_PROGRESS
        _STOP.parked = True
        try:
            time.sleep(poll)
        except _StopRequested:
            continue
        finally:
            _STOP.parked = False
        try:
            current = load_manifest(args.manifest)
        except ValidationError:
            continue
        if _decision_keys(current, args.manifest) != waiting.keys:
            return None


def _finish_converged(args, engine, config, manifest, retry_limits, max_parallel, last_result) -> int:
    """The inner loop converged: run the final acceptance loop if there is one, then report.

    Exit 0 only once the state has reached git (`ensure_state_pushed`); a stop signal during the acceptance wait leaves
    with exit 10 (rerun continues) instead of sleeping on until a second signal.
    """
    ensure_state_pushed(args.manifest, engine_type=engine.store.config.engine_type)
    try:
        acceptance = _maybe_acceptance(args, engine, config, manifest)
    except _StopRequested:
        _emit(last_result, manifest, args)
        return exit_codes.IN_PROGRESS
    if acceptance is None:
        _emit(last_result, manifest, args)
        return exit_codes.OK
    # 验收外层循环可能已并入 fix 节点并收敛;重新 tick 一次
    # (幂等:全部 done 时不派发)拿到最新 done 列表再 emit,
    # 否则 emit 反映的是验收前的 3 节点,用户看不到增量节点。
    last_result = _scheduled_tick(
        engine, manifest, args.manifest,
        max_parallel=max_parallel, retry_limits=retry_limits, config=config)
    if acceptance.exit_code != exit_codes.OK:
        # One result document, in the shape of every other needs_decision: the report says which items still fail.
        report = {"acceptance": {
            "rounds": acceptance.rounds, "failed_items": acceptance.failed_items,
            "reports": acceptance.reports}}
        _emit(replace(last_result, state="needs_decision", report=report), manifest, args)
        raise NeedsDecision(
            ui(
                f"Final acceptance still fails after {acceptance.rounds} round(s): "
                f"{', '.join(acceptance.failed_items)}. Fix them or raise acceptance.max_rounds, "
                f"then rerun `omac dag run {args.manifest}`.",
                f"最终验收经过 {acceptance.rounds} 轮仍未通过: {'、'.join(acceptance.failed_items)}。"
                f"修复后或调大 acceptance.max_rounds,再运行 `omac dag run {args.manifest}`。"),
            report=report,
        )
    _emit(last_result, manifest, args)
    return acceptance.exit_code


def _stop_for_decision(args, manifest, last_result, wait: bool):
    """needs_decision / held: exit 20 with the report, or (--wait-decisions) hand the lock back and wait."""
    if wait:
        return _Waiting(last_result, _decision_keys(manifest, args.manifest))
    _emit(last_result, manifest, args)
    if last_result.state == "needs_decision":
        raise NeedsDecision(
            ui(
                f"Caller decision required: nodes {last_result.failed} failed or are blocked. "
                "Rerun, retry, or abandon before continuing.",
                f"需调用者决策:节点 {last_result.failed} 失败/受阻,重跑/重试/abandon 后继续。"),
            report=last_result.report,
        )
    raise NeedsDecision(
        ui(
            f"Nothing can advance: nodes {last_result.held} are held (and the nodes behind them wait). "
            "Prepare what they need, then release each: "
            f"{'; '.join(last_result.report['next_actions'])}; then rerun `omac dag run {args.manifest}`.",
            f"没有可推进的节点:节点 {last_result.held} 已挂起(其下游随之等待)。"
            f"准备好后逐个 release: {'; '.join(last_result.report['next_actions'])};"
            f"然后重新运行 `omac dag run {args.manifest}`。"),
        report=last_result.report,
    )


def _loop_or_single_locked(args, single_round: bool, clock: Optional[_Clock] = None, notified: Optional[set] = None):
    """共享核心:single_round=True → tick 一次退出;否则跑到收敛/需决策。

    Returns an exit code, or a ``_Waiting`` when --wait-decisions parks the run (the caller releases the lock).
    """
    clock, notified = clock or _Clock(), set() if notified is None else notified
    if not os.path.exists(args.manifest):
        raise ValidationError(ui(
            f"Manifest file not found: {args.manifest}\n"
            "  Generate it with `omac plan create --name <name>` or check the path.",
            f"manifest 文件不存在: {args.manifest}\n"
            f"  用 omac plan create --name <name> 生成,或检查路径"))

    manifest = load_manifest(args.manifest)
    notified.intersection_update(_decision_keys(manifest, args.manifest))   # a decision resolved while we waited is forgotten
    system_resume = False
    try:
        ensure_amendment_apply_complete(manifest, args.manifest)
    except NeedsDecision as exc:
        if not exc.report.get("system"):       # a human-confirmed amendment is resumed by `dag amend accept`
            print_json(exc.report)
            raise
        system_resume = True

    engine, _ = _assemble_engine(args)
    # 派单前:真实引擎下自动把 config 同步到基线分支,否则隔离区 agent clone 后读不到。
    config_path = _config_path_for_manifest(args.manifest)
    config = load_config(config_path)
    base_branch = resolve_base_branch(config)
    remote = resolve_code_host(config)["remote"]
    engine_type = engine.store.config.engine_type
    ensure_on_branch(engine_type=engine_type)
    ensure_config_synced(config_path, branch=base_branch, engine_type=engine_type, remote=remote)
    if system_resume:                          # a code-built amendment left half applied: finish it, then re-check
        resume_system_amendment(engine, manifest, args.manifest, config)
        try:
            ensure_amendment_apply_complete(manifest, args.manifest)
        except NeedsDecision as exc:
            print_json(exc.report)
            raise
    retry_limits = resolve_retry(config)
    # fail-closed:非法 retry.no_submit_runs 在进 tick 前报错(exit 5)
    resolve_no_submit_runs(config)
    resolve_node_nits(config)
    resolve_hold_live(config)
    _validate_execution_invariants(manifest, args.manifest)
    max_parallel = _default_max_parallel(args)
    max_rounds = getattr(args, "max_rounds", None)
    max_minutes = getattr(args, "max_minutes", None)
    wait = bool(getattr(args, "wait_decisions", False)) and not single_round

    poll = _poll_interval(config)
    while True:
        ensure_on_branch(engine_type=engine_type)       # before any dispatch of this round: never run on unsyncable state
        manifest = _apply_queued_writes(manifest, args.manifest)
        before = _node_statuses(manifest)
        last_result = _scheduled_tick(
            engine, manifest, args.manifest,
            max_parallel=max_parallel, retry_limits=retry_limits, config=config)
        clock.rounds += 1
        if wait:
            _notify_decisions(manifest, args.manifest, notified)

        if last_result.state == "converged":
            return _finish_converged(
                args, engine, config, manifest, retry_limits, max_parallel, last_result)

        if last_result.state in ("needs_decision", "held"):
            return _stop_for_decision(args, manifest, last_result, wait)

        if single_round or _STOP.requested:
            _emit(last_result, manifest, args)
            return exit_codes.IN_PROGRESS

        if (max_rounds is not None and clock.rounds >= max_rounds) or clock.minutes_up(max_minutes):
            _emit(last_result, manifest, args)
            return exit_codes.IN_PROGRESS

        # A tick that moved something is followed at once; one that changed nothing waits `defaults.poll_interval`, so a
        # DAG that waits on Agents does not read the platform several times a second. Overshoot of --max-minutes <= poll.
        if poll > 0 and not last_result.dispatched and _node_statuses(manifest) == before:
            _park_between_ticks(poll)
            if _STOP.requested:
                _emit(last_result, manifest, args)
                return exit_codes.IN_PROGRESS


def run(args) -> int:
    """前台 loop:sync → decide → dispatch,直到收敛或需决策(docs/design/README.md §7.3)。

    幂等:全部状态在 manifest + 平台,任意中断重跑即续跑,done 节点复用。
    有界:--max-rounds / --max-minutes 支持分段跑。
    """
    if args.action == "check":
        return check(args)
    if args.action == "list":
        return list_manifests(args)
    if args.action == "show":
        return show(args)
    if args.action == "status":
        return status(args)
    if args.action == "snapshot":
        return snapshot(args)
    if args.action == "decisions":
        return decisions(args)
    if args.action == "followups":
        return followups(args)
    if args.action == "amend":
        return amend(args)
    if args.action == "tick":
        return _loop_or_single(args, single_round=True)
    return _loop_or_single(args, single_round=False)
