---
name: compass-recap
description: 基于 `~/.compass/` 跨会话原始底稿（Antigravity + Codex + 本地未提交改动）生成零黑话、首屏精简、带一键切窗与原文出处的项目复盘。当用户问“这个项目现在怎么样了 / 复盘最近几天 / 我之前推翻了什么 / 接下来该干什么”时触发。
---

# Compass Recap（极简跨会话复盘口令）

零侵入、不依赖 `git commit`、不靠猜。直接在任何项目窗口里按 3 步走：

## 硬禁令
- **严禁调用任何旧版 `compass` MCP 工具**（如 `project_context`、`query_state`、`open_compass`），防止拖入过期老看板噪音；
- 只使用 `python -m project_compass.v2_ledger`（`sync` / `brief` / `search` / `read-ref` / `ignore` / `unignore`）以及目标项目自身的本地文件/Git 现场。

## 第 1 步：静默同步底稿（不碰目标仓库）
```bash
python -m project_compass.v2_ledger sync "<项目绝对路径>"
```
只读取工具自带聊天记录（用户原话、AI 回复结论、原文行号位置，写入前做单行常见密钥脱敏）和本地文件改动时间，写入 `~/.compass/projects/<哈希>/`。

## 第 2 步：拉取跨会话脉络 + 按需核对原文
```bash
python -m project_compass.v2_ledger brief "<项目绝对路径>" --days 7
```
遇到方案推翻、分歧、待办或疑似失误时，务必再用关键词检索并回读原文，绝不靠印象脑补：
```bash
python -m project_compass.v2_ledger search "<项目绝对路径>" "<关键词>"
python -m project_compass.v2_ledger read-ref "<source_ref>"
```
如果用户在项目窗口里顺手聊过无关杂事，可按需隐藏或恢复（不会删原文，`brief` 末尾会如实注明已隐藏数量）：
```bash
python -m project_compass.v2_ledger ignore "<项目绝对路径>" "<会话ID或前缀>"
python -m project_compass.v2_ledger unignore "<项目绝对路径>" "<会话ID或前缀>"
```

## 第 3 步：按「首屏总览 + 精简三块」输出大白话复盘
- **总篇幅控制**：默认控制在 **1,500–2,500 字以内**（避免动辄七八千字长文疲劳；如用户明确要详版或存档 `.md` 再展开）。
- **引用格式**：**严禁在正文裸贴本机用户目录绝对长路径**（如 `.../transcript.jsonl#Lxxx`）；对话出处统一写成 `[短标签](conversation://<session_id>)` 并可附短行号（如 `会话 a39d1c2a #L422`），项目文档用短文件名 Markdown 链接。
- **固定结构**：
  1. **首屏 30 秒作战总览（<= 15 行）**：① 今天/近期硬截止或最高优动作；② 各条并行主线一句话现状（每条附 `[进入窗口](conversation://<session_id>)` 一键切窗）；③ 已提交 vs 本地未提交改动概览。
  2. **近期改过哪些方向 / 推翻过什么**：每条用大白话写清“之前怎么做 → 为什么推翻 → 现在改成啥”，附短标签与出处。
  3. **还没收尾或没验证的事**：只列底稿里有证据撑住的项。
  4. **接下来最该先做的 1–2 件事**：若涉及“问题出在人还是 AI”或“个人技能短板”，**没有记录下人当时怎么判断的证据时，必须诚实标为「推测」**，绝不瞎扣帽子。
