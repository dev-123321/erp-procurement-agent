# /goal 目标模式

借鉴 Pi / Codex 的 goal 机制：普通 prompt 只说"下一步做什么"，
`/goal` 说的是"什么必须成为真"。设定后 Agent 跨轮自动推进，
直到审查器对照工具证据判定达成，或卡住、用完轮次预算停下等你。

## 用法

在聊天框输入（输入 `/` 会弹出命令菜单）：

| 命令 | 作用 |
|---|---|
| `/goal <目标>` | 设定持久目标并立即开始推进 |
| `/goal` | 查看当前目标状态（不调用模型） |
| `/goal pause` | 暂停（当前轮结束后不再自动续跑） |
| `/goal resume` | 恢复暂停/受阻的目标，继续推进 |
| `/goal replace <新目标>` | 换掉当前目标 |
| `/goal clear` | 取消目标 |
| `/goal help` | 查看用法 |

中文别名也可用：`/goal 暂停`、`/goal 继续`、`/goal 取消`、`/goal 状态`。

示例：

```text
/goal 查出低于安全库存的物料，逐个比价，5 万元预算内给出补货方案
/goal 把 A 物料补到 100 件，选信用评级最高且单价最低的供应商下单
```

目标上方有横幅显示状态与已用轮次，可直接点暂停/继续/取消。

## 机制

1. **持久目标**：目标按会话存 MongoDB `goals` 集合，刷新页面、
   重启后端都不丢；同一会话同时只有一个目标，已有未完成目标时
   `/goal <新目标>` 不会静默覆盖，要用 `replace` 确认。
2. **跨轮续跑**：每轮结束，Harness 审查器（RubricMiddleware grader）
   对照由目标生成的完成标准判定 `satisfied / needs_revision`。
   未达成且预算未用完时，系统自动注入续跑指令再跑一轮，
   不需要用户再发一句"继续"。
3. **证据判定**：完成不看模型自述，只看审查器对照工具证据
   （库存数字、报价、订单号、审批结果）的判定。审查器没给出判定
   时目标转 `blocked`，绝不假装完成。
4. **预算兜底**：自动续跑轮次上限 `GOAL_MAX_TURNS`（默认 3，
   `.env` 可调，1~20）。用完转 `paused`，`/goal resume` 再续一轮预算。
   用户在目标推进期间发的普通消息带目标上下文，但不消耗续跑预算。

## 采购安全线

Pi 是编码 Agent，目标模式可以放手改文件；采购场景多了三条线：

- **不绕过审批**：下单/改单/出入库照常触发人工审批中断，
  目标转 `waiting_approval`；批准后自动继续推进并判定是否达成。
- **写后不自动续跑**：一轮里尝试过写工具但目标未被判定达成时，
  停下转 `blocked` 等人工核对，防自动续跑重复下单。
- **拒绝不重试**：用户拒绝审批后目标转 `paused`，
  不自动重试被拒的写操作；调整后 `/goal resume` 再继续。

## 状态机

```text
            /goal <目标>
                 │
                 ▼
   ┌───────── active ─────────┐
   │     │          │         │ 审查 satisfied
   │     │          │         ▼
   │     │          │     completed
   │     │          │ 预算用完 / 用户 pause / 拒绝审批
   │     │          ▼
   │     │       paused ──/goal resume──┐
   │     │ 审批中断                      │
   │     ▼                              │
   │  waiting_approval ──批准──► active ┘
   │  写后未达成 / 无判定 / 出错
   ▼
 blocked ──/goal resume──► active
 任意未完成状态 ──/goal clear──► cancelled
```

## 实现位置

- `src/agent/goal.py`：纯逻辑（命令解析、状态机、完成标准与续跑指令生成），可独立单测。
- `src/api_view/api/chat.py`：SSE 流编排（管理命令零模型调用、续跑循环、`goal_update` 事件、`GET /api/chat/{thread_id}/goal`）。
- `src/api_view/agent_loader.py`：目标持久化（MongoDB `goals` 集合）。
- `src/agent/review_policy.py`：识别目标完成标准 rubric，不被自动路由覆盖。
- 前端：`GoalBar.tsx` 目标横幅、`InputBar.tsx` 斜杠命令菜单、`useChat.ts` 目标状态。
- 测试：`src/test/test_goal.py`（纯逻辑）、`src/test/test_goal_chat.py`（聊天流集成）。

## 面试讲法

一句话：把 Pi 的 goal 机制移植到采购 Agent——持久目标 + 审查器证据判定
+ 跨轮自动续跑 + 预算兜底，再针对采购场景加审批不绕过、写后防重复、
拒绝不重试三条安全线。完成判定复用已有 Harness Review，不新增模型调用。
