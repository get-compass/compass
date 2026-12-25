---
name: compass-recap
description: 基于 `~/.compass/` 跨会话原始底稿（Antigravity + Codex + 本地未提交改动）生成零黑话、首屏精简、带一键切窗、短指针出处与 3 行新窗接棒锚点的只读项目复盘。当用户问“这个项目现在怎么样了 / 复盘最近几天 / 我之前推翻了什么 / 接下来该干什么”时触发。
---

# Compass Recap（极简只读跨会话复盘口令）

零侵入、不依赖 `git commit`、不靠猜。直接在任何项目窗口里按 3 步走：

## 硬禁令（只读边界）
- **严禁调用任何旧版 `compass` MCP 工具**（如 `project_context`、`query_state`、`open_compass`），防止拖入过期老看板噪音；
- **严守只读复盘边界**：绝不借复盘之名私自执行 `git commit`、`git push`、改业务代码或强行开新窗口。若用户在同一句话里明确要求了提交/推送等写操作，必须**先输出只读复盘，再把写操作分开执行**；
- 只使用 `python -m project_compass.v2_ledger`（`sync` / `brief` / `search` / `read-ref` / `ignore` / `unignore`）以及目标项目自身的本地只读状态。

## 第 1 步：静默同步底稿（不碰目标仓库，原生 UTF-8 无需设环境变量）
```bash
python -m project_compass.v2_ledger sync "<项目绝对路径>"
```
若怀疑历史底稿混入了旧版规则造成的跨项目串台，可一次性加 `--rebuild` 清洗重扫（会自动保留已隐藏的 `ignored_sessions`）：
```bash
python -m project_compass.v2_ledger sync "<项目绝对路径>" --rebuild
```

## 第 2 步：拉取短指针简报（默认 <= 5 KB 一轮直出）+ 按需回读原文
```bash
python -m project_compass.v2_ledger brief "<项目绝对路径>" --days 7
```
遇到方案推翻、分歧、待办或疑似失误时，用关键词检索并回读原文（支持短指针 `<8位会话ID>#L<行号>`），绝不靠印象脑补：
```bash
python -m project_compass.v2_ledger search "<项目绝对路径>" "<关键词>"
python -m project_compass.v2_ledger read-ref "<8位会话ID>#L<行号>" --project "<项目绝对路径>"
```
如果用户在项目窗口里顺手聊过无关杂事，可按需隐藏或恢复（不会删原文，`brief` 末尾会如实注明已隐藏数量）：
```bash
python -m project_compass.v2_ledger ignore "<项目绝对路径>" "<会话ID或前缀>"
python -m project_compass.v2_ledger unignore "<项目绝对路径>" "<会话ID或前缀>"
```

## 第 3 步：按「首屏总览 + 精简三块 + 3 行接棒锚点」输出大白话复盘
- **总篇幅硬约束**：默认控制在 **`<= 2,000` 字、主体力争 `<= 30` 行**（避免长文疲劳；如用户明确要求详版或落盘 `.md` 再展开）。
- **引用格式**：**严禁在正文裸贴本机用户目录绝对长路径**（如 `.../transcript.jsonl#Lxxx`）；对话出处统一写成 `[短标签](conversation://<session_id>)` 并附短行号（如 `会话 62755262 #L205`），项目文档用短文件名 Markdown 链接。
- **固定 5 块结构**：
  1. **首屏 30 秒作战总览（<= 12 行）**：① 今天/近期硬截止或最高优动作；② 各条并行主线一句话现状（每条附 `[进入窗口](conversation://<session_id>)`）；③ 已提交 vs 本地未提交改动概览。
  2. **近期改过哪些方向 / 推翻过什么**：每条用大白话写清“之前 → 为什么推翻 → 现在”，附短标签与出处。
  3. **还没收尾或没验证的事**：只列底稿里有证据撑住的项。
  4. **接下来最该先做的 1–2 件事**：若涉及“问题出在人还是 AI”或“个人技能短板”，**没有记录下人当时怎么判断的证据时，必须诚实标为「推测」**，绝不瞎扣帽子。
  5. **新窗免复制接棒锚点（固定 3 行）**：
     - `接力目标：`（下一窗口唯一要做的 1 件事）
     - `必读入口：`（最多 3 个短文件名或 `[上个窗口](conversation://<session_id>)`）
     - `避坑红线：`（刚推翻的方案或绝不能重踩的 1 条雷区）
