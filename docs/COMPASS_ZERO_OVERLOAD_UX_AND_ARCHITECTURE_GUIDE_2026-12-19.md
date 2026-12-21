# Compass 底层原理拆解与“零头大”产品形态调研报告

> **日期**：2026-12-19
> **调研方式说明**：按 `gemini-research` 技能规则 3，本次因服务重启后 `gemini-app` MCP 未挂载，已降级为多轮实时 Web 检索（涵盖 2025–2026 HCI 研究、消费级高留存产品 UX、游戏回归设计与 Ephemeral / Generative UI 趋势）并结合本仓库真实源码交叉整理。
> **文档边界**：全文严格区分「**外部来源事实**」与「**Compass 第一性原理推演**」；本文档仅做原理解析与产品形态调研，**不修改**任何 `src/`、`tests/` 业务代码。

---

## 第一章：彻底拆开你看不懂的 3 个黑盒（基于本仓真实代码）

很多 AI 帮你写的代码听着高大上，其实拆开全是朴素的生活智慧。下面按「**它现在怎么干活 → 为什么被迫这么设计 → 如果重做怎么大幅瘦身**」三步，带你一次看透 Compass 最核心的三个底层黑盒。

### 1. 记忆存储（[project_workspace.py](../src/project_compass/project_workspace.py)）

**生活类比**：把 Compass 的本地账本想象成一家小店记账：

| 代码里的组件 | 文件路径与行号 | 大白话类比 | 干什么用 |
| --- | --- | --- | --- |
| `state_path`（`state.json`） | `project_workspace.py:84-85` | **桌上那本厚总账本** | 存所有“当前热数据”，方便整体查看 |
| `wal_path`（`events.wal.jsonl`） | `project_workspace.py:88-89`, `155-199` | **门口的便利贴** | 每来一笔新账，先往便利贴末尾追加一行，不立刻翻开重抄总账；攒够或压实再统一合并（`_compact_wal_locked`） |
| `cold_tools_path`（`events.cold.tools.jsonl`）+ `cold_offsets_path`（`cold_offsets.tsv`） | `project_workspace.py:92-97`, `496-537` | **地下室储藏间 + 页码目录** | 只把最近 `240` 条纯工具记录留在手边，更老的纯工具碎渣搬进冷文件；查哪条就按目录里的“字节偏移量 + 长度”直跳过去抽出来 |
| `interprocess_file_lock` | `project_workspace.py:204`, `335` | **记账室的门锁** | 防止网页端、后台监听、CLI 两个程序同时改同一本账把文件写花 |

- **为什么被迫这么折腾？**
  最早每记一笔小账就全量重写 24MB 的 `state.json`，写一次卡一次。于是不得不往里塞进“便利贴（WAL 追加写）+ 地下室分层（冷热分页）+ 文件锁 + 写坏尾部自动截断（L164-L175）”，等于手搓了一个微型数据库。
- **第一性原理真相（Compass v2 推演）**：
  之所以要把存储搞得这么重，根因是旧版 Compass 把 Antigravity 自己已经存好的 **22,168 条流水**又原封不动复制了一遍（而且其中 **87% 都是工具调用碎渣**）。
  如果 v2 改成「**只存原生日志的文件名+行号指针 + 几十 KB 的不可变复盘小卡片**」，这堆复杂的 WAL / 冷热分页 / 文件锁逻辑，大概 **80% 都能直接砍掉**。

---

### 2. 读取日志（[transcript_watcher.py](../src/project_compass/transcript_watcher.py) 与 [antigravity_adapter.py](../src/project_compass/antigravity_adapter.py)）

**日志到底长啥样？**
Antigravity 每次对话生成的 `transcript.jsonl`，本质上就是一个**按行往下追加的纯文本聊天流水账**——每一行是一条独立的 JSON 记录（你说的话、AI 的回复、调了什么工具、拿回什么结果）。

Compass 读取它，核心靠 **3 个防翻车小动作**：

1. **书签续读（`last_byte_offset` + `_load_cursor` / `_save_cursor`，`transcript_watcher.py:254-310`）**
   就像看厚书夹书签：程序记下上次读到了第 `N` 个字节，下次来直接 `seek` 跳过去，只读后面新长出来的那几行，绝不从第 1 页重翻。万一发现文件突然变短了（说明被清空或轮转重置），就自动把书签归零重读（L339-L341）。
2. **首次截尾防卡死（`max_initial_read_bytes` / `tail_trimmed`，`transcript_watcher.py:344-352`）**
   如果第一次接手一个已经攒了几十 MB 的老对话，从头扫一遍开机就会卡死；所以它先从文件**最末尾**往前切一段来读，保证秒启动。
3. **半截行保护（`transcript_watcher.py:1-4`）**
   AI 正在往日志文件里“边说边写”时，最后一行可能写了一半还没落下换行符。代码会避开没写完的半截行，等它落完再解析，防止报 JSON 语法错误。

- **当前真正的问题（Compass 推演）**：
  “怎么把字稳稳读进来”这一层其实已经做得比较成熟了；真正拖后腿的是**下游筛得太宽**——把大量工具调用噪音原样吞进了账本，导致真正值钱的「你拍的板、推翻的死路、跑通测试的硬证据」全被埋在沙子里。

---

### 3. 怎么做缓存（[web_server.py](../src/project_compass/web_server.py)、[project_workspace.py](../src/project_compass/project_workspace.py)、[dashboard.py](../src/project_compass/dashboard.py)）

**生活类比**：后厨提前炒好、装盒贴封条放进冰箱的**“预制菜”**（`dashboard-state-cache.json`，`web_server.py:57`）。你每次点开页面，只要原料没变，直接端预制菜出来，不用每次把 2 万条流水重新炒一遍。

代码里用了 **3 招保鲜机制**：

1. **两行快验（`load_dashboard_state_cache_from_paths`，`web_server.py:201-235`）**
   这个缓存文件只有两行：**第 1 行是“封条头”**（记录版本号、项目 ID、文件指纹），**第 2 行是整包结果数据**。打开时先**只拆第 1 行**核对封条，没过期就直接把第 2 行的原始字节原封不动吐给浏览器，连重新解析 JSON 和重新打包都省了。
2. **6 项文件指纹（`state_stat_signature`，`project_workspace.py:320-326`）**
   封条上印着 `state.json`、`events.wal.jsonl`、`events.cold.tools.jsonl` 这 3 个文件的**（修改时间, 字节大小）**——一共 6 个数字，外加 `code-index.json` 的指纹（`web_server.py:213, 224-227`）。只要这几个数字一个没变就秒开；只要多 1 个字节或时间变了，封条立刻作废重算。
3. **只炒新菜（`ProjectionReducer` + `since_version`，`dashboard.py:927`, `web_server.py:1609-1656`）**
   网页定期来问：“第 `N` 版之后有没有新菜？”如果版本号没变，直接回“没变化”；如果只多了 3 条新记录，就只在旧结果上顺手叠这 3 条，不推倒重来。

- **缓存最容易踩的两个坑**：
  - **漏算封条**：改了某个关联文件，但指纹没把它算进去，结果你一直看到的是**旧假象**；
  - **旧进程赖着不走**：后台残留了一个老服务进程，手里死死抱着内存里的旧缓存不肯退，你以为代码没生效，其实是旧壳子还在跑。

---

## 第二章：深度调研——难道真的没有“不头大”的产品展示形态吗？

### 1. 第一性原理诊断：为什么你一看到 17 格面板就头大？

**外部来源事实**：
- 根据 John Sweller 的认知负荷理论（Cognitive Load Theory）与希克定律（Hick's Law），工作记忆容量非常有限；当界面把十几项指标、状态标签、进度条平等地铺满首屏时，会制造严重的**外在认知负荷（extraneous cognitive load）**——用户还没开始理解项目，脑力先耗光在“我要先看哪一块”的阅读理解上。
- 2025–2026 年 CHI / UIST 围绕 AI 编程助手的 HCI 讨论直接点名了两个现象：**驾驶舱过载（Cockpit Overload）**与 **“我才不读这一大堆字（I'm Not Reading All of That）”**——开发者真正卡住的瓶颈早已不是“写代码”，而是**在被 AI 改得面目全非后，低成本地把大脑上下文接回来**。
- 传统仪表盘假设“数据越多 = 价值越高”，但人脑天然是**按故事思考**的。打开工具的那一刻，人脑其实只想先知道 3 件事：**现在稳不稳？哪儿卡住了？下一步干嘛？**

**对 Compass 现状的推演**：
之前 `v2-mvp.html`（17 格高密度面板）之所以让你“一看到就头大”，根本不是配色不够酷，而是犯了同一个经典病：**把“后台采集了 17 项数据”误当成“首屏必须同时摆出 17 个框”**。只要还逼人冷启动去做全屏扫描，任何工具（包括 `vibe-replay`）都打不过“直接问 AI 一句话”。

---

### 2. 跨行业真正“一眼不头大、天天愿意开”的 5 种非仪表盘形态

为了跳出开发者工具的“驾驶舱诅咒”，本次重点横向调研了消费级健康、知识回顾、电子游戏、高效启动器和 2025–2026 AI 新交互范式：

| 形态 | 真实标杆（外部事实） | 核心机制 | 为什么一眼不头大 | 对 Compass 的启发与局限（推演） |
| --- | --- | --- | --- | --- |
| **1. 一句话总评 + 逐层剥洋葱** | **Oura / Whoop / Apple Health**（健康监测）、**Linear**（聚焦视图） | 几十条原始指标压成 **1 句人话结论 + 1 个主状态**；想追问“为什么”，点进去才一层层展开曲线与明细 | 首屏只给“结论”，绝不把 15 条原始折线图倒在你脸上；符合系统 1 直觉 | **启发**：复盘/体检入口永远先给 1 句人话判断，源码/测试证据默认折起来。<br>**局限**：光有分数不够，必须挂钩你项目里真实发生的“转折与盲区” |
| **2. 3 分钟翻卡流（一次只看 1 件事）** | **Readwise Daily Review**（卡片复习）、**Spotify Wrapped**（年度故事）、**Linear Pulse** | 把信息拆成原子卡片，一屏只聚焦 1 个观点，明确框定时间盒（“3 分钟刷完”） | 靠“翻页/点下一步”把被动阅读变成轻量通关，专门治好“存了一堆永远不看”的收藏家谬误 | **启发**：**极适合周/月/日复盘！** 用 4 张翻页故事卡代替一整张长网页。<br>**局限**：不太适合开发过程中快速排查某一行具体报错 |
| **3. 游戏“前情提要” + 单焦点主线** | **RPG 回归体验**（如《巫师》“Previously on…”）、**游戏 Quest Log** | 隔两周重开游戏，绝不甩给你 50 行任务大表；先放 **3 条“上次玩到哪了”**接上记忆，画面上永远只钉 **1 条当前主线**，其余全收进二级抽屉 | 专为“断档回来、脑袋空白”设计，彻底消灭重启时的茫然与瘫痪 | **启发**：**最契合你“两天没看项目回来一秒接上”的痛点！**<br>**局限**：需要准确挑出“唯一主线”，否则主线本身也变成噪音 |
| **4. 随叫随到、用完即走的无看板微视图** | **Raycast / Flow Launcher** + 2025–2026 **Ephemeral / Generative UI**（如 Google A2UI、AG-UI、MCP 生态） | **彻底消灭常驻浏览器标签页！** 平时完全隐身；你一开口问或按快捷键，当场只生成 1 个贴合此刻问题的小互动视图，看完即散 | **出现即有用，用完即消失**；开发者每天打开 Raycast 50 次却不累，正因为它不抢桌面常驻视线 | **启发**：跟 AGY 原生 `generative_ui` 天生绝配，你问什么才临时画什么。<br>**局限（外部警示）**：布局老变会破坏“肌肉记忆”，必须限定固定的少量组件模板与阅读顺序 |
| **5. 被动推送 / 播客式听觉简报** | **NotebookLM Audio Overview**、Slack/飞书晨报摘要 | 把沉重文档直接压成 5 分钟双人播客或 3 行晨报推送 | 把学习/复盘塞进散步、通勤等“不盯屏幕”的碎片时间 | **启发**：适合月度大复盘或长项目回顾的加分项。<br>**局限**：无法替代开发现场的精准查证与交互追问 |

> **一句话规律**：所有真正被人天天打开、不累眼的工具，都在遵守 3 条铁律——**① 默认隐身/用完即走；② 首屏先给人话结论，不摊原始数据；③ 一次只讲 1 件事（严格时间盒）。**

---

### 3. 为什么之前的原型一直觉得拧巴？（关键洞察）

我们之前犯了一个隐性错误：**硬把两种完全不同频率的使用场景，塞进了同一张静态网页大屏里。**

- **高频场景（平时写代码 / 隔两三天回来接手）**：
  你根本不想打开第二个网页。你需要的是 **形态 3（3 行前情提要 + 1 条当前主线）+ 形态 4（问一句才临时冒出来的小视图）**。
- **低频场景（每天/每周/每月停下来做一次深度复盘）**：
  这时候你需要的是 **形态 1（先看一句总评）+ 形态 2（整屏只看 1 张、翻 4 张就完事的“故事卡”）**，而不是给你摆 17 个框做阅读理解。

---

## 第三章：收敛出的 2 条“零头大”演进路线（供拍板）

下面严格按大白话讲清四件事：**界面怎么变 / 背后怎么改 / 易错点怎么兜底 / 怎么验收对比**。

### 路线 A（推荐）：「平时零看板 + 复盘 4 张翻页卡」（形态 2 + 3 + 4 融合）

1. **界面/呈现怎么改**
   - **平时开发完全没有常驻大看板**。你在 AGY 对话框里说一句“看我当前的 Compass 体检一下”，它只回你 **3 行前情提要 + 1 个最该补的盲区 + 按需临时画的 1 张迷你图**（看完就散）。
   - **只有你主动想复盘时**，才打开一个极简的 **「4 张翻页故事卡」**——整屏永远只躺 **1 张卡**，每张不超过 **60 字大白话**：
     1. *这阵子真正做成了啥*（带测试实证）
     2. *绕开了哪条死路*（免得下次又让 AI 踩坑）
     3. *哪块 AI 写了但你还糊涂*（标出理解债）
     4. *只问你 1 个小问题或 1 个下一步确认*
     想核对原始代码或日志行号，点卡片底部“展开小字”才看得到。
2. **背后怎么改对应模块**
   - 后台继续用现有的“书签续读”机制悄悄监听日志，但把 **87% 工具碎渣挡在门外**，只记录原生日志行号指针和少量精炼复盘卡（不再重复复制 24MB 流水）。
   - 修复已实锤的两个底座漏洞：`completion_gate.py:179`（不许假证据 ID 过关）与 `mcp_server.py:502`（兜住异常不断线），对外收敛成 1 个随叫随到的查证入口。
3. **最易出错的边界怎么兜底**
   - **防 AI 瞎编**：每张故事卡的结论必须绑定真实存在的日志行号或代码路径，核验对不上直接丢弃，绝不硬凑 4 张卡。
   - **防“布局老变记不住”**：即使临时画图，也固定死 3 套极简模板（前情提要 / 翻页卡片 / 盲区对比），不放任 AI 每次瞎设计新页面。
4. **怎么验收与对比效果**
   - 拿本仓真实最近 2 周数据生成一个 **1 分钟可翻页的“4 张故事卡”样板**，亲自盲测：**冷启动 5 秒内能不能一眼看懂且完全不头大？** 对比之前的 `v2-mvp.html`（17 格面板），如果仍然想关掉页面，就果断退到路线 B。

---

### 路线 B：「纯对话 + 无界面引擎」（彻底砍掉所有自建 HTML 前端）

1. **界面/呈现怎么改**
   - 彻底删掉/冻结所有自建网页看板和侧边栏界面。Compass 对外**零界面**，100% 退化为你跟 AGY 聊天时的一个“隐形账本 + 体检口令”——你需要时直接喊一声，结果以短表格或 Markdown 复盘文档给你。
2. **背后怎么改对应模块**
   - 保留并瘦身底层日志筛选、原件指针、测试门禁修复和 1 个只读查证工具；冻结 `web/` 和侧边栏静态前端维护。
3. **最易出错的边界怎么兜底**
   - 怕聊天窗口滚过去找不到？每次深度复盘自动顺手落盘一份带日期的短 Markdown 文档到仓库里，想翻随时能翻。
4. **怎么验收与对比效果**
   - 连续 1 周只用口令做体检与复盘，看自己到底会不会主动喊它；如果连喊都懒得喊，说明真正需要的只是修好 `AGENTS.md` + 测试门禁，连独立记忆工具都可以进一步极简。

---

## 参考来源（外部实时检索，2026-12-19）

- *Why Traditional Dashboards Fail / Narrative UI & Progressive Disclosure*（Cognitive Load Theory, Hick's Law, Oura/Whoop/Linear patterns）：[Medium](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQE1Dt0oyN4kJ5LuSxDzQPmbfTC-bfIOhGxrMUSOFwbwgDqBla0b36_xrV0c19o9-4Tn5UZ83TJmqUr405I-gKgPfZiToSD8Rm1UPwb_yep4rfspGsoE9lNVYgmtMCiDJ54Qmh8SwCAiU08u47D0P1JEx0zoyIvsvK1zIiJQxNW2E4nLCWkU1KUaTe8kEicoBPablDhOtgHZ9yIizg==)、[MetricDust](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQHkE7CrY0YA-9jfn3tExbTfxAx6wBcbiHbau_khm20VBOOw-D_qh4Tjb8ZMiy2arptsnjcALZv5-IdqAs2wdFwdCvd0bEa7SuSH9YblttZf-m2Eg4jSvpZvIT6ZJ75k4owtwtAhpdOXeJLl0KBtPRJDRCICFw==)、[UX Collective](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGzJ-ovbFb8CEKHP8K5QvD0MSdQO92dH2cwJgB04AV9pJRkgYz8aRbdgP3S-CJYNiHQo2FT753CItwncDfVWfKu_yAbXemR_XkfS7WlXllzf1HY0CvJh3ICW6jlDO23G_gPQOgVKmtQ9k_wDiO1)
- *CHI & UIST 2025–2026: Developer Sensemaking, Cockpit Overload & Constructive Friction*：[umich.edu](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEGj6mRAXedLc6Yxekv6sroXsLSBLXz4A2zIjQsIom9R4hHXgfO0q8Iz4rnl7JTGOIDpomoLJHK4S32bcGPtwoZgNfvBRzJ4QWih1rXGcPZka0-PLBpm3TUvZ2YDJutyhN5eOJld2ulyvVicto5niL752MbOmFPwULieSyc0fSfRjjvyk-pq4Iar7TbWmV98HFTnAeE1ldxwuBX)、[github.io (CHI/UIST workshop)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGwJ9g1zi-U9g47OSAp7FESqho86UvWROcP83vGjG18grBAujpgYzdMal0MOToVqU-Da9yRUWa4wn8wQEucXDiyBzRfAhY3ptVrvNVyYipYMQUcDIeMWbbEwKz0M8rGOhAJpfv79G0=)
- *Ephemeral UI / Generative UI / A2UI & AG-UI (2025–2026)*：[Medium (Ephemeral UI)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQHLCGUs-YgjHdh0Cmp-w9ZHLWSJrYjwHUUsQFl0LIg-bjxai6--_DeFnOLXZeTbcKs5CjFA98d9AbRLict1uaCETbN6sIT6eKf_nPpQaSaKtOEPdXP1aovtBFvmSIW8kkikd4mL0BhTKsCi2eSfXG_kqaS0uKg4Hj8sXsGg8BQIfVNTEN_VaVK6ZD5TY8Uc_QZE)、[Eleken (GenUI & Muscle Memory Risk)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQHLnyhoZr4TT-UyKSDTVDXjW_RnxXGlFk-fKqqyxVGO9XtkMBf-fnCCSn-L7e1a8fwVegPq22tlY4Rbx2xUiRS7WzbSQPeHa3ssJJy-5FEDRxOzzOq2nnpHVKM7rArzCWAxARU=)、[Orizon](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQF7V15I_O3OVli6IiiFH02CvTwToNjrrldonZxOkWiRNAjddAIo3tAD5YR48A8A3z8NC5U2FW47FD4m8qy66VyJrhfx789lyf4q3jUB43B_KJBHlKWFSICLj-1cj4WmcTPOJjYJNHT9V6d9yiXkVUMQczPbRDDz2j2FYDBMtUZXOiI-YTz9Zo68vsRSX_mwLaG2nWFkhA==)
- *Returning to a Game / "Previously On..." & Quest Log UX*：[Game Developer](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQF9yNmoB51Aw3XzUIoIzKLj8lK0RgfWAMAdQQjsAmuhwOU3Mds2CBbvWpvAOHKnf2RNxkVwneYgCa2RTNZkovR6LGwNWq6ClUZ3DI-lAr91dy0Fv1LpxkPBYyBln6h_EM2Ojoq6XmRJKld5sWQXo-eEoKV7EF1GFtCuDm9Zj7kxqfnShPwyYgvn2Q==)、[Stray Spark Studio](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEdzi9c8I0bLgErp4LBhjgDhG1_Qy059JIMrXYxJrrxlB85FfyUSAhjAiUYz_SUdaO3f7ftcCdmEruE44p0Bcdusny_IQTHF8MCxdcxo_yKO4N8J7uyfMSqWU-ZIEZot7rbzQUpKWKFbyj1qcHC3skZy2kNMQ==)
- *Readwise Daily Review / NotebookLM / Daily Dev Tools Without Dashboard Fatigue*：[Readwise](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEj5YOawxri08RLB5J9DqoXnmMj11DfWEWCB1S23ODIYUd_LJjL3Kq8E6FxbfN-LXfleiHYB4UOHhDCgu5WsRLuiTMONIszHTNOhKiYdpykzy3O_4s0HwPX2XQt37SEMfbOpb00DGxPcw==)、[UW-Milwaukee (NotebookLM)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQETD40PzOIVvlFBsmJzdW5-ok62c6vC0POuLt4jc1dS7mNw8ebCwPJN4LHEZytTz2Y2qpE4WpFX70Kiuuzb6prHeww-Y537LQDjBKSdwDy4_1uariCIXsHRsRqHcXfpP0ixmX6QEqYUAlzn2CV6HoDSOKGs4Zf8T-i43stEkhSQ8PH5J9Th7bIMGOqgPc4_Y8TfZKNAWA==)、[Simpl.sh](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQF1gMaDmB29-62zWsHs1QSVUimIPXoO35U3ZVjWjoUanSuorAbbeEqUDqILzexYlgXAuyLzVteAE5i5KQ2MbjLlTSYNrfueXNyffZuK0vXz1JyE3c4CP1qINtgpwzVV4f1YjDa_2iZtjLETlx3b9jY5JRnuY1emmF98q-v8znLA-zo20Tb9bCLN4Pm)、[NetSnippets](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQFSYRjCFezZ820VFiZgU_z-64tLgtHkxUUew0zl5Qki0LuKQCHRFAezmnLOHUbWBb4LhnHSRLfRZMOoR02DDUb4pgOORB2K5Ze9YYqsDM8-Ghu0rfCuaussITk_QIr2ytCnoL32X8GN-4Rz0YsYhqygvFU8Qz0Dsin81o40p69nIsj9aq0t2I-tKUh-aQ==)

---

## 本仓核查状态

- 本文涉及的 3 个黑盒行号均已在本仓现场核查（`project_workspace.py`、`transcript_watcher.py`、`web_server.py`、`dashboard.py`）。
- 未验证项：本次新提出的「4 张翻页故事卡」交互原型尚未制作与进行真人盲测；`gemini-app` MCP 通道在服务重启后当前未挂载（已如实降级为 Web 检索）。
