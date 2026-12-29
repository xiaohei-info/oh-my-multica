<!-- apa:managed rev=rev_1d9c61e715876c7b hash=20191a24aac1695d622c88a64c16e505e52f447bede5cf27dca7a8efd85a324c -->
<!-- apa:notice 本文件由 APA 渲染，不要手改；请修改项目规范 -->

# AGENTS.md — oh-my-multica（omac）工程架构语言

任何在本仓库开发的 Agent，动手前先读完本文件。本文件规定统一的架构词汇、边界和规则：
只读它也不应犯架构错误。设计的"为什么"见 [`docs/design/README.md`](docs/design/README.md)
（下文写作"设计 §N"，代码注释按同一编号引用）。两者冲突时以代码与 CI 守护为准，并在 §7 登记。

标注 **（CI 强制）** 的规则由 `lint-imports`（`pyproject.toml` 中的 contracts）或
`tests/test_architecture.py` + `tests/_support/arch_rules.py` 检查；其余是评审要求。

---

## 1. 项目定位

`omac`（PyPI 包名 `oh-my-multica`，CLI `omac`）是建在 Multica 之上的**通用软件交付控制层**。
它面向用"多个 Coding Agent"交付软件的团队和上层 Agent：把一个目标规划成节点 DAG，
经工作项平台把每个节点派给 Agent，收集结果，用机器检查与独立评审把关，合并，
循环到 DAG 收敛且验收文档通过。它要解决的是：Agent 能写代码，但需求漂移、自审自放行、
"测试通过"只是一句话、长时间循环悄悄停住且不可恢复。

**非目标**

- 不是 Agent 运行时，也不是任务平台：Agent 的执行、排队、机器管理归 Multica。
- 不在产品里写项目策略或单次事故修复：`src/omac` 只放对所有项目都成立的通用机制（硬规则 4）。
- Agent 不决定控制流：下一步做什么由确定性代码决定（§5.5）。
- Web 不提供写操作（只读看板）。
- 不读写 1.x 单文件 manifest；不提供 `mock` 引擎（2.0 已删除）。

## 2. 业务模型

### 2.1 核心实体

| 实体 | 是什么 | 位置 | 谁拥有 / 谁能改 |
|---|---|---|---|
| 配置 Config | 引擎、workspace、project、角色、重试预算等 | `.omac/config.yaml`，`core/config.py` | 人（`omac init`、`omac config set`）；优先级 文件 < `OMAC_*` 环境变量 < 命令行参数 |
| Manifest（DAG） | `meta` + 节点定义 | `.omac/<name>.yaml`，`core/manifest.py::Manifest` | 只在 plan / amendment 时由 omac 改写 |
| 节点 Node | 定义（`id`、`worker`、`blocked_by`、`reviewer`、`gate`、`contract`…）+ 运行时状态 | `core/manifest.py::Node` | 定义见上；运行时状态**只由 omac Loop 写**（单写者锁） |
| DAG 状态文件 | DAG 级运行时事实（上游缺陷账本 `defects`、`pending_human_amendment`、`dispatch.hold_live` 已自动挂起过的节点 `auto_held`），不属于定义，不进定义摘要 | `.omac/<name>.state/_dag.yaml`（`Manifest.dag_state`） | omac Loop（经 `SetDagFact`） |
| 节点状态文件 | 每节点的运行时事实：`work_item_id`、`status`、`merged`、`merged_at`、`merge_request_state`、`recovery_marker`，挂起节点的 `held`、`hold_reason`，最近一次 `node retry --note` 的 `retry_note`，以及带待路由缺陷报告的 `defect_pending` | `.omac/<name>.state/<node>.yaml`（`_RUNTIME_KEYS`） | omac Loop |
| 契约 Contract | 目标、验收、非目标、验证命令、集成门、`pr_base`、覆盖率门，以及 3.0 的接口声明（制品的 `provides` / `requires`、`registers`）、`requirement_refs`、`defect_refs`（均可缺省，缺省不序列化） | `core/manifest.py::Contract`，派单时下发到工作项 | orchestrator 产出，经评审与 lint |
| 工作项 Work item | 平台上的一个 issue，承载一个完整阶段（产出、评审、回退往返都在同一条上） | `core/workitem.py::WorkItem` | omac 只经 `apply` 写；Agent 只经 `omac work submit|block` 提交 |
| 任务类型 TaskKind | `plan`、`acceptance`、`decompose`、`amendment`、`develop`、`final-acceptance` | `core/taskmeta.py` | — |
| 任务阶段 TaskPhase | `authoring`、`review`、`confirmation`（评审是阶段，不是独立 issue） | `core/taskmeta.py` | omac |
| Run | Agent 在平台上的一次执行 | `core/workitem.py::AgentRunObservation`，`engines/runtime.py` | 平台；omac 只 `wake` / `cancel` / 观察 |
| 拉取请求 Pull request | Worker 的代码交付 | `engines/codehost.py::CodeHost` | Worker 开 PR；合并只由 omac 经 `RequestMerge` 发起 |
| 证据 Evidence | verification、review report、verdict、验收结果；有 schema | `core/evidence.py` | Agent 产出；omac 校验 |
| 评审结论 Verdict | `pass` / `pass-with-nits` / `reject`，只对其 subject digest 有效 | `core/evidence.py` | Reviewer（不能是产出者本人） |
| 验收文档 | 业务流与证明它们的证据；v3 增加 `requirements`（含 `technical` 需求，由节点 `requirement_refs` 认领） | `.omac/<name>.acceptance.yaml`，`core/acceptance*.py`，`core/requirements.py` | planner 产出；acceptor 执行 |
| 修订 Amendment | 运行中改 DAG：绑定基线 manifest digest 的已评审提案 + 账本；另有**系统 amendment**（上游缺陷回流 / 最终验收增量）：代码按固定白名单生成，不经 Agent 评审与人工确认 | `core/amendment.py`，`pipeline/amendment.py`，`pipeline/defects.py` | `omac dag amend propose|accept`；系统 amendment 只在持锁的 `dag run|tick` 进程里、两轮 tick 之间应用 |
| 机制角色 | `planner`、`orchestrator`、`worker`、`reviewer`、`acceptor`（`pipeline/dispatch.py::KIND_ROLE`） | `src/omac/guide/roles/` | 配置在 `roles` 中映射到具体 Agent |
| Agent 模板 | 通用能力画像（architect、backend-eng…），**不是**机制角色 | `src/omac/agents/`，`cli/agent_templates.py` | `omac init` 用它创建 Agent |

关系：一个 Manifest 有多个 Node；`blocked_by` 构成 DAG。一个 Node 对应至多一个当前工作项
（`work_item_id`）；一个工作项有多个 Run，按 Kind × Phase 自描述；develop 工作项关联一个 PR。

### 2.2 节点状态机（manifest 侧，`Node.status`）

```
todo ──派单──► in_progress ──(配置了 CI)──► ci_check ──► in_review ──pass──► merging ──观察到 MERGED──► done
                   ▲                          │ CI 失败          │ reject              │ 合并冲突
                   └──────── 回到 Worker（retry.ci / retry.review / retry.merge / retry.worker，有界计数）
任何进行中状态 ── 预算耗尽 / 结果未知 / 漂移 / 上游失败连坐 ──► blocked ──► exit 20
blocked ── omac node retry ──► todo        blocked ── omac node abandon ──► abandoned
blocked / in_review ── omac node accept ──► done        上游修复后被连坐的下游 ──► todo（unblock）
```

- **状态分类只在 `core/graph.py` 定义**：`RUNNING`（`in_progress`、`ci_check`、`in_review`、`merging`）、
  `NEEDS_DECISION`（`blocked`、`failed`）、`SATISFIED`（`done`、`abandoned`）；其余是 `todo`。不要在别处另建状态集合。
- develop 节点的 `pass-with-nits` 默认视为 `pass`（`review.node_nits: accept`，nits 留在评审报告）；配置为 `decide` 才停在
  `blocked` 等 `omac node accept-nits`。判定只在 `pipeline/decide_review.py::decide_verdict_path`；plan 阶段与 amendment 恒传
  `nits_accepted=False`（§2.3）。节点停在待决策时，只有其传递下游被标 `blocked`（`loop._mark_downstream_blocked`），其余分支继续派发，
  无进行中节点时才 exit 20。
- **就绪节点**：`status == todo`、未被挂起且每个 `blocked_by` 都属于 `SATISFIED`（`graph.ready_nodes`）。
  挂起（`omac node hold|release`）是 `todo` 节点上的 `held` 标记，不是状态：只有 `todo` 能挂起（判定表 `pipeline/decide_hold.py`），
  不派发、不满足下游（不 cascade）、无关分支照常推进；无进行中、无待决策、仍有挂起节点时 tick 状态为 `held`，`dag run|tick` exit 20，
  报告 `held_nodes` + `omac node release` 命令。与 `abandon` 不同，挂起不会放行下游。
- **DAG 收敛**：没有 `RUNNING` 与 `NEEDS_DECISION` 节点。`blocked` 可经 `omac node retry` 回到 `todo`，不是终态。
- 平台映射：`pipeline/delivery.py::MANIFEST_TO_PLATFORM_STATUS`（`ci_check→IN_PROGRESS`，`merging→IN_REVIEW`）；
  平台侧 `WorkItemStatus` 为 `TODO/IN_PROGRESS/IN_REVIEW/DONE/FAILED/BLOCKED`。`abandoned` 只存在于 manifest
  （`omac node abandon` 写入，reconcile 跳过）；`failed` 只从平台映射进来；平台的 `cancelled` 被适配器映射为 `BLOCKED`。
- 合并子状态机 `merge_request_state`：`None → intent → requested →` 观察到 PR MERGED（写 `merged`、`merged_at`）。
  `intent` 之后绝不发第二次合并请求；结果未知则 blocked，由 `omac node retry` 显式决定。
- 写节点状态的只有 Loop 和人的显式决策命令（`omac node retry|abandon|accept|accept-nits`）。新增的 manifest 写一律是
  Plan 里的 `SetNode` + `SaveState`；存量直接写（`set_node`、`save_manifest`）由 `MANIFEST_WRITE_BASELINE` 锁定，只减不增（§3.4）。

### 2.3 编写型任务（plan / acceptance / decompose / amendment）的阶段机

`pipeline/decide_task.py`：显式转移表 `(Stage, Fact) → (下一 Stage, effects)`，
终态只有 `STOPPED` 与 `DONE`；`OPEN → PRODUCE → MACHINE_GATE → REVIEW_* → … → DONE`，
预算用尽走 `MACHINE_GATE → BLOCK_BUDGET → STOPPED`；`pass-with-nits` 走 `REVIEW_VERDICT → STOPPED`（等 `plan accept-nits`
或 `plan continue-review`），不自动返工。改动任何一行都要同步 `tests/test_decide_task.py`。

阶段机里没有等人的阻塞轮询：人机确认门也是一种停止（`FINISH → STOPPED`，`confirmation-required`，放行命令
`plan confirm [--reject --reason]`）；仅剩的等待是等 Agent Run 收尾。

表外的三件事收在 `pipeline/decide_stop.py`：停止原因与放行命令（`StopReason`、`STOP_RELEASES`、`build_stop`、
`render_release`、`decide_release`）、已停止 issue 的恢复分类（`classify_resume`）。exit 20 报告里的 `next_action`
只能由 `render_release` 生成，`tests/test_decide_task.py` 用真实 argparse 解析每条放行命令。

### 2.4 端到端流程

1. **init**：`omac init` 写配置，选择或创建平台 project，可选地从 `src/omac/agents/` 模板创建 Agent。
2. **plan**：`omac plan create|confirm|resume` 依次跑 plan（设计）→ acceptance（验收文档）→ decompose（manifest），
   每步都是"产出 → 机器门 → 有界评审"；`workflow.human_in_loop` 为真时等人确认；最后一起提交 manifest 与验收文档。
   `--doc` 跳过 planner：OMAC 把设计来源集合（目录为其清单；单文件为正文 + 路径 + revision + 同目录清单，须已提交并推送）发布到已完成的来源 issue（`doc-<plan_id>`，kind 为 `plan`，不指派 Agent），后续阶段照常经 source refs 引用。流水线形态记在来源 issue 的 `plan_profile` 上，`plan resume --plan-id` 不再需要形态参数。
3. **dag run / tick**（一轮 tick）：
   `reconcile → 结果收集（collect_results）→ 证据 / CI / 合并门 → 就绪节点 → 派单 → 收敛或 exit 20`。
   `dag run` 循环 tick；`dag tick` 只跑一轮（exit 0/10/20）。每轮先观察平台与 manifest，再决策。
   `dag run --wait-decisions` 在无进行中节点且有待决策项时放开写锁等待人处理（每个 `decision_key` 通知一次），
   而不是 exit 20；只读的 `dag decisions` / `dag followups` 列出在等的决策与已合并节点的建议项。
   两轮 tick 之间，持锁的进程把 Worker / Reviewer 上报的上游缺陷路由成系统 amendment（`pipeline/defects.py`）。
4. **Agent 侧**：`omac work show <issue>`（实例事实包 + `guide_refs`）→ 干活 → `omac work submit <issue> …`；
   需要人决策时 `omac work block`；读上游交付用 `omac work read`。
5. **交接**：Worker → Reviewer 由持久化意图串起（`worker_handoff`、`reviewer_run_baseline`、`delivery_identity`）；
   Run、验证附件、PR head 三者对齐才算一次交付；reject 后必须移动 PR head。submit 记录当时的 PR head，
   submit 之后再推送会使交付作废（作废交付，§4），节点退回 Worker；返工中、尚未重新 submit 时不做这项比对。
   作者提交后其 Run 还要过一会儿才结束：Reviewer 派发先观察（`decide_reviewer.prior_run_active`），其他 agent 的 direct Run 未结束就等待，
   plan 流水线按 poll 节奏等，Loop 留给后续 tick；此时不指派、不算错误、不耗预算。
   Reviewer 提交后同理：plan 流水线把工作项退回作者前，等该工作项上所有 direct Run 结束（`tasks._wait_for_runs_to_end`）；
   Loop 的 Worker 交接在其他 agent 的 direct Run 未结束时留给后续 tick（`loop._dispatch_worker_handoff_locked`）。
6. **验收与修订**：DAG 收敛且需要验收时，acceptor 按验收文档跑外层循环（`acceptance.max_rounds`，与 `retry` 无关）；
   失败流产生增量拆解并入 manifest。运行中改 DAG 用 `omac dag amend propose|accept`。

## 3. 系统架构

### 3.1 分层图

```
 人 / 脚本 / 上层 Agent                         Coding Agent（在平台 Run 内）
   │ omac <noun> <verb>      omac web             │ omac work show|read|submit|block
   ▼                           ▼                  ▼
 web ─────────────────────► cli（组装根：参数解析、退出码、engine_from_config）
                               ▼
                           pipeline（Loop：decide_* 纯决策 → Plan[Effect] → apply 执行）
                               ▼
                           engines（端口 WorkItemStore / AgentRuntime / CodeHost；适配器 multica / github）
                               │                     └──► Multica 平台（multica CLI、curl 兜底）、GitHub（gh）
                               ▼
                           core（领域模型、manifest I/O、校验、证据、图、gitsync）──► 本地 git、.omac/
                               ▼
                           guide（打包指南）→ i18n → errors
```

### 3.2 依赖方向（CI 强制）

只能向下依赖：`web → cli → pipeline → engines → core → guide → i18n → errors`（除包入口 `omac/__init__.py`、`__main__.py` 外，`src/omac` 下每个模块都属于某一层）。

- 函数级（惰性）import 同样计入；不能用惰性 import 绕过分层，要把代码挪到正确的层。
- 具体适配器 `omac.engines.multica`、`omac.engines.github` 只能被 `engines` 工厂导入（contract `adapters-via-factory`）。
- CLI 只通过 `engines.engine_from_config` 组装引擎；`create_engine` 只在 `engines/` 内调用（规则 `engine_assembly`）。
- 永久例外只有两条：import 方向上 `omac.cli.commands.web -> omac.web.server`（`omac web` 启动服务）；端口写方向上
  `cli/commands/init_cmd.py`（交互式向导直接创建 project 与 Agent，`EFFECT_EXEMPT`）。`ignore_imports` 基线只能缩小，目前为空。
- `decide_*` 模块不得 import `omac.engines` 或 `subprocess`（`decide_imports`）。

### 3.3 模块职责与边界

| 模块 | 职责 | 边界（不能做） |
|---|---|---|
| `web/`（`api.py`、`server.py`、`static/`） | 只读看板；路由解析参数、调用命令函数（如 `dag list`、`dag snapshot`）、原样返回 JSON | 不读 manifest、不调引擎、不转换数据、不吞异常 |
| `cli/`（`main.py`、`commands/<noun>.py`、`exit_codes.py`、`output.py`、`agent_templates.py`） | 名词-动词命令树、参数校验、退出码、组装引擎、发现内置 Agent 模板 | `sys.exit` 只在 `cli/main.py`；不直接写端口（`init_cmd.py` 向导除外） |
| `pipeline/` | Loop：reconcile、结果收集、门、派单、交付、验收、plan、amendment、显式阶段恢复（`stage_recovery.py`） | 端口写只在 `apply.py`；不执行平台 CLI |
| `pipeline/decide_*.py` | 纯决策：`Observation` 进，`Plan` 出 | 无 I/O，不碰引擎与子进程 |
| `pipeline/apply.py` | 唯一把 Effect 变成端口调用的地方 | 不重试、不吞异常 |
| `engines/store.py`、`runtime.py`、`codehost.py` | 三个端口（抽象接口，措辞平台中立） | 不写平台专有说明 |
| `engines/multica.py`、`github.py` | 适配器：唯一执行平台 CLI、解析平台输出的地方 | 不含业务决策 |
| `engines/models.py` | 引擎层数据类型（`EngineConfig`、`AgentInfo`…），不是端口 | — |
| `core/` | 领域模型、manifest I/O 与锁、lint、证据 schema、图算法与状态分类、git 状态同步、日志 | 不知道任何平台，不调用端口写方法；需要写入的流程由 pipeline 注入写函数（如 `apply_amendment(recover=...)`） |
| `i18n.py` | `ui(english, chinese)`、`t(key)`、语言解析（默认英文） | — |
| `errors.py` | `OmacError` 层级，与退出码一一对应 | — |
| `guide/`、`agents/` | 打包的、机器消费的双语指南与 Agent 模板（`guide` 是分层中的一层，只依赖 `i18n`） | 只写机制（交什么、什么格式），不写项目策略 |

### 3.4 Observation → Plan → apply

决策函数读冻结的 `Observation`，返回 `Plan`（有序的冻结 `Effect` 元组 + 结果名）；
外壳"读 → 决策 → `apply(plan, ports, state)`"，一次一个效果、严格按序、每个效果一个结果。可检验的规则：

- 端口写只在 `pipeline/apply.py`（`inline_effects` 扫描整个 `src/omac`，适配器与 `init_cmd.py` 除外；写方法清单是
  `arch_rules.WRITE_METHODS`）。
- 新的决策与状态转移用 `Observation → Plan → apply`；与端口写交错、或结果可能未知的 manifest 写，必须作为
  `SetNode` + `SaveState` 放进同一个 Plan（`RequestMerge` 前的意图由 `validate_plan` 强制）。
- 存量直接 manifest 写的每文件次数记在 `tests/test_architecture.py::MANIFEST_WRITE_BASELINE`，新增即 CI 失败，删减时同步调低。

| Effect | 端口 |
|---|---|
| `UpdateStatus`、`UpdateMetadata`、`AddComment`、`Assign`、`ClearAssignment`、`ResetReview`、`PrepareReviewCycle`、`CreateWorkItem`、`SetNodeContract`、`SetAuthoringIdentity`、`NormalizeConfirmedMerge`、`RestoreAuthoringGeneration` | `WorkItemStore` |
| `Wake`、`AcknowledgeAssignment`、`DispatchReviewer`、`CancelRun` | `AgentRuntime` |
| `RequestMerge` | `CodeHost` |
| `SetNode`、`SetDagFact`、`SaveState` | manifest（先内存，再原子落盘） |

一个决策若中间必须插一次读取，就在读取处拆成两次 `apply`；读取是显式阶段，不能藏进 Effect（设计 §7.3.1）。
Worker/Reviewer 交接检查点是守护协议：每次 `apply` 只带一个效果，之后做一次可中止交接的控制读取。
DAG 级事实（审计计划、缺陷账本、`pending_human_amendment`、`auto_held`）只经 `SetDagFact` + `SaveState` 写入。缺陷回流的系统 amendment
按"意图（账本 `applying`，已落盘）→ 系统 amendment 文件 → `apply_amendment` → 重载 → `fixing`"的顺序推进，崩溃后续完或撤销意图，
不重放（`pipeline/defects.py`；这是 §5.4"意图先于效果"在 amendment 上的应用）。

### 3.5 外部系统的唯一接入点

| 外部系统 | 唯一接入点 |
|---|---|
| Multica（工作项、Run、Agent、附件） | `engines/multica.py`（`multica` CLI；精确 UUID 的 `curl` 只作有文档说明的兜底） |
| GitHub / 代码托管（PR 观察、检查、合并） | `engines/github.py`；配置的 `ci.check_command`、`merge.command` 只在 `CodeHost` 内执行 |
| 本地 git | `core/gitsync.py`、`core/repository_files.py`，以及白名单中的 `pipeline/plan.py`、`cli/commands/init_cmd.py` |
| `bash -n`（命令语法预检） | `core/review_preflight.py` |

子进程白名单是 `tests/_support/arch_rules.py::SUBPROCESS_ALLOWED`；平台 CLI（`multica`、`gh`、`curl`）只允许在 `engines/` 内（CI 强制）。

### 3.6 数据与状态存放

| 数据 | 位置 | 规则 |
|---|---|---|
| 配置 | `.omac/config.yaml`（提交到 git） | 派单前自动同步到 main |
| DAG 定义 | `.omac/<name>.yaml`（git） | 只在 plan / amendment 时变化；`meta` 中未知键原样保留 |
| 节点运行时状态 | `.omac/<name>.state/<node>.yaml`（git） | 首行 `# sha256: <正文摘要>`；单文件 ≤ 64 KiB；增量原子写 |
| DAG 运行时状态 | `.omac/<name>.state/_dag.yaml`（git） | 同上；`_` 开头不会与节点 id 冲突；tick 开始时若定义文件被外部改动则先重载；`meta.omac_schema` 高于本版本即拒读 |
| 验收文档 | `.omac/<name>.acceptance.yaml`（git） | 与 manifest 一起提交 |
| 效果意图、交接、verdict、证据 | 平台工作项的 metadata 与附件 | 大载荷存附件，manifest 只留引用 + 摘要 |
| 系统 amendment 文件 | `.omac/<name>.system-amendment.yaml`（本机，不进 git 同步） | 缺陷回流时由代码生成，应用后失效；换机器续跑时没有文件的意图会被撤销并重新路由 |
| manifest 写锁 | `$TMPDIR/omac-manifest-<hash>.lock`（`fcntl.flock`） | 本机单写者；`dag run --wait-decisions` 等待期间不持锁 |
| 本机运行时数据 | `$TMPDIR/omac-<name>-<hash>.json`（`core/manifest.py::local_runtime_file`，不进 git） | 易变的运维数据（`reconcile-audit` 全量审计排程）；可能丢失，读到缺失或损坏一律按"未知"处理（如强制一次全量审计） |
| 多机同步 | `origin/main`（`core/gitsync.py`） | tick 后只在 git 跟踪的文件有实质变化时提交并推送；不同机器推进不同节点，改不同文件 |

## 4. 统一架构词汇表

代码标识符、错误信息、指南、提示词、测试名和文档都必须用下列术语，**不允许同义异名**。
"终态""收敛""决策"必须带限定词使用；节点状态不说"终态"，用进行中 / 待决策 / 满足依赖。

| 术语（中 / 英） | 定义 | 代码对应 |
|---|---|---|
| Loop / 交付循环 | 确定性控制流：观察 → 决策 → 执行，直到收敛或需要决策 | `pipeline/loop.py`、`cli/commands/dag.py` |
| tick / 一轮 | Loop 的一次完整推进 | `omac dag tick`、`loop.py` |
| reconcile / 对账 | 读进行中节点与平台事实，修复 manifest/平台漂移；低频全量审计 | `loop.py`、`pipeline/reconcile_audit.py` |
| 结果收集 / result collection | 逐个推进进行中节点、收回其结果 | `loop.py::collect_results`（禁用 harvest） |
| 进行中节点 / running nodes | 状态属于 `RUNNING`（`in_progress`、`ci_check`、`in_review`、`merging`）的节点 | `core/graph.py::RUNNING`、`running_nodes()`（禁用 in-flight、在飞） |
| 待决策节点 / needs-decision nodes | 状态属于 `NEEDS_DECISION`（`blocked`、`failed`）的节点；不是终态 | `core/graph.py::NEEDS_DECISION` |
| 就绪节点 / ready nodes | `todo`、未挂起且所有上游属于 `SATISFIED`（`done`、`abandoned`） | `core/graph.py::ready_nodes`（禁用 frontier） |
| 挂起 / hold | 人对 `todo` 节点的显式暂停：不派发、下游保持未满足；`omac node release` 取消 | `Node.held`、`pipeline/decide_hold.py`、`core/graph.py::held_nodes` |
| DAG 收敛 / DAG converged | 没有进行中节点与待决策节点 | 退出码 0；`decide_loop.decide_tick_state`、`EVT_CONVERGED` |
| 评审收敛 / review convergence | Reviewer 处置有限的义务集合，由代码判断评审往返是否停止；与 DAG 收敛无关 | `core/review_convergence.py`、`decide_task.Fact.CONVERGENCE_STOP` |
| 阶段终态 / stage terminal | 编写型任务阶段机的 `STOPPED`、`DONE` | `decide_task.TERMINAL` |
| Run 终态 / run terminal | Run 已 `completed`、`failed` 或 `cancelled` | `AgentRunObservation.terminal` |
| Run 失败类 / run failure class | 失败 Run 的唯一分类：`capacity`（额度/限流，等重置时间或退避后自动重跑，只受 `retry.capacity_wait_hours` 约束）、`transient`（传输类，有界重跑）、`nonretryable`（显式决策） | `decide_runs.classify_run_failure`、`decide_capacity_wait`、`AgentRunObservation.failure_class` |
| 派单 / dispatch | 为就绪节点创建或复用工作项并唤醒 Agent | `pipeline/dispatch.py` |
| 门 / gate | 机器检查：lint、证据 schema、CI、合并观察、覆盖率 | `core/lint.py`、`core/evidence.py`、`pipeline/delivery.py` |
| 回退 / rework（bounce） | 有界、计数地把交付退回产出者 | `retry.worker|ci|review|merge`，`WorkItem.bounces` |
| 决策函数 / decision function | 代码中的纯函数：事实进，`Plan` 或动作名出 | `pipeline/decide_*.py` |
| 显式决策 / explicit decision | 只能由人或调用方做的选择，exit 20 + 结构化报告 | `NeedsDecision`、`omac node retry|abandon|accept|accept-nits` |
| Worker 阻断 / worker blocker | Agent 请求人做显式决策的结构化报告；是否 exit 20 由代码判定 | `omac work block`、`pipeline/worker_blocker.py`（`omac.worker-blocker/v3`，原因 `upstream-defect`、`environment-failure` 在 v2 之上新增） |
| 上游缺陷 / upstream defect | 报告者指认的、已完成上游节点未做到的事；指纹 = 疑似节点 + 排序后的锚点 id，状态只前进；`queued` 条目的 `waits_on` 记录它在等的起因，起因变化即重新路由；自动修复预算分报告者与全局两层，停止报告的 `budget.layers` 点名用尽的层（`omac defect grant --reporter|--global`） | `core/defects.py`、`pipeline/decide_defects.py::DEFECT_ROUTES`、`pipeline/defects.py`、`omac defect` |
| 系统 amendment / system amendment | 代码生成、只允许 add 修复节点 + 追加报告者 `blocked_by` + resume 报告者的 amendment | `core/amendment.py::build_system_amendment`、`system_proposal_errors` |
| 交付采信 / legacy delivery adoption | 旧版（无 handoff 身份）Worker 交付由 PR head、verification 附件与唯一已完成 Run 证明时，代码自动写入因果 handoff，不经人工决策；证明不足才停，并在 `missing_proofs` 列出缺项 | `pipeline/decide_legacy.py`、`loop._recover_legacy_initial_worker`、`EVT_LEGACY_DELIVERY_ADOPTED` |
| 身份续作 / identity continuation | 同一 amendment 身份的旧 issue 已终态时，`propose` 自动作为其下一次 attempt（等价 `--new-attempt --supersedes-issue-id`）；旧 issue 仍在进行才 exit 20 | `pipeline/amendment.py::superseded_amendment_problem`、`_historical_identity_to_supersede` |
| 决策接管 / decision supersession | amendment 对一个节点做 authoring 或 review 阶段恢复，即回答该节点上未决的 worker-decision；账本 entry 留 `superseded_decision` | `core/amendment.py::decision_answering_nodes`、`validate_affected` |
| 观察冲突 / observation conflict | 读取期间工作项被并发改动；逐项捕获，本轮跳过、下轮重新观察，不使 tick 失败 | `errors.ObservationConflict`、`pipeline/observation_conflict.py` |
| 节点级失败 / node failure | 单个节点的交付或控制事实不自洽（平台有应答，不是平台故障）；逐节点捕获，只停该节点（带 `reason_code` 的 decision）或把作废交付退回 Worker，其余节点照常推进；平台不可用、manifest、锁、凭据等全局问题仍停 run | `errors.NodeFailure`、`loop._settle_node_failure`、`decide_loop.decide_node_failure` |
| 作废交付 / stale delivery | Worker submit 时记录的 PR HEAD 已不是远端 PR HEAD（submit 后又推送）；交付作废，经新的 handoff generation 退回 Worker（消耗 `retry.worker`，耗尽或合并已开始则停在 decision） | `loop._StaleDelivery`、`reason_code: delivery-head-moved` |
| 观察 / Observation | 决策读取的冻结事实 | `pipeline/decide_effects.py::Observation` |
| 计划 / Plan | 有序的 Effect 元组 + 结果名 | `decide_effects.py::Plan`、`validate_plan` |
| 效果 / Effect | 一个端口调用或 manifest 写入的值对象 | `decide_effects.py`，执行于 `pipeline/apply.py::apply` |
| 意图 / intent | 风险效果之前先持久化的"我将要做 X" | `merge_request_state="intent"`、`worker_handoff` |
| 端口 / port | 平台中立的抽象接口 | `WorkItemStore`、`AgentRuntime`、`CodeHost` |
| 适配器 / adapter | 端口的平台实现 | `engines/multica.py`、`engines/github.py` |
| 引擎 / engine | 每个端口一个适配器的组合 | `engines.Engine`、`engine_from_config` |
| 工作项 / work item | 平台 issue，承载一个完整阶段 | `core/workitem.py::WorkItem` |
| Run | Agent 的一次执行 | `AgentRunObservation` |
| 交接 / handoff | Worker 与 Reviewer 之间由持久化意图串起的轮转 | `taskmeta.WorkerHandoffIntent`、`ReviewerRunBaseline` |
| 交付身份 / delivery identity | Run + 验证附件 + PR head 对齐后封存的交付 | `taskmeta.DeliveryIdentity` |
| 评审主题摘要 / subject digest | verdict 所针对的交付摘要 | `review_subject_digest`、`PrepareReviewCycle` |
| 契约 / contract | 节点的目标、验收、非目标、验证命令、门 | `core/manifest.py::Contract` |
| 证据 / evidence | 有 schema 的验证、评审、验收产物 | `core/evidence.py` |
| 恢复标记 / recovery marker | 平台上有待消费恢复事实的轻量标记 | `Node.recovery_marker` |
| 修订 / amendment | 运行中对 DAG 的已评审变更 | `omac dag amend`、`core/amendment.py` |
| 机制角色 / role | planner、orchestrator、worker、reviewer、acceptor | `dispatch.py::KIND_ROLE` |
| Agent 模板 / agent template | 通用能力画像，不是机制角色 | `src/omac/agents/`、`cli/agent_templates.py` |
| 运维工具 / operator tooling | 针对单次事故、写在包外、用完即删的脚本 | 不进 `src/omac` |

## 5. 工程规范与约束

### 5.1 硬规则（评审硬停）

1. **平台边界**（CI 强制）。`multica`、`gh` 等平台 CLI 只在 `engines/multica.py`、`engines/github.py` 中执行。
   `pipeline`、`core`、`cli`、`web` 不执行它们，也不依赖它们的命令语法或 Agent 运行时转录格式
   （例如在会话日志里匹配 `["multica", "issue", ...]`）。需要某个事实，就给端口加语义方法，由适配器返回结构化数据。
   本地工具只限现有的 `git`、`bash -n`；新增子进程调用点必须改 `SUBPROCESS_ALLOWED`，并在评审中说明理由。
2. **分层**（CI 强制）。见 §3.2。
3. **Web 只读**。路由层只解析参数、调用命令函数、原样返回 JSON。web 需要的数据若没有命令返回，
   先加带 `--output json` 的 CLI 命令，让人、Agent、web 看到同一份事实。
4. **产品内不写事故专用代码**（CI 强制）。`src/omac` 不得出现被捕获的标识符（工作项 / workspace / Run UUID、
   commit 或文件 SHA、具体节点名、URL）作为准入条件或特例；不得把 `node_id`、`dag_key`、`work_item.id`、
   `workspace_id` 与字符串字面量比较；不得出现具体项目名。单次事故的恢复写成包外运维工具，评审、执行、删除。
   通用机制（未知结果绝不重放、漂移即失败关闭）留在产品里，但不带事故常量。
5. **Manifest 状态**。每个 manifest 只有一个写者（`core/manifest.py::manifest_write_lock`）。
   运行时状态是每节点一个小文件；`save_manifest` 只重写内容变化的文件；不得新增重写整份状态
   或读取 1.x 单文件 manifest 的代码路径。`meta` 中未知键原样保留。不得在 manifest 中存放无界或大载荷
   （捕获的源文件、转录、归档），改存附件引用 + 摘要。git 跟踪的状态文件只放有业务含义的状态（节点、Run、
   缺陷、决策）；tick 计数、扫描时间这类每轮都变的运维数据放本机运行时数据（`local_runtime_file`）或内存，
   丢失后能重新推出或安全归零——否则每轮 tick 都会产生一个提交并推到目标分支。移出 git 的旧字段在加载时丢弃
   （`_HOST_LOCAL_KEYS`），下一次保存把它从 git 中删掉一次。
6. **反过度设计与顶层概念减法（业务必要性四问）**。设计或评审任何重概念、重流程、独立审批/状态机或抽象层时，不把设计文档当不可质疑的前提，必须追问：① 在真实业务需求与使用场景下的设计理由是什么？② 解决什么具体问题？③ 带来什么真实价值？④ 理由能否站住脚（是否与现有开关/配置/机制重叠）？站不住脚即判为疑似过度设计，优先砍掉而非顺着它补细节或打补丁。

### 5.2 命名与目录约定

- 纯决策放 `pipeline/decide_<主题>.py`；Effect 类型只在 `decide_effects.py` 定义；执行只在 `apply.py`。
- 端口在 `engines/{store,runtime,codehost}.py`，方法名平台中立；平台专有说明写在适配器内部。
- CLI 是"名词 动词"：每个名词一个 `cli/commands/<noun>.py`，提供 `NAME`、`register(parser)`、`run(args)`。
- 节点 id 会变成文件名：只用字母、数字、`.`、`_`、`-`。
- 任何函数或方法不超过 150 行（`function_length`，CI 强制）。
- 测试文件 `tests/test_<主题>.py`；共享 helper 放 `tests/_support/`，测试文件之间不得互相 import（CI 强制）；
  测试名不得重复。需要真实服务的测试放 `tests/it/`。
- 术语见 §4；退出码见 §5.3。

### 5.3 错误处理与退出码契约（稳定，脚本可据此分支）

| 退出码 | 含义 | 异常 |
|---|---|---|
| `0` | DAG 收敛，且需要验收时最终验收已通过 | — |
| `1` | 通用错误 | `OmacError` |
| `2` | 平台或网络错误（含工作项不存在） | `PlatformError`、`WorkItemNotFoundError` |
| `3` | 认证错误（平台 CLI 未登录等） | `AuthError` |
| `5` | 校验失败（lint、证据 schema、未知引擎、1.x 状态） | `ValidationError` |
| `10` | 仍在推进：`dag tick`；`dag run` 达到 `--max-rounds`/`--max-minutes`。重跑同一命令即可 | — |
| `20` | 需要调用方决策，附结构化报告 | `NeedsDecision(message, report)` |

- 码值定义在 `cli/exit_codes.py`；业务层只 `raise` `errors.py` 中的子类，`sys.exit` 只出现在 `cli/main.py`。契约必须向后兼容。
- **报错即教学**：错误要说清缺什么、怎么修，并给出可复制的命令；参数错误时打印错误 + 该命令完整 help，
  让 Agent 错一次就能自我纠正。所有用户可见文本都经过 `omac.i18n.ui(english, chinese)`（默认英文）。
- JSON 输出形状（含 `dag run` 与 exit 20 的报告）见设计 §5.2；`next_actions` 是可复制命令。

### 5.4 幂等、并发与超时

- **意图先于效果**：结果可能未知、且绝不能重放的效果（`RequestMerge`）前，计划里必须先有
  `SetNode(merge_request_state="intent")` 再 `SaveState`；`validate_plan` 拒绝不满足的计划。
- **未知结果绝不重放**：崩溃或结果未知后，下一轮先观察，不重复写；仍不能确认就 blocked + exit 20。
- **漂移即失败关闭**：平台事实与记录不符时停下并说明，不自动"修好"。
  区别于漂移：同一工作项两次观察之间被并发写入是 `ObservationConflict`，该项本轮跳过、下轮重观察。
  漂移只关闭它所在的节点：节点级的不自洽 raise `errors.NodeFailure(reason_code=...)`，由 Loop 逐节点捕获
  （`collect_results`、reviewer 派发、派单、阶段恢复），统一经 `loop._settle_node_failure` 停在 decision
  或退回 Worker，不让 `dag run` 退出；平台读写失败、认证、manifest/锁、观察快照不变量仍是全局错误，照旧停 run。
  新增节点级失败点一律 raise `NodeFailure`，不要 raise 裸 `PlatformError`。
- **成功只看观察到的事实**：合并成功只由观察到的 PR 判定，不看命令退出码。
- **`apply` 不重试、不吞异常**；业务失败不自动重试，只有有界计数的回退（§2.2）。
- **并发**：manifest 写锁是非阻塞 `flock`，被占用时立即报错（exit 5）；所有改节点状态的命令（`node retry|abandon|accept|accept-nits|hold|release`、`dag amend`）与 `dag run|tick` 共用它，`dag run` 活着时这些命令被拒绝而不是被 Loop 覆盖；`dag run|tick` 收到 SIGINT/SIGTERM 时做完当前 tick、释放锁后以 exit 10 退出（第二次信号强制中止）；锁随进程释放，没有租约 / TTL。
  同一工作项的 Worker 控制与 Reviewer 派单用本机锁（`worker_control_lock`、`reviewer_dispatch_lock`），
  持锁后仍必须做一次权威读取；这些锁不是平台级 CAS。多机经 `origin/main` 同步；推送冲突只在每个未推送提交
  都只涉及 manifest 定义与状态目录时才自动 rebase（不 rebase 用户业务提交），推送退避 10 s 起、上限 300 s。
- **sync 失败显性化**（`core/gitsync.py`）：失败按步骤区分并记入 `manifest_sync_failed.step`——`rebase_not_started`
  （git 拒绝开始 rebase，如工作树有未提交改动；**不得** `rebase --abort`）、`rebase_conflict`（已中止，远程未覆盖）、
  `rebase_abort`、`push` / `push_retry`（推送被拒或网络）、`fetch`、`upstream`、`safety`。同一步骤连续失败直到退避
  封顶时，`commit_manifest` raise `NeedsDecision`（exit 20），消息带 git 原始错误与可复制的修复命令；不得只打
  warning 继续循环。计数在进程内：`dag run` 会停下，每次一个进程的 `dag tick` 只会逐次告警。
- **超时与预算**：默认值以 `core/config.py` 和设计 §6 为准；新的超时或预算必须可配置并写进设计 §6，不能散落魔法数。

### 5.5 确定性代码 vs 模型

| 必须由代码确定性完成 | 允许交给模型（Agent），但必须过机器门 |
|---|---|
| 控制流、状态转移、就绪与 DAG 收敛判断、评审往返何时停止 | 设计方案、验收文档、manifest 拆解（plan / acceptance / decompose） |
| 回退计数与预算、何时 blocked、exit 20 报告 | 代码实现与 PR、verification 证据 |
| 门：lint、证据 schema、CI 退出码、PR 观察、覆盖率 | 评审 verdict 与 report（只对其 subject digest 有效） |
| 合并请求的发起与结论、交付身份封存 | 验收结果、修订提案、Worker 阻断报告 |
| 端口写只经 `apply`；新增 manifest 写只用 `SetNode`/`SaveState`（§3.4，CI 强制） | — |

Agent 的产出只经 `omac work submit|block` 进入，一律是待校验的证据或请求，不是指令：Agent 不决定控制流，
不自审自放行。角色指南（`guide/`）与模板（`agents/`）只写机制，不写项目策略。

### 5.6 日志与可观测

- 两条输出线：**数据线**（stdout，命令 payload、汇总表，`cli/output.py`）和**进度线**（stderr，structlog 事件，`core/logsetup.py`）。进度永远不进 stdout。
- 事件名是机器契约：使用 `logsetup.EVT_*` 常量（`dispatch`、`verdict`、`node_done`、`needs_decision`…），不要内联新字符串；新增事件要加常量。
- 格式：`--log-format text|json`、`--json-logs`、`OMAC_LOG_FORMAT`；命令输出 `--output json|table`，Agent 与 web 用 JSON。

### 5.7 隐私与安全红线

- 写进 manifest、状态文件、提交说明的路径一律经 `core/pathrefs.py::persist_path`（仓库根相对，仓库外只写文件名），读取经 `resolve_path`（兼容旧的绝对路径记录）；不要把 `os.path.abspath` 的结果写入持久内容。
- 不在代码、测试、fixture、日志、截图、文档中写入凭据、密钥、本机路径、真实 workspace / Agent / 平台 ID、真实邮箱。
- fixture 必须是合成数据：UUID 用占位形式，邮箱用 `example.com|org|test|invalid`（`test_fixtures_are_synthetic`，CI 强制）；测试不读仓库外路径。
- Agent 模板不得包含机器专属信息（绝对路径、本地服务名、模型 / 供应商设置、凭据）。
- 大载荷（转录、捕获源）只作为平台附件，并按摘要引用。
- smoke 工作流只允许 `schedule` 与 `workflow_dispatch` 触发，绝不对 PR 运行（CI 强制）。
- **备份前查盘清旧**：任何升级、发版、改配置、迁库等会产生备份数据或备份代码的操作前，必须先检查目标机器磁盘空间；若历史备份过多或空间紧张，按保留最近 1～2 份安全备份的原则先清理过旧备份再建新备份，严禁只增不减把磁盘撑满。

### 5.8 依赖与外部调用

- 运行时依赖只有 `PyYAML`、`structlog`；Python ≥ 3.10，代码须在 3.10 与 3.12 下可用。新增运行时依赖须在 PR 中论证。
- 外部调用只经端口（§3.5）；新的平台行为进适配器，放在语义化端口方法后面。

### 5.9 明确禁止的做法

| 禁止 | 原因 |
|---|---|
| 在适配器外执行或拼接平台 CLI 参数 | 平台语法会泄漏到业务层，换平台要改 Loop |
| 在 `apply.py` 外写端口（CI 规则 `inline_effects`）；新增直接 `set_node`/`save_manifest`（`MANIFEST_WRITE_BASELINE`） | 崩溃一致性依赖效果顺序；散落的写入无法审计 |
| 在别处另建节点状态集合 | 多套集合会分叉；唯一定义在 `core/graph.py` |
| 在 `decide_*` 中做 I/O | 决策必须能脱离平台做表驱动测试 |
| 用惰性 import 绕过分层；扩大 `ignore_imports` 或 `TRANSITIONAL` | 基线只能缩小 |
| 为单次事故加特例或常量 | 产品只放通用机制（硬规则 4） |
| 重放结果未知的写入；从命令退出码推断合并成功 | 会产生重复 PR 合并或错误收敛 |
| 让 Agent 决定下一步、或让产出者评审自己 | 违背确定性 Loop 与独立评审 |
| 把转录、源文件等大载荷写进 manifest | manifest 要保持很小、可合并 |
| web 读 manifest、调引擎、改数据或吞异常 | 人、Agent、web 必须看到同一份事实 |
| 削弱架构测试来让改动通过 | 守护规则就是本文件的执行面 |

## 6. 如何做改动

### 6.1 按改动类型的落点与顺序（先写测试）

| 改动 | 顺序 |
|---|---|
| 新的 Loop 决策 / 转移 | 1) 在 `tests/test_decide_*.py` 写表驱动用例 → 2) 在 `pipeline/decide_*.py` 加 `Observation` 与返回 `Plan` 的纯函数 → 3) 外壳（`loop.py`、`tasks.py`、`delivery.py`）读事实、调用决策、`apply` |
| 新的副作用 | 在 `decide_effects.py` 加冻结 `Effect` → 在 `apply.py::_RUNNERS` 加一行（`tests/test_apply.py::EFFECT_CALLS` 加一行）→ 更新设计 §7.3.1 与本文件 §3.4 效果表 |
| 新的平台事实或写操作 | 端口抽象方法（`engines/store.py|runtime.py|codehost.py`，平台中立措辞）→ 写方法名加入 `tests/_support/arch_rules.py::WRITE_METHODS` → 适配器实现 → 用预制 CLI 输出做解析单测（只替换平台 CLI 调用）→ 需要真实平台行为的放 `tests/it` |
| `core` 里的流程需要写平台 | 纯校验留在 `core`；写入放 `pipeline` 经 `apply`，再把写函数注入 `core`（范例：`pipeline/stage_recovery.py`、`pipeline/amendment.apply_amendment`） |
| 新的 CLI 命令 / 参数 | `cli/commands/<noun>.py` 的 `register`/`run` → 错误用 `OmacError` 子类 + `ui()` → 支持 `--output json` → 英文 help 加到 `cli/main.py` 的 `_EN_SUBCOMMAND_HELP`/`_EN_ARGUMENT_HELP` → `tests/test_cli_*.py` → 更新 README / 指南 |
| web 需要新数据 | 先加 CLI 命令（`--output json`），再在 `web/api.py` 加原样转发的路由 |
| 新配置键 | `core/config.py`（默认值 + 模块 docstring）→ 设计 §6 → 按 文件 < `OMAC_*` < 参数 的优先级解析 |
| 新的节点运行时事实 | 先确认它不能留在平台工作项上；能留就留。确需加入时改 `_RUNTIME_KEYS` 并说明对 64 KiB 与状态规模测试的影响 |
| 打包文档（`guide/**`、`agents/**`） | 中英两份同时改；跑 `tests/test_guide.py`、`tests/test_i18n.py`、`tests/test_agent_templates.py` |

**不能碰**：退出码含义、`--output json` 的既有字段、三个端口的名字与语义、`lint-imports` 的 `ignore_imports` 基线、
`TRANSITIONAL` 与 `MANIFEST_WRITE_BASELINE`（只能缩小）、1.x 兼容（不加回）、`docs/dev/`（本地目录，Git 忽略，代码与本文件都不得引用）。

### 6.2 测试规则

1. **先写测试再实现**。新增或变更的可执行行为要覆盖主路径、边界和已知风险。
2. **CI 等价命令**：`python3 -m pytest tests/ -m "not live" -n 4 --dist loadfile`（需要 Docker；没有 Docker 时用
   `-m "not docker and not live"`）。CI 跑一个非 Docker 任务（Python 3.10、3.12）加三个 Docker 分片
   （见 [`docs/github-setup.md`](docs/github-setup.md)）。`live` 测试需要已配置的 Multica workspace，只在明确要求时跑（`-m live`）。
3. **测试保护行为，不保护文本**。不断言源码文本或 `inspect.getsource`（CI 强制），不测试替身本身，
   不重述常量（`assert X == set(X_MAP)`），只 mock 外部边界（平台 CLI、网络、时钟）。测试名重复即缺陷。
4. **fixture 是合成的**。无真实项目数据、本机路径、平台 ID、邮箱或凭据（见 `CONTRIBUTING.md`）；测试不读仓库外路径（CI 强制）。
5. **架构检查**在 `tests/test_architecture.py` 与 `lint-imports`；不得为让改动通过而削弱它们（CI 强制）。
6. 单元测试小而快是架构的结果（纯决策、端口在边界），不是靠指标强制；`integration`、`docker`、`live` 标记只用于选择运行范围。
7. 需要真实服务的测试放 `tests/it`（私有 Docker Multica，绝不静默跳过）。真实 Agent 的 smoke 只手动启动，不卡发布，不对 PR 运行。
8. 改打包文档（`src/omac/guide/**`、`src/omac/agents/**`）时跑 `tests/test_guide.py`、`tests/test_i18n.py`、`tests/test_agent_templates.py`。

### 6.3 验证（按改动类型）

- 源码、测试、构建 / 打包配置、schema 或可执行行为：CI 等价 pytest 全绿，且 `lint-imports` 通过。
  环境准备：`python -m pip install -e ".[test]" import-linter`。改版本或发布元数据时加跑
  `python scripts/check_release.py --tag v<pyproject 中的版本>`。
- 纯文档（Markdown、静态图）：`git diff --check`，检查本地链接与资源，有工具时解析 / 渲染改动的格式；涉及打包文档时加跑 §6.2 第 8 条。
- 写完代码不算完成；完成需要测试、构建或实际命令输出这类客观证据。

### 6.4 评审与验收清单（Definition of Done）

- [ ] 改动在计划范围内。
- [ ] 遵守平台边界与分层；没有新的跨层惰性 import；`lint-imports` 基线没有扩大。
- [ ] 没有向 `src/omac` 加入事故专用常量或一次性恢复代码。
- [ ] 新增或变更的行为有回归测试；验证与改动规模相称（§6.3）。
- [ ] 用户可见文本经 `ui()`，错误带修复方法和可复制命令；术语符合 §4。
- [ ] 日志、截图、fixture 不含密钥或个人数据。
- [ ] 命令、行为或规则变化时，同步更新文档、指南、设计文档和本文件。

### 6.5 提交、分支与发布

- 从 `main` 拉主题分支；PR 按 `.github/pull_request_template.md` 写明问题、最小方案、验证命令与结果、风险与兼容性。
- 提交标题沿用仓库现有风格：英文，`<领域>: <一句话说明结果>`（如 `Tests: …`、`Architecture guard: …`、`CI: …`）。
- 设计文档在 `docs/design/README.md`（受 Git 跟踪），代码注释按节号引用；只引用仓库中存在的文档。
- 版本取自 `pyproject.toml`；标签格式 `v*.*.*`；`release.yml` 运行 `scripts/check_release.py`、构建并检查分发包；发布产物不得包含 `tests/fixtures`。

## 7. 已知取舍与历史包袱（不要当成规范）

1. **存量直接 manifest 写**：`pipeline/loop.py` 51 处、`cli/commands/node.py` 5 处、`core/amendment.py` 2 处、
   `pipeline/plan.py` 1 处仍直接调用 `set_node`/`save_manifest`，没有走 `SetNode`/`SaveState`。
   迁移成本高，收益只在与端口写交错处，因此暂留；`MANIFEST_WRITE_BASELINE` 只许减少。不要模仿。
2. **`core/amendment.py::apply_amendment` 是放在 `core` 的编排**：它读工作项、写 manifest 账本，平台写入由注入的
   `recover`（`pipeline/stage_recovery.prepare_stage_recovery`）完成。调用方用 `pipeline.amendment.apply_amendment`。
3. **`web/api.py::get_plan_acceptance` 仍直接读验收文档 YAML**，没有对应命令；`web/server.py` 的参数名
   `orchestrator_dir` 是旧目录名。改它时按 §6.1 先加 CLI 命令。
4. **超大模块**：`pipeline/loop.py`（约 4.3k 行）、`engines/multica.py`（约 2.8k）、`pipeline/amendment.py` 与
   `core/amendment.py`（约 1–1.9k）、`pipeline/dispatch.py`、`pipeline/tasks.py`。只限制函数长度（150 行），不限制文件长度；
   新逻辑优先放进对应的 `decide_*` 或 `core` 模块。
5. **语言混用**：代码注释、docstring 和 argparse help 多为中文，英文 help 由 `cli/main.py` 的映射表替换；用户可见文本以 `ui()` 为准，默认英文。
6. **`Contract.acceptance`** 是保留的旧版全流程声明字段（`core/manifest.py` 注释），新 manifest 用显式的责任语义
   （`core/acceptance_responsibility.py`）。
7. **待确认**：分支命名是否有约定（目前只有从 `main` 拉主题分支的惯例）。
8. **3.0 已知限制**（细节见 `CHANGELOG.md` 3.0.0 与设计 §4、§7.3、§7.5、§7.6、§8）：`_dag.yaml` 是单个文件，多机同时 tick 的
   rebase 可能冲突，系统 amendment 文件不同步；`bounces.environment` 是绝对计数，`node retry --worker` 不重置它；最终验收内层
   loop 不路由缺陷；系统 amendment 的 authoring 恢复只在私有 Docker Multica 上验证过，未在生产平台跑过；live 节点评审只靠义务文字
   与指南约束 Reviewer，证据门不强制 live 字段；证据定位符与 `ref` 只检查格式，不核实路径存在；`--wait-decisions` 只比较 manifest，
   不感知只发生在平台侧的变化；`dag decisions` 的 `next_actions` 只有 retry / abandon / release；amendment 阶段的评审证据无效重派
   上限固定为默认值 2，不读 `review.invalid_evidence_restarts`；`plan.profile` 强制 `light` 的人同时绕过 standard 预检。

## 协作约定

设计文档随代码改，走分支与 PR；需求、纪要等项目材料经 `apa context` 查阅。

- 生产主路径上不保留未接线的占位或空壳实现；暂时绕不开的，在交付流程里登记为占位债（stub），接好之前不能终验与合入。
- 仓库提供一条真实组装进程冒烟命令（从真实入口启动组装好的进程，只替身外部世界），写进规范的验证方法，交 CI 与本地核验。
