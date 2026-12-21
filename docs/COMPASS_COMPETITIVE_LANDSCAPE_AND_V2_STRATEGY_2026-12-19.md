# Compass 竞品全景扫描与 v2 双面活体底座战略调研（2026-12-19）

> **调研来源说明**：本次通过 `gemini-app` MCP 触发 **Carbon (High) + Neon (High) 双模型交叉互审**完成完整检索与事实核验，原始检索缓存保留在本地，不入库。以下严格区分 **【有来源的客观事实】** 与 **【战略推演建议】**。

---

## 一、 现存产品与阵亡/转型谱系全扫描（2023–2026）

### A. 第一代代码地图与文档可视化

| 产品 / 项目 | 核心定位与机制 | 结局 / 真实留存痛点与社区吐槽 | 已被宿主/LLM 吞并的能力 |
| :--- | :--- | :--- | :--- |
| **CodeSee** (2020–2024，融资 \$10M) | 交互式代码地图（Codemaps）、PR 变更影响范围可视化与入职导览。 | **2024 年 5 月 14 日被 GitKraken 收购并下线独立站点**（并非单纯破产清算）。本质死因是“卖维生素而非止痛药”：开源与试点活跃，但免费转付费困难、难证 ROI，在预算紧缩与 AI 冲击下退出独立竞争。 | 静态依赖解析与基础代码导航已被 GitHub Copilot、IDE 及大模型直接对话解析取代。 |
| **Swimm** | 早期做绑定代码行的活文档（Docs-as-Code），防文档漂移。 | **2026 年彻底转型企业级高客单价服务**：下架原按席位计费（\$17.78/\$28）及免费版，转向大型机（COBOL/JCL/PL/I）现代化与 **AI Operability Grounding Layer**（按周售卖 NDA 样本工程 + 专家核验 + 私有化/离线 MCP 交付）。 | 现代中小仓库的基础文档生成与代码解释已被 `CLAUDE.md`、`AGENTS.md` 与 IDE 上下文自动摘要吞并。 |
| **Sourcegraph / Cody** | 跨仓库语义索引、企业级代码搜索与 AI 助手。 | **2025 年 6 月底至 7 月关停 Cody Free、Pro 及 Enterprise Starter**，全面收缩至大型企业客户（个人用户导流至新 agent 产品 Amp）。 | 个人/小团队跨文件语义检索与上下文注入，已被 Cursor / Claude Code / Codex 本地索引内化。 |
| **Understand-Anything** (`Egonex-AI/Understand-Anything`) | 开源多 Agent 管线，扫描仓库生成 `.ua/knowledge-graph.json`，含本地只读仪表盘、引导导览、`post-commit` 增量更新与 MCP。 | 仍属**事后静态代码图谱**：擅长教人看懂代码结构，但没有“开发过程试错、死路、未实现缺口”一等数据建模；大图（10MB+）需用 `git-lfs` 跟踪。 | 局部文件解释、调用链追问正被宿主 Agent 实时检索吞并。 |

### B. 规范驱动开发（Spec-Driven Development, SDD）

| 产品 / 项目 | 核心定位与机制 | 真实留存痛点与社区吐槽 | 已被宿主/LLM 吞并的能力 |
| :--- | :--- | :--- | :--- |
| **GitHub Spec Kit** (`github/spec-kit`) | 开源 SDD CLI 工具包：`/constitution → /specify → /clarify → /plan → /tasks → /implement`。 | 被社区吐槽为“瀑布流卷土重来”：重仪式感、Markdown 碎片化，需求一旦在开发中演化，Spec 很容易漂移失同步。 | 单任务需求拆解与计划生成正被 Claude Code / Cursor 原生 Plan Mode 吸收。 |
| **OpenSpec** (`Fission-AI/openspec`) | 轻量开源 SDD，单一活体规范源 + Delta 变更（`ADDED`/`MODIFIED`/`REMOVED`）。 | 比 Spec Kit 更适合存量项目，但仍高度依赖开发者**自律维护规范文本**，并需频繁清理上下文窗口维持卫生。 | 基础 `proposal/tasks` 模板极易被自定义 Skill/Slash Command 复制。 |
| **AWS Kiro** | 基于 VS Code 的 SDD IDE，先写 `requirements.md` / `design.md` / `tasks.md` 与 Steering 文件再执行。 | 社区吐槽集中于：流程僵化起手慢（前置 10–20 分钟，不适合探索原型）、生成代码冗余度高、过度测试、计费惩罚探索、绑定 IDE 生态。 | Steering 规则文件已被各家 `.claude/rules/`、`AGENTS.md` 标配化。 |
| **Traycer** | 凌驾于 IDE 之上的规划与评审中间层（Plan-first / Review Mode）。 | 与底层 Coding Agent 交接摩擦大，面对宿主原生规划与评审能力（如自动 Review），独立收费阻力大。 | 跨文件规划与评审正被宿主原生闭环吸收。 |

### C. AI Coding 跨会话记忆与图谱层

| 产品 / 项目 | 核心定位与机制 | 真实留存痛点与社区吐槽 | 已被宿主/LLM 吞并的能力 |
| :--- | :--- | :--- | :--- |
| **`claude-mem`** (`thedotmack/claude-mem`) | Hook 自动捕获工具活动 → SQLite + FTS5 存储 → Worker 模型压缩并分层注入新会话。 | 重心仍在“**喂给 AI 省 token**”，而非“给人 5 秒看清全局掌控”；摘要压缩易把关键否定/弯路当废话抹平，不得不补做本地原始归档。 | 轻量偏好与纠错记录已被 Claude Code 原生 Auto Memory 部分覆盖。 |
| **ClawMem** (`yoloshii/clawmem`) | 本地无 API 依赖的检索增强记忆层，将 `.md`/ADR/笔记向量化并配合 Hook 注入。 | 依赖本地 GPU 显存（默认约 4GB VRAM，完整栈需 13–16GB VRAM）或云端 embedding；偏文档库检索，无代码实虚态投影与撞墙轨迹。 | 单宿主持久化已由各家本地文件承担；跨宿主协议尚处窗口期。 |
| **Beads** (`gastownhall/beads`) | 基于 **Dolt**（版本化 SQL）的本地依赖感知任务图谱，用有类型边替代凌乱 Markdown Todo。 | 理念很对（工作语义优于流水账），但 HN 吐槽概念偏重、实现 buggy、AI 高频心流中常忘记主动调用记录；已有更轻的纯 Markdown 替代品。 | 简单任务清单已被各 Agent 内置 Todo/Task 替代。 |
| **Mem0 / Zep / Graphiti / Cognee / Memgraph** | 通用事实抽取、时序知识图谱与多 Agent 记忆底座。 | 独立开发者角度**抽象税与运维门槛过重**（Neo4j/FalkorDB/图库/Embedder），且“对人黑盒”难以直观看清库里到底存了什么；记忆写错极难调试。 | 对独立开发者而言，本地文件 + Git + 轻量 SQLite 的投入产出比远高于重型图数据库。 |
| **Hermes Agent** | 内置 `MEMORY.md` / `USER.md` + FTS5 全文检索的自改进记忆系统。 | 纯文本覆写容易出现漂移（rewrite drift）、压缩损失与前后矛盾，且缺少面向项目的空间实虚视角。 | — |

### D. 会话回放、Git 绑定、宿主原生与前沿标杆

| 产品 / 项目 | 核心定位与机制 | 真实留存痛点与社区吐槽 | 已被宿主/LLM 吞并的能力 |
| :--- | :--- | :--- | :--- |
| **`entire.io` / `entire.com`**（前 GitHub CEO Thomas Dohmke 创立） | 面向 Agent 的分布式 Git Forge，`git push` 时自动把 checkpoints、会话、步骤与 token 绑定到提交。 | 解决的是 **Git 提交与会话的溯源绑定**，但偏团队托管与审计，回顾仍需读大量对话；不是个人 5 秒全局认知图景或技能盲区诊断台。 | 基础会话日志本地归档各 Agent 已自带。 |
| **`vibe-replay`** (`tuo-lei/vibe-replay`) | 一条命令把多宿主日志导出为离线单文件交互式 HTML 回放（含热力图、token/成本统计与 Ask Replay）。 | 极适合 PR 附带回放与个人回顾，但**本质仍是单会话线性回放**，难以合并成“全局版图实虚 + 未实现缺口”地图。 | — |
| **Devin 执行时间线** | 云端异步沙盒 Agent 的完整计划、命令、测试与 PR 执行记录。 | 偏托管黑盒，无法跨本地多工具统一沉淀。 | — |
| **Cursor / Claude Code 原生能力** | Plan Mode、Hooks（`SessionStart`/`PreToolUse`/`PostToolUse`/`Stop`）、`CLAUDE.md`/`AGENTS.md`、Auto Memory（`MEMORY.md`，硬上限 200 行 / 25KB）。 | Plan 文件偏单次执行前审批，执行完即过期；原生记忆只存结论偏好且按位置加载，不保留跨会话探索路径、死路与全盘缺口。 | **彻底吞并**了“独立任务拆解”“单次只读规划”“手写指令文件”。 |
| ***Project Progress Desk*** (`arXiv:2611.13287`, 2026-11) | **最接近 Compass 局部形态的学术原型**：实测 36 个 Claude Code/Codex 项目，以加权验收清单 + **Agent 收据（证据文件与哈希）**驱动进度条，用**深色（有收据实证 Confirmed）vs 浅色（估算 Estimated）**区分真假进度。 | 只覆盖进度与证据核验，尚未纳入“弯路/死路/认知拐点”可视化，也无 AI 第一性原理技能盲区诊断协议。 | — |
| **Binary Ninja *Sidekick 26*** (2026-05) | **逆向工程领域已落地的双面共享状态标杆**：Code Maps + 锚定二进制特征的可编辑 Notebook + 层级可检视聊天树，人与 Agent 共同读写。 | 垂直于逆向工程领域，但其交互范式是最贴切的工业参照。 | — |

---

## 二、 2025–2026 一手学术与产业实证（附边界标注）

1. **Comprehension Debt（理解债）** — Addy Osmani，[Medium (2026-03-14)](https://medium.com/@addyosmani/comprehension-debt-the-hidden-cost-of-ai-generated-code-285a25dac57e) / [O'Reilly Radar (2026-04-13)](https://www.oreilly.com/radar/comprehension-debt-the-hidden-cost-of-ai-generated-code/)：
   - 核心是**速度不对称**：AI 生成代码远快于人类审计速度，绕过了传统 PR Review 这个“虽慢但强制建立理解的环节”，导致“系统理论（theory of the system）”蒸发；且需求在构建中浮现，**试图提前写一份绝对完美的 Spec 来替代理解，成本常高于 AI 执行收益**。
2. **Cognitive Debt & Intent Debt（认知债 / 意图债）** — Margaret-Anne Storey，[`arXiv:2603.22106`](https://arxiv.org/abs/2603.22106) (2026-03-23)：
   - 提出三层债务模型：**技术债**（住在代码里）、**认知债**（住在人脑里：共享理解流失，不敢改代码）、**意图债**（住在文档/制品里：目标、理由、约束缺失或过期）。*（边界说明：该模型属理论框架，非已量化因果效应。）*
3. **Anthropic 编程技能形成随机对照实验** — Shen & Tamkin，[Anthropic Research (2026-01-29)](https://www.anthropic.com/research/AI-assistance-coding-skills)：
   - 52 名学习 Python 新异步库 `Trio` 的开发者随机对照：AI 组平均只快约 2 分钟（无统计显著性），但事后测验**低 17 个百分点**，失分最重的是 **Debugging 与代码阅读**。
   - **关键分水岭在交互模式**：完全委派 / 渐进依赖 / 反复丢给 AI 调试的组均分 **`< 40%`**；用 AI 做概念追问、索要解释并自主排障的组 **`> 65%`**。*（边界说明：仅反映学习陌生库后的即时理解，不可外推为长期能力绝对流失比例。）*
4. **AI 代码可维护性侧证** — GitClear 2026 *The Maintainability Gap*（二手引用：[7Rock Marketing](https://www.7rockmarketing.com/vibe-coding-technical-debt/)，2026-12-09）：
   - 重复代码块 **+81%**、重构动作 **-70%**、隐藏错误（silent failure）**+47%**。从代码侧印证“只增不整、孤立堆叠、静默吞错”正在放大理解债。
5. **HCI 顶会透明性与多任务协同**
   - **Pareek et al. (CHI 2026)**，[*Sensemaking in Multi-Agent LLM Interfaces*](https://saumyapareek.com/papers/chi26a.pdf)（`DOI:10.1145/3772318.3791157`）：透明度不是越多越好的线性旋钮，而是**充分性判断（sufficiency judgement）**；真正有效的是**分歧、多路径、批判与共识**，而非倾倒日志。
   - **Chang et al. (UIST 2026)**，[*Sidekick*](https://arxiv.org/html/2607.17527v1)（`arXiv:2607.17527v1`）：用新近度渐变表示动作新鲜程度，只在需要人介入的异常节点提升显著度。

---

## 三、 高留存非传统空间交互模型（告别“毛球图 + 下拉报表 + 纯时间轴”）

| 为什么传统形态留存极差 | 应该改用什么高留存模型 | 标杆参照与 5 秒机制 |
| :--- | :--- | :--- |
| **全仓库毛球图（Hairball）**：超过 50 个节点即不可读，答不出任何行动问题 | **C4 语义缩放（Semantic Zoom）** | Structurizr / IcePanel：每屏严格限制抽象粒度（≤15 个顶层能力域），不把底层 import 细节铺在首屏 |
| **传统下拉网页报表**：无空间记忆，下次打开又要从头读文字 | **Spec-vs-Reality 实虚矩阵 + 收据双色条** | *Project Progress Desk* (`arXiv:2611.13287`)：实心深色 = **有测试/构建/人工收据的已实证**；斜纹浅色 = **AI 生成但未验证**；空框 = **意图有缺口** |
| **纯时间轴思维导图**：把跨天叠加在同一个模块上的反复返工撕碎 | **演化摩擦热点（Behavioral Hotspots）** | Adam Tornhill *Code Maat* / *Software Design X-Rays*：按“高频修改/重试/回滚”标出撞墙热区 |
| **脱离现实的手绘图**：改几次代码就腐烂失信 | **Artifact-Linked 双面画布** | Binary Ninja *Sidekick 26*：每张节点双向锚定真实文件、Diff、测试回执与失败日志 |

---

## 四、 给 Compass 重构的冷酷战略结论

### 为什么至今没人打通“人眼 5 秒掌控 + AI 一句话盲区体检”？（4 个死结）
1. **“实”与“虚”的真值难判**：没测试收据就涂绿，只会制造虚假繁荣。
2. **失败与死路天然反归档**：Git 只存最终胜出结果，LLM 摘要会抹平“走错三次”的摩擦过程。
3. **双受众信息密度冲突**：直接画给 AI 看的全量数据 = 人眼信息过载；只画给人的极简图 = AI 缺因果证据。
4. **维护成本一旦不为零，留存立刻崩塌**。

### 【战略推演建议】Compass 必须绕开的 5 个致命陷阱
1. 不要再造“更酷的 AST 全仓库依赖图”（重蹈 CodeSee 覆辙）。
2. 不要做成需要人手工维护的 Spec 或任务看板（重演 Spec Kit / Beads 负担）。
3. 绝不把 AI 的“我觉得做完了”当成真值——无收据强制标浅色/未验证。
4. 不引入重型图数据库（Neo4j / Memgraph）或云端抽象税，坚持本地轻量文件/SQLite。
5. 不停留在单向回放（`vibe-replay`）或纯黑盒记忆注入（`claude-mem`），**死磕“人机双面活体底座”**。

### 杀手级新洞见：双面活体底座（Dual-Audience Living State）

以本地 `.compass/` 为唯一无感事实源，最小 **5 类对象**（`Capability` / `Decision` / `DeadEnd` / `Gap` / `Evidence`）+ **4 类有类型边**（`implements` / `blocks` / `discovered-from` / `superseded-by`），并新增一等信号：

> **`Human Understanding Marker`（人类介入 / 理解度标记）**  
> 直接利用 Anthropic 2026 实验结论——系统自动追踪每个模块里“**哪些代码几乎 100% 由 AI 代劳、人类零修改/零追问、且缺少测试收据或反复回滚撞墙**”。  
> 这样一来，当你对着 Compass 说：**“用第一性原理推演我还有哪些没实现的地方、或者有哪些技能漏洞？”**——AI **不再是空洞猜心**，而是有铁证地逐一指出：
> 1. 哪些能力宣称完成却缺乏测试/运行收据（虚空区）；
> 2. 哪些反复回滚/死路暴露了架构边界或心智模型误判（撞墙区）；
> 3. 哪些模块你完全外包给了 AI、理解度处于 `< 40%` 危险带（盲区），并当场甩出 1–2 个反问帮你把理解补回来。

- **面 A（人眼 5 秒掌控视图）**：首屏三块极克制区域——① **C4 实虚能力版图**（深色=实证 / 斜纹浅色=未验证 / 空框=缺口 + 反复撞墙角标）；② **关键拐点与死路墓碑条**（3–5 个关键分叉防重踩）；③ **理解债预警条**（高亮“AI 高产、人低介入、缺收据”的暗箱模块）。
- **面 B（AI 一句话体检协议）**：只读 `compass snapshot --json`（压缩在 2k–6k tokens 内）+ 固定 4 步第一性原理体检提示契约。
