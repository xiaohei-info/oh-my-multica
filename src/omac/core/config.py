"""omac 项目配置(.omac/config.yaml)。

docs/design/README.md §6:配置与状态一律 YAML 进 git,不用 SQLite。
优先级:config.yaml < 环境变量(OMAC_*)< 命令行参数。

结构(全部键可选,init 交互式生成):
    engine: multica
    workspace: <id>
    project: <id>                # multica 必填:issue 归入的 project(repo 在 workspace registry)
    base_branch: main            # 可选(也可写 git.base_branch):同步与默认合并目标基线分支,缺省 main
    code_host: github            # 可选:github(默认) | git,或映射 { type, remote, merge_strategy }
    roles:
      planner / orchestrator: <agent>
      workers / reviewers: [<agent>, ...]
      acceptor: <agent>          # 可选,缺省复用 reviewers 池
    defaults:
      max_parallel / poll_interval / coverage_gate
    workflow:
      human_in_loop: true       # plan 设计/验收产出后是否默认等人确认
      review: true              # plan/decompose 是否默认走 reviewer 门
      acceptance_doc: true      # plan create 是否默认生成验收文档
      goal_required: false      # 无 --doc 时是否强制 --goal/--goal-file
    ci:    { check_command, pending_exit_code, timeout_minutes }   # 可选;未显式配置时检测 .github/workflows
    merge: { command }                           # 可选;未显式配置时默认 gh pr merge
    acceptance: { max_rounds }                   # 总控验收外层循环上限(与 retry 正交)
    retry:                                     # 各类「回到 worker」回退次数上限
      worker: 3                                # worker run 结束但未 submit → worker 继续处理
      ci: 3                                    # CI 失败 → worker 重修(0 = 立即 blocked,不回退)
      review: 3                                # reviewer reject → worker 重修(节点开发与 plan 流水线共用)
      merge: 3                                 # 合并冲突 → worker 重解
      environment: 1                           # Worker 报 environment-failure(推送/网络等环境故障)→ 同一 worker 自动重试次数;
                                               # 用尽后 exit 20,报告给出可复制的 `node retry --worker <下一个>`
      no_submit_runs: 2                        # reviewer 连续结束 Run 未提交裁决的续跑预算(须 ≥ 1;
                                               # 不含基础设施瞬时失败预算,后者固定为 2)
    review:
      node_nits: accept                        # DAG develop 节点 pass-with-nits:accept(默认)= 视为通过并合并,
                                               # nits 留在评审报告;decide = 停在 exit 20 等 `omac node accept-nits`。
                                               # 不影响 plan 各阶段与 amendment(它们始终等人)
      invalid_evidence_restarts: 2             # 同一评审对象上，评审证据无效后重派 Reviewer 的上限（超出停在 review-evidence-invalid）
    plan:                                      # plan 档位（代码按规模判定，模型不能选）
      profile: auto                            # auto | light | standard；只允许人强制
      light_max_nodes: 12                      # light 档：拆解节点数上限
      light_max_business_actions: 20           # light 档：验收 business-action 数上限
    dispatch:
      hold_live: false                         # true = 就绪的 contract.evidence_mode: live 节点由代码自动挂起(等人 release)
    defects:                                   # 上游缺陷回流(WP3):报告者给出结构化缺陷,代码校验后自动插入修复节点
      auto_fix: design-gap                     # off | design-gap;off = 一律停在 exit 20 等人
      per_reporter: 2                          # 每个报告者可自动修复的次数(`omac defect grant` 补充)
      max_auto_fixes: auto                     # 全局自动修复次数;auto = max(5, ceil(0.15 × 节点数))
      per_suspected: 2                         # 同一疑似节点最多自动修复几次;已达上限再报同类缺陷则停下等人
    reconcile:                                 # P3 低频全量审计调度
      full_scan_interval_ticks: 20             # 成功 active tick 数达到此值后，下轮全量读取
      full_scan_max_age_seconds: 1800          # 距上次成功全量读取的最长秒数
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

from ..errors import ValidationError
from ..i18n import resolve_language, ui

CONFIG_DIR = ".omac"
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.yaml")

DEFAULTS = {
    "max_parallel": 4,
    "poll_interval": 30,
    "coverage_gate": 90,
}

DEFAULT_WORKFLOW = {
    "human_in_loop": True,
    "review": True,
    "acceptance_doc": True,
    "goal_required": False,
}

# 各类「回到 worker」回退次数上限(docs/design/README.md §6 / §7.3;缺省 3,0 = 该类失败即 blocked)
DEFAULT_RETRY = {
    "worker": 3,
    "ci": 3,
    "review": 3,
    "merge": 3,
    "environment": 1,
}

# 总控验收外层循环上限(docs/design/README.md §6;与 retry 正交)
DEFAULT_MAX_ROUNDS = 3

# reviewer no-submit 续跑预算:连续多少个 reviewer Run 以「结束但未提交裁决」
# 终结仍可续跑,达到上限才 blocked(reason_code
# reviewer-run-no-submit-retry-exhausted)。缺省 2 = 历史硬编码行为。
# 与 retry.{worker|ci|review|merge}(0 = 立即 blocked)不同,此值必须 ≥ 1:
# 0 会取消续跑宽限,与「续跑是正常分段评审工作模式」的语义冲突。
# 基础设施瞬时失败(连续 transient-failure Run)预算不用此值,仍固定为 2。
DEFAULT_NO_SUBMIT_RUNS = 2

# 容量/限流类 Run 失败(配额、限流)的最长等待小时数:按重置时间或退避自动重跑,不消耗回退/审计轮数。
DEFAULT_CAPACITY_WAIT_HOURS = 12

# DAG develop 节点的 pass-with-nits:accept = 视为通过(nits 原文留在评审报告);decide = 停下等 `omac node accept-nits`。
DEFAULT_REVIEW = {"node_nits": "accept", "invalid_evidence_restarts": 2}
NODE_NITS_MODES = ("accept", "decide")

# plan 档位：light（小 DAG，不加新门）/ standard（接口与收尾门）。profile 只允许人强制，默认 auto 由代码按规模判定。
PLAN_PROFILES = ("auto", "light", "standard")
DEFAULT_PLAN = {"profile": "auto", "light_max_nodes": 12, "light_max_business_actions": 20}

# P3: successful active ticks allowed between persisted full reconcile audits.
DEFAULT_RECONCILE = {
    "full_scan_interval_ticks": 20,
    "full_scan_max_age_seconds": 1800,
}

DEFAULT_DEFECTS = {"auto_fix": "design-gap", "per_reporter": 2, "max_auto_fixes": "auto", "per_suspected": 2}
DEFECT_AUTO_FIX_MODES = ("off", "design-gap")

# One non-blocking observation per tick: exit 0 = all green, 8 = still pending, anything else = failed (设计 §7.3).
DEFAULT_GITHUB_CHECK_COMMAND = "gh pr checks {pr_url}"
DEFAULT_GITHUB_PENDING_EXIT_CODE = 8
DEFAULT_GITHUB_MERGE_COMMAND = "gh pr merge {pr_url} --squash --delete-branch"

DEFAULT_BASE_BRANCH = "main"
DEFAULT_GIT_REMOTE = "origin"
CODE_HOST_TYPES = ("github", "git")
GIT_MERGE_STRATEGIES = ("merge", "ff-only", "squash")
DEFAULT_CODE_HOST = {
    "type": "github",
    "remote": DEFAULT_GIT_REMOTE,
    "merge_strategy": "merge",
}

# 环境变量回退(docs/design/README.md §5:全局 flag 带 env 回退)
ENV_ENGINE = "OMAC_ENGINE"
ENV_WORKSPACE = "OMAC_WORKSPACE_ID"
ENV_PROJECT = "OMAC_PROJECT_ID"
ENV_BASE_BRANCH = "OMAC_BASE_BRANCH"
ENV_CODE_HOST = "OMAC_CODE_HOST"


def _config_candidates() -> list[str]:
    """``.omac/config.yaml`` 候选:当前目录及祖先的第一个命中;都没有时为全部一级子目录命中。"""
    here = os.getcwd()
    directory = here
    while True:
        candidate = os.path.join(directory, CONFIG_PATH)
        if os.path.isfile(candidate):
            return [os.path.relpath(candidate)]
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    try:
        names = sorted(os.listdir(here))
    except OSError:
        return []
    return [os.path.join(name, CONFIG_PATH) for name in names
            if os.path.isfile(os.path.join(here, name, CONFIG_PATH))]


def find_config_path() -> str:
    """定位 ``.omac/config.yaml``:当前目录及祖先优先;都没有时取唯一含配置的一级子目录。

    一级子目录覆盖 Agent 沙箱 ``workdir/<repo>/`` 布局:cwd 在 workdir,仓库在其子目录。
    多个子目录都有配置时不猜,报 ValidationError;全无时返回默认 ``CONFIG_PATH``(读成空配置)。
    """
    found = _config_candidates()
    if len(found) > 1:
        example = os.path.dirname(os.path.dirname(found[0]))
        raise ValidationError(ui(
            f"Found OMAC configurations in several subdirectories ({', '.join(found)}); "
            f"cannot tell which repository to use. Run omac inside the target repository, e.g. `cd {example}`.",
            f"多个子目录都有 OMAC 配置({', '.join(found)}),无法判断用哪个仓库。"
            f"请在目标仓库目录内运行 omac,例如 `cd {example}`。"))
    return found[0] if found else CONFIG_PATH


def repo_root_for_config(config_path: str) -> str:
    """配置所在仓库根(``<root>/.omac/config.yaml`` → ``<root>``);不在 ``.omac`` 下时为 cwd。"""
    parent = os.path.dirname(os.path.abspath(config_path))
    return os.path.dirname(parent) if os.path.basename(parent) == CONFIG_DIR else "."


def configured_language() -> str:
    """界面语言;配置无法定位(多子仓)时用默认语言,保证 help 与报错仍能渲染(不经 find_config_path 的报错,免递归)。"""
    found = _config_candidates()
    return resolve_language(load_config(found[0]) if len(found) == 1 else {})


def load_config(path: str | None = None) -> dict:
    """读配置文件;缺省路径经 find_config_path 定位;不存在返回空 dict(命令自行决定缺配置时的行为)。"""
    path = path or find_config_path()
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValidationError(ui(
            f"Invalid configuration format; expected a YAML mapping: {path}",
            f"配置文件格式错误(应为 YAML 映射): {path}"))
    return data


def save_config(data: dict, path: str = CONFIG_PATH):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


def get_value(data: dict, dotted_key: str):
    """按点分路径取值:get_value(cfg, "roles.planner")。不存在返回 None。"""
    cur = data
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_value(data: dict, dotted_key: str, value):
    """按点分路径写值,中间层不存在则创建。"""
    parts = dotted_key.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def resolve_retry(config: dict) -> dict:
    """解析 retry 块:以 DEFAULT_RETRY 为缺省,合并 config.retry,并校验。

    校验规则(docs/design/README.md §6):retry.{worker|ci|review|merge} 必须为整数且 ≥ 0;
    负数在「校验期」报错(ValidationError → exit 5)。
    """
    raw = get_value(config, "retry")
    if raw is None:
        return dict(DEFAULT_RETRY)
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"retry must be a YAML mapping (worker/ci/review/merge); got {type(raw).__name__}",
            f"retry 配置应为 YAML 映射(ci/review/merge),got {type(raw).__name__}"))
    resolved = dict(DEFAULT_RETRY)
    for key in DEFAULT_RETRY:
        if key not in raw:
            continue
        val = raw[key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValidationError(ui(
                f"retry.{key} must be an integer; got {type(val).__name__}({val!r})",
                f"retry.{key} 必须为整数,got {type(val).__name__}({val!r})"))
        if val < 0:
            raise ValidationError(ui(
                f"retry.{key} cannot be negative; got {val}, expected ≥ 0",
                f"retry.{key} 不能为负数(非法值 {val});需 ≥ 0"))
        resolved[key] = val
    return resolved


def resolve_capacity_wait_seconds(config: dict) -> float:
    """解析 retry.capacity_wait_hours:容量/限流类 Run 失败(配额、限流)最长等待时长,缺省 12 小时。

    等待只受时间约束、不消耗任何回退计数;超过上限才 blocked(capacity-wait-exhausted)。
    必须为 > 0 的数字,非法值在校验期报 ValidationError(→ exit 5)。
    """
    raw = get_value(config, "retry")
    if not isinstance(raw, dict) or "capacity_wait_hours" not in raw:
        return DEFAULT_CAPACITY_WAIT_HOURS * 3600.0
    val = raw["capacity_wait_hours"]
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
        raise ValidationError(ui(
            f"retry.capacity_wait_hours must be a number > 0; got {val!r}. It bounds how long a Run that failed on "
            f"quota / rate limit is waited out before the node blocks; remove the key for the default "
            f"{DEFAULT_CAPACITY_WAIT_HOURS}.",
            f"retry.capacity_wait_hours 必须为大于 0 的数字,got {val!r}。它约束额度/限流失败的 Run 最长等待多久,"
            f"超过才 blocked;删除该键即恢复缺省 {DEFAULT_CAPACITY_WAIT_HOURS}。"))
    return float(val) * 3600.0


def resolve_no_submit_runs(config: dict) -> int:
    """解析 retry.no_submit_runs:reviewer no-submit 续跑预算。

    未配置返回 DEFAULT_NO_SUBMIT_RUNS(2,历史硬编码行为)。校验规则
    (fail-closed,报错即教学):必须为整数且 ≥ 1;0/负数/非整数/retry 块
    非映射均在「校验期」报 ValidationError(→ exit 5),不静默回退缺省。
    该预算只约束 reviewer「结束但未提交裁决」的续跑;基础设施瞬时失败
    预算(decide_runs.TRANSIENT_RUNTIME_MAX_RUNS)不读此值。
    """
    raw = get_value(config, "retry")
    if raw is None:
        return DEFAULT_NO_SUBMIT_RUNS
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"retry must be a YAML mapping (worker/ci/review/merge/no_submit_runs); "
            f"got {type(raw).__name__}",
            f"retry 配置应为 YAML 映射(worker/ci/review/merge/no_submit_runs),"
            f"got {type(raw).__name__}"))
    if "no_submit_runs" not in raw:
        return DEFAULT_NO_SUBMIT_RUNS
    val = raw["no_submit_runs"]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(ui(
            f"retry.no_submit_runs must be an integer; got "
            f"{type(val).__name__}({val!r}). It bounds how many consecutive "
            "reviewer Runs may finish without submitting a verdict before the "
            "node blocks; remove the key to keep the default "
            f"{DEFAULT_NO_SUBMIT_RUNS}.",
            f"retry.no_submit_runs 必须为整数,got {type(val).__name__}({val!r})。"
            "它约束 reviewer 连续多少个 Run 未提交裁决才 blocked;"
            f"删除该键即恢复缺省 {DEFAULT_NO_SUBMIT_RUNS}。"))
    if val < 1:
        raise ValidationError(ui(
            f"retry.no_submit_runs must be ≥ 1; got {val}. A budget of 0 would "
            "block on the first no-submit Run; raise it (e.g. 6) for reviewers "
            "that legitimately need multi-Run staged reviews.",
            f"retry.no_submit_runs 必须 ≥ 1(非法值 {val})。0 会让第一个 "
            "no-submit Run 直接 blocked;需要多段评审的 reviewer 请调大"
            "(如 6)。"))
    return val


def resolve_node_nits(config: dict) -> str:
    """解析 review.node_nits(accept|decide);非法值 fail-closed,不静默回退缺省。"""
    raw = get_value(config, "review")
    if raw is None:
        return DEFAULT_REVIEW["node_nits"]
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"review must be a YAML mapping; got {type(raw).__name__}",
            f"review 配置应为 YAML 映射,got {type(raw).__name__}"))
    return validate_node_nits(raw.get("node_nits", DEFAULT_REVIEW["node_nits"]))


def _non_negative_int(section: str, key: str, value, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValidationError(ui(
            f"{section}.{key} must be an integer >= {minimum}; got {value!r}",
            f"{section}.{key} 必须是 >= {minimum} 的整数(非法值 {value!r})"))
    return value


def resolve_invalid_evidence_restarts(config: dict) -> int:
    """review.invalid_evidence_restarts:同一评审对象上评审证据无效后重派 Reviewer 的上限（0 = 首次无效即停）。"""
    raw = get_value(config, "review")
    if not isinstance(raw, dict):
        return DEFAULT_REVIEW["invalid_evidence_restarts"]
    return _non_negative_int("review", "invalid_evidence_restarts",
                             raw.get("invalid_evidence_restarts", DEFAULT_REVIEW["invalid_evidence_restarts"]), 0)


def resolve_plan(config: dict) -> dict:
    """解析 plan.profile / light_max_nodes / light_max_business_actions；非法值 fail-closed。"""
    raw = get_value(config, "plan")
    if raw is None:
        return dict(DEFAULT_PLAN)
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"plan must be a YAML mapping; got {type(raw).__name__}",
            f"plan 配置应为 YAML 映射,got {type(raw).__name__}"))
    profile = raw.get("profile", DEFAULT_PLAN["profile"])
    if profile not in PLAN_PROFILES:
        raise ValidationError(ui(
            f"plan.profile must be one of {', '.join(PLAN_PROFILES)}; got {profile!r}",
            f"plan.profile 必须是 {' / '.join(PLAN_PROFILES)} 之一(非法值 {profile!r})"))
    return {"profile": profile, **{
        key: _non_negative_int("plan", key, raw.get(key, DEFAULT_PLAN[key]), 1)
        for key in ("light_max_nodes", "light_max_business_actions")}}


def validate_node_nits(value) -> str:
    if value not in NODE_NITS_MODES:
        raise ValidationError(ui(
            f"review.node_nits must be one of {', '.join(NODE_NITS_MODES)}; got {value!r}. "
            "`accept` merges a develop node that passed with nits; `decide` stops for `omac node accept-nits`.",
            f"review.node_nits 必须是 {' / '.join(NODE_NITS_MODES)} 之一(非法值 {value!r})。"
            "accept 让带 nits 通过的 develop 节点直接合并;decide 则停下等 `omac node accept-nits`。"))
    return value


def resolve_hold_live(config: dict) -> bool:
    """解析 dispatch.hold_live(布尔,缺省 false);非法值 fail-closed。"""
    raw = get_value(config, "dispatch")
    if raw is None:
        return False
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"dispatch must be a YAML mapping; got {type(raw).__name__}",
            f"dispatch 配置应为 YAML 映射,got {type(raw).__name__}"))
    return validate_hold_live(raw.get("hold_live", False))


def validate_hold_live(value) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(ui(
            f"dispatch.hold_live must be true or false; got {type(value).__name__}({value!r})",
            f"dispatch.hold_live 必须为布尔值 true/false,got {type(value).__name__}({value!r})"))
    return value
def resolve_defects(config: dict, node_count: int) -> dict:
    """解析 defects 块(auto_fix / per_reporter / max_auto_fixes / per_suspected);``auto`` 的全局上限按节点数折算成整数;非法值 fail-closed。"""
    raw = get_value(config, "defects")
    if raw is not None and not isinstance(raw, dict):
        raise ValidationError(ui(
            f"defects must be a YAML mapping; got {type(raw).__name__}",
            f"defects 配置应为 YAML 映射,got {type(raw).__name__}"))
    resolved = {**DEFAULT_DEFECTS, **(raw or {})}
    if resolved["auto_fix"] not in DEFECT_AUTO_FIX_MODES:
        raise ValidationError(ui(
            f"defects.auto_fix must be one of {', '.join(DEFECT_AUTO_FIX_MODES)}; got {resolved['auto_fix']!r}",
            f"defects.auto_fix 必须是 {' / '.join(DEFECT_AUTO_FIX_MODES)} 之一(非法值 {resolved['auto_fix']!r})"))
    if resolved["max_auto_fixes"] == "auto":
        resolved["max_auto_fixes"] = max(5, -(-node_count * 15 // 100))
    for key in ("per_reporter", "max_auto_fixes", "per_suspected"):
        value = resolved[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(ui(
                f"defects.{key} must be an integer >= 0{' or auto' if key == 'max_auto_fixes' else ''}; got {value!r}",
                f"defects.{key} 必须是 >= 0 的整数{'(或 auto)' if key == 'max_auto_fixes' else ''},非法值 {value!r}"))
    return resolved


def resolve_reconcile(config: dict) -> dict:
    """Resolve the P3 reconcile audit schedule and reject unsafe values.

    Both settings are positive integers. A bad value cannot silently defer a
    full audit, so validation fails closed before a runner tick starts.
    """
    raw = get_value(config, "reconcile")
    if raw is None:
        return dict(DEFAULT_RECONCILE)
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"reconcile must be a YAML mapping; got {type(raw).__name__}",
            f"reconcile 配置应为 YAML 映射,got {type(raw).__name__}"))
    resolved = dict(DEFAULT_RECONCILE)
    for key in DEFAULT_RECONCILE:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(ui(
                f"reconcile.{key} must be an integer; got "
                f"{type(value).__name__}({value!r})",
                f"reconcile.{key} 必须为整数,got {type(value).__name__}({value!r})"))
        if value < 1:
            raise ValidationError(ui(
                f"reconcile.{key} must be >= 1; got {value}",
                f"reconcile.{key} 必须 >= 1(非法值 {value})"))
        resolved[key] = value
    return resolved


def resolve_workflow(config: dict) -> dict:
    """解析 workflow 块:项目级流程策略,缺省保持历史行为。"""
    raw = get_value(config, "workflow")
    if raw is None:
        return dict(DEFAULT_WORKFLOW)
    if not isinstance(raw, dict):
        raise ValidationError(ui(
            f"workflow must be a YAML mapping; got {type(raw).__name__}",
            f"workflow 配置应为 YAML 映射,got {type(raw).__name__}"))
    resolved = dict(DEFAULT_WORKFLOW)
    for key in DEFAULT_WORKFLOW:
        if key not in raw:
            continue
        val = raw[key]
        if not isinstance(val, bool):
            raise ValidationError(ui(
                f"workflow.{key} must be true or false; got {type(val).__name__}({val!r})",
                f"workflow.{key} 必须为布尔值 true/false,got {type(val).__name__}({val!r})"))
        resolved[key] = val
    return resolved


def resolve_engine_settings(
    config: dict, *, engine: str | None = None,
    workspace: str | None = None, project: str | None = None,
) -> tuple[str, str, str | None]:
    """按「config.yaml < env < 命令行参数」解析 (engine_type, workspace_id, project_id)。

    engine / workspace 必须有值,否则 ValidationError(报错即教学:告知三种给法)。
    project 是 **multica 引擎的必填项**(issue 必须归入一个 project,不 fallback 到
    workspace 裸建):multica 下缺 project 即 ValidationError → exit 5;
    """
    engine_type = engine or os.environ.get(ENV_ENGINE) or config.get("engine")
    workspace_id = workspace or os.environ.get(ENV_WORKSPACE) or config.get("workspace")
    project_id = project or os.environ.get(ENV_PROJECT) or config.get("project")
    if not engine_type:
        raise ValidationError(ui(
            "Engine type is missing. Set config.yaml engine, "
            f"environment variable {ENV_ENGINE}, or --engine.",
            "未指定引擎类型 —— 三种给法任选:config.yaml 的 engine 字段 / "
            f"环境变量 {ENV_ENGINE} / 命令行 --engine"))
    if not workspace_id:
        raise ValidationError(ui(
            "Workspace is missing. Set config.yaml workspace, "
            f"environment variable {ENV_WORKSPACE}, or --workspace.",
            "未指定 workspace —— 三种给法任选:config.yaml 的 workspace 字段 / "
            f"环境变量 {ENV_WORKSPACE} / 命令行 --workspace"))
    if engine_type == "multica" and not project_id:
        raise ValidationError(ui(
            "The multica engine requires a project. Set config.yaml project, "
            f"environment variable {ENV_PROJECT}, or --project; or run `omac init` "
            "to choose or create one.",
            "multica 引擎必须指定 project(issue 归入该 project,不裸建于 workspace)"
            " —— 三种给法任选:config.yaml 的 project 字段 / "
            f"环境变量 {ENV_PROJECT} / 命令行 --project;"
            "或运行 `omac init` 选择已有 project / 新建一个(自动登记当前 repo 到 workspace)"))
    return engine_type, workspace_id, project_id


def _validate_git_token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(ui(
            f"{field} must be a non-empty string; got {value!r}",
            f"{field} 必须是非空字符串,got {value!r}"))
    cleaned = value.strip()
    bad = (
        cleaned.startswith("-")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.endswith(".")
        or cleaned.endswith(".lock")
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        or any(tok in cleaned for tok in ("..", "@{", "\\", "~", "^", ":", "?", "*", "[", "//"))
    )
    if bad:
        raise ValidationError(ui(
            f"{field} is not a valid git name: {value!r}",
            f"{field} 不是合法的 git 名称: {value!r}"))
    return cleaned


def resolve_base_branch(config: dict | None = None) -> str:
    """解析基线分支: ``OMAC_BASE_BRANCH`` > ``base_branch`` / ``git.base_branch`` > ``main``。"""
    cfg = config or {}
    env_branch = os.environ.get(ENV_BASE_BRANCH)
    if env_branch is not None and env_branch.strip():
        return _validate_git_token(env_branch, ENV_BASE_BRANCH)
    top = cfg.get("base_branch")
    git_block = cfg.get("git")
    if git_block is not None and not isinstance(git_block, dict):
        raise ValidationError(ui(
            f"git must be a YAML mapping; got {type(git_block).__name__}",
            f"git 配置应为 YAML 映射,got {type(git_block).__name__}"))
    nested = git_block.get("base_branch") if isinstance(git_block, dict) else None
    top_clean = _validate_git_token(top, "base_branch") if top is not None else None
    nested_clean = _validate_git_token(nested, "git.base_branch") if nested is not None else None
    if top_clean and nested_clean and top_clean != nested_clean:
        raise ValidationError(ui(
            f"Conflicting base_branch ({top_clean!r}) and git.base_branch ({nested_clean!r}); set only one.",
            f"base_branch ({top_clean!r}) 与 git.base_branch ({nested_clean!r}) 冲突,请只保留一个。"))
    return top_clean or nested_clean or DEFAULT_BASE_BRANCH


def resolve_code_host(config: dict | None = None) -> dict[str, str]:
    """解析 code_host 配置:支持 ``github``(默认) / ``git`` 或映射 ``{type, remote, merge_strategy}``。"""
    cfg = config or {}
    raw = cfg.get("code_host")
    git_block = cfg.get("git")
    if git_block is not None and not isinstance(git_block, dict):
        raise ValidationError(ui(
            f"git must be a YAML mapping; got {type(git_block).__name__}",
            f"git 配置应为 YAML 映射,got {type(git_block).__name__}"))

    resolved = dict(DEFAULT_CODE_HOST)
    if isinstance(git_block, dict) and git_block.get("remote") is not None:
        resolved["remote"] = _validate_git_token(git_block["remote"], "git.remote")

    if isinstance(raw, str):
        resolved["type"] = raw.strip().lower()
    elif isinstance(raw, dict):
        if raw.get("type") is not None:
            if not isinstance(raw["type"], str):
                raise ValidationError(ui(
                    f"code_host.type must be a string; got {type(raw['type']).__name__}",
                    f"code_host.type 必须是字符串,got {type(raw['type']).__name__}"))
            resolved["type"] = raw["type"].strip().lower()
        if raw.get("remote") is not None:
            resolved["remote"] = _validate_git_token(raw["remote"], "code_host.remote")
        if raw.get("merge_strategy") is not None:
            strategy = raw["merge_strategy"]
            if not isinstance(strategy, str) or strategy.strip().lower() not in GIT_MERGE_STRATEGIES:
                raise ValidationError(ui(
                    f"code_host.merge_strategy must be one of {', '.join(GIT_MERGE_STRATEGIES)}; got {strategy!r}",
                    f"code_host.merge_strategy 必须是 {' / '.join(GIT_MERGE_STRATEGIES)} 之一,got {strategy!r}"))
            resolved["merge_strategy"] = strategy.strip().lower()
    elif raw is not None:
        raise ValidationError(ui(
            f"code_host must be a string ({', '.join(CODE_HOST_TYPES)}) or YAML mapping; got {type(raw).__name__}",
            f"code_host 必须是字符串({' / '.join(CODE_HOST_TYPES)})或 YAML 映射,got {type(raw).__name__}"))

    env_type = os.environ.get(ENV_CODE_HOST)
    if env_type is not None and env_type.strip():
        resolved["type"] = env_type.strip().lower()

    if resolved["type"] not in CODE_HOST_TYPES:
        raise ValidationError(ui(
            f"code_host must be one of {', '.join(CODE_HOST_TYPES)}; got {resolved['type']!r}",
            f"code_host 必须是 {' / '.join(CODE_HOST_TYPES)} 之一,got {resolved['type']!r}"))
    return resolved


def _has_github_workflow(root: str | os.PathLike = ".") -> bool:
    workflows = Path(root) / ".github" / "workflows"
    if not workflows.is_dir():
        return False
    return any(workflows.glob("*.yml")) or any(workflows.glob("*.yaml"))


def get_ci_config(config: dict, root: str | os.PathLike = ".") -> dict | None:
    """返回 ci 配置块;未显式配置时按 code_host 与 .github/workflows 自动判断。

    docs/design/README.md §6/§7.3:ci 可选。显式 check_command 最高优先级;未配置时,
    code_host=git 不自动触发 gh pr checks(返回 None 跳过 CI);code_host=github 且仓库存在
    GitHub Actions workflow 时默认用 gh pr checks,否则跳过 CI。
    check_command 是带 {pr_url} 占位的模板命令,subprocess 执行,退出码即结论。
    可选 pending_exit_code:命令以该退出码结束表示"检查仍在进行",节点留在原处、下一轮再观察
    (timeout_minutes 从首次 pending 起算);不配置则命令是阻塞式的,退出码只有通过/失败两种。
    """
    ci = config.get("ci")
    if isinstance(ci, dict) and ci.get("check_command"):
        return ci
    if resolve_code_host(config)["type"] == "git":
        return None
    if not _has_github_workflow(root):
        return None
    timeout = ci.get("timeout_minutes", 30) if isinstance(ci, dict) else 30
    return {
        "check_command": DEFAULT_GITHUB_CHECK_COMMAND,
        "pending_exit_code": DEFAULT_GITHUB_PENDING_EXIT_CODE,
        "timeout_minutes": timeout,
    }


def get_merge_config(config: dict) -> dict | None:
    """返回 merge 配置块;显式 command 最高优先级,否则按 code_host 选择默认合并方式。

    docs/design/README.md §7.3:reviewer pass 后应进入自动合并门。显式 command 最高优先级;
    code_host=github 未配置时使用 GitHub CLI 默认命令;code_host=git 未配置时返回空 command,
    由 GitCodeHost 在隔离 worktree 中执行干净的 Git 合并。命令退出码仅表示请求结果；
    合入结论必须由引擎随后观察远端状态。
    """
    merge = config.get("merge")
    if isinstance(merge, dict) and merge.get("command"):
        return merge
    timeout = merge.get("timeout_minutes", 30) if isinstance(merge, dict) else 30
    if resolve_code_host(config)["type"] == "git":
        return {"command": "", "timeout_minutes": timeout}
    return {"command": DEFAULT_GITHUB_MERGE_COMMAND, "timeout_minutes": timeout}
