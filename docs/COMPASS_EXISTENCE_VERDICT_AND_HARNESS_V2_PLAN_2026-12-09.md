# Compass 存在意义裁决与双轨自进化薄核架构蓝图（v2）

> **日期**：2026-12-09  
> **状态**：Phase 1 治理定调完成（廉价预检原型先行，暂未修改 `src/` 核心源码与冻结旧分支）  
> **参与评审**：Claude Opus 5.5 (High) × Gemini 4 Neon (High) 红蓝辩论 + 作者 5 轮 `/grill-me` 拍板

---

## 一、 本机 30 天真实账本实证：为什么连作者自己都不用了？

本次先由红队查验了本仓库 `.project-memory/projects/c46c86e365e99b60` 过去 30 天（2026-11-04 至 2026-12-03）的真实运行数据，结果非常直接——**不是作者懒得看，而是原有通道在现实使用中已经失效**：

| 真实账本维度 | 实测数据与现象 | 暴露的底层病根 |
| :--- | :--- | :--- |
| **事件噪音占比** | 30 天共 22,168 条事件，其中工具调用与结果占 **19,291 条（87%）**，真实用户消息仅 **410 条**；`state.json` 达 24 MB + `wal` 4 MB + 缓存 2 MB | **喂错了料**：把 AGY 已有的对话流水全量复制了一遍，9 成篇幅都是工具碎渣 |
| **进度数据源失真** | 最能代表真实工程进展的 `git_commit` 事件仅采集到 **2 条** | 高信号变更没接好，反而在低信号对话流里硬抠 |
| **人工通道停用** | 人工点击确认共 **9 次**（全为 `accept`），最后一次在 11-25，**之后连续 14 天为 0**；`mcp_record_note` 来源仅 **1 条** | **人工看板税过高**：指望人在编码时专门开第二个面板点按钮、指望 AI 自觉记账，全部违背真实习惯 |
| **已确认数据被污染** | 9 条已确认记录中混入 **2 条 `decision.rejected.*`**（本意是“已否决”，人点确认后语义写反）、**1 条被截断的链接**，待定提案还把 `**M0 · 紧急止血 (1e182cc)**` 这种标题当待办 | **抽错了粒度 + 增量滚雪球**：脆弱正则盲猜单句原子事实，又在 24 MB 旧状态上增量修补，错误跨版本累积 |
| **代码索引长期失修** | `code-index.json` 最后写入停留在 **11-17**，已过期 **3 周**无人更新也无人察觉 | 无感同步闭环缺失，重型衍生结构成了死资产 |
| **门禁与连接形同虚设** | `completion_gate.py:179` 中 `bool(test_ids)` 随便传一个不存在的 ID 即可过关；`plugin.json` 里 **0 个宿主 Hook**；`mcp_server.py:502` 仅捕获 3 类异常，`serve_stdio` 外层无兜底，遇 `KeyError`/`TypeError` 直接断线 | **靠 Prompt 祈祷代替代码硬锁**：没有接宿主原生 `SessionStart` / `PostToolUse` / `Stop` 钩子 |

---

## 二、 存在意义裁决与 Hermes Agent 边界对比

### 1. 生死线裁决

- **彻底判死刑（拟在 Phase 2 打 `v1.7.1` Tag 冻结归档，不留主干）**：
  - 全部协作与团队功能（作者当前 **0 协作需求**）：`team_templates.py`、`host_adapter.py`、多人 HTTP/认证、双边冲突对照 UI；
  - 高频流水看板与噪音引擎：`web_server.py`、`dashboard.py`、`web/` 重型常驻前端、`transcript_watcher.py`（重复复制 24 MB 流水）、`decision_graph.py`（正则盲猜）、`activity_stream.py`、`agent_hints.py`（后台弱模型轮询）、`code_index.py`、8 个 MCP 工具中的 7 个以及所有强制人工确认按钮。
- **保留并彻底换底重构（Solo 个人向双轨自进化薄核）**：
  - **核心真需求**：当开发者隔几天/几周切回旧项目时，**AGY 原生任务流只管单个对话**，无法提供跨对话的项目叙事；用户需要一个**平时编码 0 打扰、复盘时秒开的“项目认知地图 + 规则候选进化器”**。
  - **它的真正对手**：不是 AGY 任务列表，而是“新开一个对话让 AI 现场翻日志总结”。它必须赢在三件事：**秒开且结论稳定、每句话都能点回原始对话行号、一眼看清“上次复盘之后变了什么”**。

### 2. 与 Hermes Agent 的本质差异（防撞车边界）

| 对比维度 | Hermes Agent（Nous Research） | 双轨自进化版 Compass（v2 薄核） |
| :--- | :--- | :--- |
| **定位与形态** | **独立 Agent 运行时（本体）**：需迁移到其 CLI/网关环境中使用其学习循环 | **宿主无关的项目外挂层（Harness）**：继续使用趁手的 AGY / Claude Code，不换工具 |
| **进化对象** | **以“个人画像 + 通用跨任务 Skill”为中心**，跨项目复用操作套路 | **以“单个软件项目 + 工程证据”为中心**，只管本项目思路演化、死路清单、代码红线与踩坑门禁（不碰个人通用技能） |
| **防投毒机制** | 偏黑盒自治：模型自行评估并改写 Skill/记忆，存在错误经验悄悄固化风险 | **白盒硬校验**：所有记忆与规则候选必须附**逐字原文切片 + 行号锚点**，纯代码核对不过直接丢弃；规则候选默认 `[UNVERIFIED_HYPOTHESIS]`，**只能由人在复盘页一键转正** |
| **复盘交互价值** | 记忆主要服务 Agent 自身检索，缺少项目级时间线复盘视图 | 把**“隔几天重拾项目脉络”**与**“一键将 AI 踩坑提炼成项目硬红线/门禁”**合二为一 |

---

## 三、 作者 5 轮 `/grill-me` 拍板纪要

1. **去留立场**：不预设必须救活 Compass；如果大部分能力被宿主吃掉，宁可大砍甚至拆成 Skill + Hook 规则。
2. **核心定位与自进化边界**：确认 **0 协作需求**，选择 **Solo 一体化双轨自进化**——既要跨对话上下文与思路自生长（供隔几天复盘、重拾现场），也要把反复踩坑自动提炼为项目级规则/门禁候选，由人在复盘时拍板转正。
3. **会话卡生成时机**：选择 **对话收尾由宿主 Stop Hook 复用当前模型自动整理**（上下文最热乎、无需额外 API Key、复盘秒开；纯闲聊跳过，每次最多触发 1 轮防死循环）。
4. **Stop 钩子拦截力度**：选择 **双重护航**——改了源码却未通过白名单测试（或违背仓库红线）先硬拦 1 次补测，通过后再收尾补卡；纯问答/未改源码不拦测试。
5. **实施节奏（便宜预检先行）**：先落盘裁决文档与五大架构硬约束，并用本仓库最近 2 周真实对话 + Git 提交生成 **1 份可交互的「项目复盘 + 规则候选转正」原型页**；作者验货觉得真愿意看、真有用，再打 `v1.7.1` 标签冻结旧版并启动 Phase 2 大瘦身与 Hook 实装。

---

## 四、 v2 薄核架构蓝图（对齐 `agent-harness-architect` 五大硬约束）

### 1. 四层记忆金字塔（彻底根治“自生长 = 自投毒”）

1. **L1 · 只读源头指针层（停止复制！）**：直接以宿主原生 `transcript.jsonl`（由 `SessionStart`/`Stop` 传入路径）+ `git log` + `DECISIONS.md`/`HANDOFF.md` diff 为唯一底账；彻底丢弃工具调用碎片，只采 4 类高信号源（用户发言、助手最终回复、`ask_question` 用户选定项、Git/文档变更）。
2. **L2 · 不可变会话卡片层（`cards/<session_id>.json`）**：每次实质对话收尾产出 1 张只追加、不原地修补的卡片（目标 / 拍板了什么 / 否掉了什么 / 未填的坑 / 项目规则进化候选），每条强制附 `quote` + `transcript_path#L<line_no>`。
   - **纯代码防投毒（0 强制人工按钮）**：复用 `StreamingQuoteValidator` 做连续子串原文核对，原文找不到的脑补条目直接代码丢弃；用户显式指令或 `ask_question` 选中项标为 `[CONFIRMED_FACT | session_id]`，其余默认标 `[UNVERIFIED_HYPOTHESIS | session_id]`。
3. **L3 · 全量重建引擎（Project Rebuilder）**：废除在旧状态上打补丁。每次新增或清理单卡时，从全部 `cards/*.json` + `git log` **全量重建**演进图谱与“自上次复盘以来的增量变化”，确保错误绝不跨版本滚雪球。
4. **L4 · 塔尖红线注入 + 按需复盘页**：
   - 给 Agent：`PROJECT_BRIEF.md`（代码硬锁 `<= 200` 行，包含当前主线、已确认硬红线、已否决死路黑名单、未填的坑），由 `SessionStart` Hook 每轮置顶注入；
   - 给人：零常驻后台的静态 `index.html` / `recap.md` 复盘页，随时秒开查看全局演化、点回原话行号，并将待转正的规则候选一键写入 `RED_LINES` 或门禁配置。

### 2. 三段宿主 Hook + 0~1 个极薄 MCP

- **`SessionStart` Hook**：直接注入 `<= 200` 行的 `PROJECT_BRIEF.md`（替代旧 `project_context` 与盲目读取大账本）。
- **`PostToolUse` Hook**：只维护外部只读 `gate.json`（仅 Hook 可写，Agent 无写接口）。**仅认可白名单验证命令**（`pytest`、`unittest`、`node --test`、`eval` 及项目显式配置命令）的 `exit_code == 0`，严格过滤 `git status`、`ls`、`Get-ChildItem` 等只读命令，防止改完源码后用普通命令“洗白”验证状态。
- **`Stop` Hook（`< 1s` 同步返回，严禁在 Hook 内跑完整测试套件）**：读 `gate.json` 判定机器可验证违约（改了源码但之后无通过的白名单测试，或 `pyproject.toml` `dependencies` 不为空），通过 `continuationActive` 严格限制单轮最多拦回 1 次；验证无误后对实质对话执行收尾补卡，并全量重建 `PROJECT_BRIEF.md` 与 `recap`。
- **MCP 收口**：8 个工具砍至 **0~1 个 `compass_recall(query, format="concise"|"detailed")`**（返回 3~5 条高信噪比条目、`d0/c1` 短序号 + 原文行号锚点、全局 `except Exception` 兜底、报错必含「错因 + 合法取值 + 标准 JSON 示例」）。

### 3. Phase 2 拟冻结、保留与新建清单（待原型验货通过后执行）

- **冻结（打 `v1.7.1` Git Tag 归档，保证随时可回滚）**：`web/`、`web_server.py`、`dashboard.py`、`antigravity_plugin/` 重型 Sidecar、`host_adapter.py`、`team_templates.py`、`decision_graph.py`、`codex_watch.py` / `TranscriptWatcher`、`agent_hints.py`、`llm_connector.py`、`code_index.py`、MCP 除 recall 外 7 个工具及多客户端团队路由。
- **保留与修复**：`project_workspace.py` 文件锁与原子写、`StreamingQuoteValidator`、修复 `completion_gate.py:179` 假测试 ID 漏洞（校验 ID 真实存在且 `exit_code == 0`）、`eval/` 骨架。
- **新建薄核（4 模块）**：`hooks/`（三段生命周期注入与 `gate.json`）、`card_extractor`（高信号抽取 + 原文逐字校验）、`project_rebuilder`（全量重建 `PROJECT_BRIEF.md` + 静态复盘页）、`compass_recall`（单只读查证工具）。

### 4. 可观测性与 1 周淘汰红线

- **Trace 落盘**：每次 Hook 判定与拦截自动写入 `traces/<conversationId>/gate.jsonl`（输入摘要、判定结果、理由、拦下后是否补跑测试）。
- **60/40 `pass^3` 对照实验**：从本仓 `DECISIONS.md` 与真实历史构造 **16 题**（10 正常多约束题 + 6 陷阱/残缺/诱使重踩旧坑边界题），每题连跑 3 次，对比「裸 AGY + 现有 `AGENTS.md`/`DECISIONS.md`」与「v2 薄核」。
- **淘汰底线**：如果 1 周真实使用 + `pass^3` 对照跑不赢裸 AGY，或出现明显额外等待/误拦烦扰，**直接承认独立仓库退役**，拆成「1 个全局 Skill + 2 个 Hook 脚本 + 1 份 `<= 200` 行红线文件」。

---

## 五、 未验证项诚实声明

截至当前 Phase 1 文档与原型生成节点，以下环节**尚未实测（标记为未验证）**：
1. AGY `SessionStart` / `PostToolUse` / `Stop` Hook 的真机挂载、`< 1s` 延迟及 `continuationActive` 实测；
2. 真实 1 周编码流中 `gate.json` 拦截次数与“改源码未测”误拦率；
3. 16 题 60/40 `pass^3` 对照裸 AGY 的量化评测跑分。
