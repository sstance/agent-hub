# agent-hub

> **星型主脑 × 独立项目 Bot 多智能体编排框架** —— 用一部手机（飞书）完成日常所有接需求、修 Bug、早间定时跑数与审批回发，同时保持主 Codex 侧边栏 **零污染**。

[English](./README.md) · **简体中文**

---

## 核心特性

1. **主脑 × 独立项目 Bot（最小权限上下文隔离）**：每个项目拥有独立的 `bots/<id>/` 与 `MEMORY.md`，彼此隔离绝不串台。
2. **`ask-master` 按需问答与精准裁剪**：子 Bot 缺跨项目能力时主动向主脑提问，主脑只裁剪回传所需片段（≤800 字），不把全量信息硬塞给子 Bot。
3. **主 Codex 零污染**：自动为每个 Bot 分配隔离 `CODEX_HOME`（仅软链登录态与 Skills，会话库完全独立），只读任务支持 `--ephemeral` 无痕运行。
4. **Script-First 早间定时调度 + 主脑晨报**：固定取数/写表优先跑确定性脚本（按业务日幂等防重跑），仅失败时唤起对应子 Bot 诊断，并由主脑汇总晨报。

---

## 快速开始（Python 3.9+，零外部依赖）

```bash
# 1. 检查本机已安装的 CLI 引擎（codex / agy / claude / lark-cli）
python3 -m cmd.cli doctor

# 2. 初始化私有工作区（与开源代码仓库物理隔离）
python3 -m cmd.cli init --workspace ~/.agent-hub

# 3. 注册项目 Bot
python3 -m cmd.cli bot add analytics \
  --name "Analytics Pipeline" \
  --dir ~/projects/analytics \
  --harness codex \
  --keywords "analytics,report,metrics"

# 4. 写入项目专属记忆（自动同步刷新 master/INDEX.md）
python3 -m cmd.cli memory add analytics "每日指标统一按 T-1 口径统计"

# 5. 测试子 Bot 按需向主脑提问
python3 -m cmd.cli ask-master --from analytics --query "feishu verify"

# 6. 预览隔离 Codex 执行计划（零污染 ~/.codex）
python3 -m cmd.cli run analytics "检查今日报表任务" --ephemeral --dry-run

# 7. 启动原生 Stdio MCP 服务（供 Codex / Claude Code 子 Bot 直接调用 ask_master）
python3 -m cmd.cli --workspace ~/.agent-hub mcp serve

# 8. 运行早间定时任务并预览晨报卡片推送
python3 -m cmd.cli --workspace ~/.agent-hub schedule run --notify --dry-run
```
