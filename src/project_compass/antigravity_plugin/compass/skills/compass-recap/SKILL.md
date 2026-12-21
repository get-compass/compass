---
name: compass-recap
description: 基于 `~/.compass/` 跨会话原始底稿（Antigravity + Codex + 本地未提交改动）生成零黑话、带原文指针的项目复盘。当用户问“这个项目现在怎么样了 / 复盘最近几天 / 我之前推翻了什么 / 接下来该干什么”时触发。
---

# Compass Recap（极简跨会话复盘口令）

零侵入、不依赖 `git commit`、不靠猜。直接在任何项目窗口里按 3 步走：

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

## 第 3 步：按 4 块输出大白话复盘（零黑话、附原文指针）
1. **现在做到哪了**：分开讲清“已提交的”和“还在本地未提交的”。
2. **近期改过哪些方向 / 推翻过什么**：每条附真实原文摘要与 `source_ref`（文件名 + 行号）。
3. **还没收尾或没验证的事**：只列底稿里有证据撑住的项。
4. **接下来最该先做的 1–2 件事**：若涉及“个人技能短板”，**没有记录下人当时怎么判断的证据时，必须诚实标为“推测”**，分不清是 AI 失误还是人的判断问题就直说。
