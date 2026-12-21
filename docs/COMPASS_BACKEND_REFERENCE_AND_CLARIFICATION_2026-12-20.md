# 疑点大白话解惑与本地上下文后端参考

> **日期**：2026-12-20
> **复核状态**：核心解释与“本地三件套”参考路线已通过 Carbon 复核（判定：`PASS`）
> **范围说明**：仅整理疑点解释与外部开源技术参考，不修改任何 `src/`、`tests/` 或 `DECISIONS.md` 文件。

---

## 一、先把刚才没看懂的两段话彻底讲透

### 1. 什么是“写死探针、提交记录（`git log`）与测试时间顺序”？

用 3 个生活画面一眼看懂：

- **写死探针**：就像请了一个**只认识你家厨房煤气灶**的安检员。他在你家查得又准又快，但你带他去朋友家（换一个项目），他立马两眼一抹黑，什么也查不出来。我们刚写的 `pulse_signals.py` 里那 3 个检查项，就是只认 Compass 自己那 3 个文件的安检员。
- **只看 `git log`**：就像老板想查你这个月干了多少活，却只翻你的“正式周报”。但你 30 天才交过 2 次周报（`git commit`），其余大量活都是在本地改完就直接交付了——光翻周报，等于啥也查不到。
- **测试早于改代码**：就像你**上午 10 点**刚拿到车检合格证，**下午 2 点**又把发动机拆开重装了一遍。这时候你拿着上午那张货真价实的合格证，并不能证明下午改完的车没毛病。完成检查里如果只核对“有没有一张真的通过记录”，而不核对“这张记录是不是在最后一次改代码之后跑出来的”，就会漏网。

### 2. 为什么“靠选择题测不出真正的技能漏洞”？

两层原因：
1. **刚看完答案立刻做题，只能说明刚才记住了**：第 3 张卡刚讲完漏洞原因，第 4 张卡立刻让你三选一，答对并不代表你下次自己做项目时不会再犯。
2. **分不清是你的短板，还是 AI 犯的错**：假如某天出现了一个缓存毛病，如果历史记录里没留下来“当时是你自己拍板定错了方向，还是 AI 自己写错了代码”，事后你问“我有哪些技能漏洞？”，AI 只能凭印象猜，说不准。

---

## 二、关于卡片与演进串联：先稳内容，再换外套

你的想法非常对：**翻页卡片、时间轴、月度章节，本质上都只是“方便人看的外套”。**

只要底下把真实发生过的事（你说了什么、AI 做了什么、什么时候改过哪些文件、哪次推翻了旧做法）安静攒稳了，上面以后想换什么外套、怎么把跨天的故事串起来看，随时都能换，现在完全不需要为界面形态发愁。

---

## 三、成熟开源技术参考：本地 AI 上下文后端其实非常简单

你觉得“管理上下文很复杂”，其实是因为以前一提“AI 记忆”，大家容易联想到向量数据库、知识图谱、云端服务。但调研 2025–2026 业内已经跑通的开源本地项目后，答案出乎意料地朴素——**几乎所有人最后都收敛到了同一个“本地三件套”**，而且 **Python 3.10+ 标准库全部自带（零额外安装，不需要向量数据库，不需要 Docker）**：

### “本地三件套”各自干什么

| 层级 | 文件形式 | 生活类比 | 作用 |
| --- | --- | --- | --- |
| **1. 底稿层** | JSONL / 工具自带聊天记录 | **小票存根** | 按行往后记流水，不改不动，随时能查回某句话的原文 |
| **2. 目录层** | 单文件 SQLite + FTS5 全文搜索 | **图书目录** | 1–3 毫秒按关键词、文件名或时间找出最相关的几段喂给 AI（不用把整月聊天全塞进去）；就算目录坏了删了，随时能从底稿重新生成 |
| **3. 笔记层** | Markdown（`.md`） | **桌上的活页本** | 放确认过的结论、避坑提醒和复盘；AI 写歪了，你直接打开改两个字就行 |

### 典型数据流（从底稿到外套）

```text
[工具自带聊天记录 + 本地文件改动时间]
                  │
                  ▼ （按行增量记录，不乱删原文）
       1. 小票存根（~/.compass/ 底稿）
                  │
                  ▼ （自动同步建索引，坏了随时重建）
       2. 图书目录（单文件 SQLite + FTS5）
                  │
                  ▼ （问问题时按关键词只抽最相关的几段）
       3. 人眼外套（对话 3 行简报 / 翻页故事卡 / 以后任意新视图）
```

### 3 个最值得借鉴的开源项目

| 项目 | 核心做法（外部公开资料） | 最值得 Compass 借鉴的一点 |
| --- | --- | --- |
| **`thedotmack/claude-mem`** | 用轻量钩子记录会话，底层单文件 SQLite + FTS5 全文搜索，按「先搜标题 → 再看时间线 → 最后拉全文」三步渐进取用，绝不一口气塞满上下文 | **三步渐进查证**：先省上下文，需要证据时再按编号拉原文 |
| **`gastownhall/beads`** | 用平实的 JSONL 记录任务和依赖关系，强调“可版本化、纯文本透明”，不依赖黑盒数据库 | **纯文本透明**：底稿人眼可读、不绑死复杂后台服务 |
| **`dev-mem` / `SAME`** | 原始事件先落 `events.jsonl`，同步整理进单文件 SQLite 索引（当作可重建缓存），只向新对话喂最精简的 ~200 字上下文 | **索引可丢可重建**：永远把原始记录当唯一真身，索引只是加速器 |

---

## 四、打破迷茫：眼下只需要先干 1 件极小的事

不要一口气去想整套大后端。把上面三层拆开后，眼下最稳、最不折腾的第一步只有 **1 个两三百行的纯 Python 小脚本 + 1 个复盘口令**：

1. **脚本只做三件事**：
   - 把工具自带聊天记录里的核心主干（你说的话、AI 的关键结论、原文位置）增量记到 `~/.compass/`；
   - 顺手记录这个项目近期哪些文件改过、最后修改时间是什么；
   - 建一个单文件 SQLite 自带全文搜索的“图书目录”，方便以后按词秒找。
2. **先拿 1 个 Compass 以外的真实项目试跑 3 天**，平时该怎么写代码就怎么写，不提交、不提醒 AI 写卡；第 4 天问一句现状和下一步，看看能不能不用翻聊天记录就答准、而且说得出原文依据。
3. **验证管用了，再往上面盖翻页故事卡、时间轴和更多好用功能。**

---

## 参考来源（外部检索，2026-12-20）

- `thedotmack/claude-mem` 架构分析：[Medium](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQE-uipdVkTcCRbXplI8-2dECex5I0_DhyN2qnTvbmbWUl5VMNY2KXRmo9g7DwpE__g1fVKgmZ-eTR05-3VNQqLBgFryb0GAOQ3V0Jdhsc3br_8IUXtlAppRlU2FWGPhLJhsOYgIFsz6RaLpyBhmaIRaw3BQBFQFvaBMQIKDEq1r0Dr58ScQ6R3WUGjBfPUrMA9tcBNEpfE2McMG3ALs8hVv4R6UdVBqmA__YHsVVgepik=)、[claude-mem.ai](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQGYyyzziO5OJf5Ni-x7ZM19nwsjdrinSYhwDiYWBOpKHPWziDe6BN327jbS67CyunsaSJXYYTqIUkTpA02FwinOYZTweTKTF6sJThtcDdhcyDn0AIvjZ25k8aX2-fs=)
- `gastownhall/beads`：[GitHub](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEaFMuVmE8FPQ9LOZP7RQgL9e30wIU3vLyJHII1OOWzfn7vAMk2r4WA4Jr0FJVAGzYTRiBrwUC6gKHn0qOSLhuIfaoKd6efOCQvFbhlA4_Q6aBmApnWwYF0fzU=)
- `dev-mem` / `SAME` 与本地 JSONL + SQLite + FTS5 实践：[GitHub](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQF6pZVlK4kAh3dvZhDfHhXXwtI0If-uMKhcXD0opK2JB2io0Oafqs8oQENgxrgyUTf6Y4VblZG4rBaM1VCgR_renxoPqs6niI6ZOVdSnnnP2DKq-IHSIxblx7DK)、[statelessagent.com](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQEq-iwiljz47TzAjYR1MmXKtTHsNdpy3ZdB0NnphL1WMulflqUjRYF9nAYWDMtlg3z1mmyeo5LSc30kL1imupQOS5Gp1mG-lnzruBV5lUkPNe0DCXS4Q==)、[ShareUHack (FTS5 progressive disclosure)](https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQHWSAPh2olxJR_hvA3w_dLTQhrtLUuBQ4kB2TqTMFUq9M7em2eyrTYoiM0ODyohtqJYhLYYYpcuVakpq1aNS0x5qlmLCLROxvwHQt6Xu5bIsOzqfYhCQrcyRkkf6rQHHnrvsv8DvlfHtOdGwIFgNcfu0F7dvO5EAEMIII7NZQEHaT80c10dkg==)
