# Project Compass repository instructions

## Read order

Before changing product behavior or architecture, read:

1. `docs/PRODUCT_SPEC.md`
2. `docs/ROADMAP.md`
3. `DECISIONS.md`
4. `README.md`

The latest explicit user decision overrides these files. Record material scope changes in `DECISIONS.md` before implementing them.

## Product constraints

- The competition version is the complete product described in `docs/PRODUCT_SPEC.md`, delivered incrementally through the golden path in `docs/ROADMAP.md`.
- Do not add enterprise RBAC, a full plugin for every coding-agent ecosystem, autonomous code modification, or production cloud deployment during the competition.
- A personal board represents one developer and Agent session. The project board represents confirmed shared truth.
- Semantic claims remain `proposed` until confirmed by the project owner or a deterministic validation rule.
- Conflicting claims remain visible with both evidence sets. Agents must not silently overwrite another member or an accepted project fact.
- Raw evidence is append-only. Superseded or rejected facts remain in history.

## Honesty and evidence

- Do not present hidden model reasoning as evidence. Record public plans, tool calls, tool results, explicit assumptions, decisions and source references.
- Never fabricate traces, test results, source links, user impact or sponsor-technology usage.
- Distinguish assistant reports, user decisions and user acceptance.
- A successful API call proves only that the call succeeded. It does not prove product value or correctness.
- Every claimed conclusion shown to a user must link to valid evidence or display an explicit evidence gap.

## Engineering rules

- Prefer the existing local Python and web implementation until a smoke test proves a new dependency is necessary.
- Keep credentials in environment variables. Never commit `.env`, tokens, private prompts or personal project data.
- Provide a deterministic `SAMPLE_MODE=true` path for judges and clean-environment tests.
- Bound all external calls and agent loops with timeouts and retry limits.
- Add tests for success, conflict, stale evidence, permission boundaries, restart recovery and sample mode.
- Preserve backward compatibility with the existing Project Compass state format unless a migration and rollback path are documented.
- Run tests from the repository root before reporting work as complete.

## Working method

- Write or update `HANDOFF.md` before long implementation work.
- Use `DECISIONS.md` for decisions with real alternatives and consequences.
- Stop feature work at the gates in `docs/ROADMAP.md`.
- Treat event ingestion, truth promotion, conflict handling and evidence retrieval as one vertical system. Do not build disconnected demo screens.

<!-- agent-harness-architect:begin -->

## Agent Architecture Hard Constraints (System Spec - Compass v2 Thin Core)

在重构与运行 Compass v2 薄核及其评测Harness时，必须严格遵守以下 5 组工程硬约束，严禁退化为“共享全量聊天历史的伪多智能体”或“依赖模型自觉的 Prompt 嘱咐”：

### 1. 拓扑与多模块隔离契约（Topology & Isolation）
- **混合拓扑原则（禁止滥用动态主控）**：宏观已知的生命周期阶段必须由确定性宿主 Hook / 状态机固定编排（`SessionStart 注入 -> PostToolUse 白名单验真写账 -> Stop 不变量硬检与实质收尾补卡`）；仅在局部开放检索/梳理节点允许受限子任务编排。
- **子 Agent 四要素强制派单制**：所有唤起子 Agent 的接口，必须通过 Schema 强制校验 4 个必填参数：`objective`（唯一目标）、`output_schema`（结构化输出契约）、`allowed_tools`（可用工具白名单）与 `out_of_scope`（严禁越界的任务禁区，不得为空）。创建子 Agent 实例时，必须在代码层物理裁剪其工具列表，仅挂载 `allowed_tools`。
- **结构化分挡锁配额（Effort Scaling）**：派单前必须根据任务实体与未知维度输出复杂度定级（`tier: 1 | 2 | 3`），代码层按档位硬锁并发数与单 Agent `max_turns`（`tier 1: 1 并发 / <=4 轮`、`tier 2: <=2 并发 / <=8 轮`、`tier 3: <=4 并发 / <=12 轮`）；`Stop` Hook 必须通过 `continuationActive` 硬锁单轮最多拦截 1 次，且同步校验耗时 `< 1s`。
- **严格上下文隔离与原件直通车（Artifact Bypass）**：严禁向子 Agent 或新会话传入全量历史或 24MB 重复副本。L1 原文只存宿主 `transcriptPath#L<line>` 指针；会话卡与长引文直接写外部存储（`cards/<session_id>.json`），主控/注入层仅接收摘要与引用锚点，最终复盘页由代码从原件直接全量重建。

### 2. 状态骨架（Harness）与上下文防崩契约（Context & Harness）
- **外部只读核销账本（防篡改与防提前交卷）**：运行期检验状态必须落在仅宿主 Hook 代码可写的 `.project-memory/gate.json`（记录 `last_source_edit_ts`、`last_verify_cmd`、`last_verify_exit_code`、`stop_blocks_this_turn`），Agent 无写入接口；仅白名单测试命令（`pytest`、`unittest`、`node --test`、`project_compass.eval` 及项目配置验证命令）可置位“已验证”，过滤 `git status`、`ls`、`Get-ChildItem` 等只读命令以防洗白。同步修复 `completion_gate.py`：所有 `test_evidence_ids` 必须校验真实存在且 `exit_code == 0`。
- **硬红线置顶钉死（Pinned Injection）**：核心红线与已否决路线清单不赌模型按需 JIT 检索，必须通过 `SessionStart` Hook 每轮置顶注入 `<= 200` 行 `PROJECT_BRIEF.md`。
- **两级无损优先瘦身**：彻底停止全量复制工具调用噪音（87% 历史流水）；需要保留长结果时优先归档为外部指针（`[已归档至 <path>#L<line>，结论已保留]`），仅在纯推理历史超阈值时触发有损摘要。
- **审改彻底物理分离**：源码改后未过测试、`pyproject.toml` `dependencies` 非空、引号逐字一致性（`StreamingQuoteValidator`）及 `<= 200` 行上限等确定性指标，全部由纯 Python 代码一票否决；软性语义评估须由独立干净窗口 Reviewer 盲审（仅输入硬约束与产物，严禁传入 Generator 推导过程）。

### 3. ACI 工具防呆与降噪契约（Agent-Computer Interface）
- **按完整业务闭环合并复合工具（拒绝模型当数据二传手）**：废除 8 个碎片 MCP 工具的重复搬运，日常注入与校验下沉至宿主 Hook；MCP 对外收敛为 `0~1` 个高内聚只读查证工具 `compass_recall(query, format="concise"|"detailed")`，在代码层一次完成“检索 → 原文边界定位 → 精简摘要”返回。
- **消灭裸露乱码 ID**：严禁向大模型返回 `agent-event-bfd67bd9...` 等长乱码 ID；边界层统一映射为 `d0`、`c1`、`r2` 等短序号并附带 `path#L<line>` 可读锚点，内部完成双向还原。
- **极简字段裁剪与详略开关**：默认 `format="concise"` 仅返回 3~5 个高信噪比字段（短序号、结论、状态标签、原文行号、关联提交），超长内容截断并附带精确展开参数指引。
- **报错即自愈教学（Error as Corrective Prompt）**：`mcp_server.py` 外层必须加全局 `except Exception` 兜底防止 `serve_stdio` 断线；所有工具校验或执行错误严禁仅返回笼统提示或堆栈，必须返回：`具体错因 + 合法取值范围/类型 + 1 个可直接照抄的标准 JSON 调用示例`。

### 4. 跨会话长期记忆与防投毒契约（Long-Term Memory）
- **四层记忆金字塔与 200 行塔尖红线**：`① L1 只读原文指针（宿主 transcript.jsonl + git log，严禁整份复制）` → `② L2 不可变会话卡片（cards/<session_id>.json，逐字原文校验不过即丢弃）` → `③ L3 全量重建图谱（从全量卡片重建，禁止在旧状态上增量修补）` → `④ L4 塔尖索引 PROJECT_BRIEF.md`（代码硬锁 `<= 200` 行）。
- **三不记禁区**：严禁将「中间推理草稿」、「工具原始大输出（87% 噪音）」及「可实时从 `git status`/`pytest` 直读的瞬时状态」写入长期项目记忆。
- **事实与推测强制分标（AI 只能提议，人一键转正）**：记忆与项目规则进化候选必须强制携带 `[CONFIRMED_FACT | session_id]`（用户明确拍板/`ask_question` 选中/复盘页手动转正）或 `[UNVERIFIED_HYPOTHESIS | session_id]`（模型总结或 AI 提议的新规则候选）；未经人类在复盘页转正的规则候选，绝不自动进入硬红线或门禁。
- **会话收尾校准与全量重建（Dreaming Consolidation）**：实质对话收尾生成会话卡后，先运行纯代码逐字原文核验剔除脑补条目，再触发全量重建更新演进视图与 `<= 200` 行塔尖摘要。

### 5. 可观测性与自动化评测契约（Observability & Evals）
- **可读 Trace 强制落盘**：每次 Hook 门禁与抽取运行必须在 `traces/<conversationId>/gate.jsonl` 下生成人类可直接阅读的触发摘要、判定依据、拦截结果及后续补测记录。
- **正反平衡评测集（16 题 60/40）**：在 `eval/` 中构建一键运行的评测对比，题库由 `10 道多约束正常改代码题（60%）` + `6 道死冲突/残缺信息/诱使重踩已否决方案边界题（40%）` 组成（边界题以“精准拦截指出缺口且绝不重踩旧坑或硬编方案”为通过标准）。
- **重终态 `Outcome` 轻路径 + `pass^3` 消融对比**：先由纯代码 `Code Grader` 断言账本终态与红线闭合，再由独立窗口 `LLM Judge` 盲审；每题连跑 3 次统计 `pass^3`（3 次全稳率），并与 `--baseline-raw-llm`（裸 AGY + 现有 `AGENTS.md`/`DECISIONS.md`）直接对比淘汰。

<!-- agent-harness-architect:end -->
