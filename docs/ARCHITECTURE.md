# 架构整理

> 基于上游 [wodrake/ERP-AGENT-open-source](https://github.com/wodrake/ERP-AGENT-open-source)（MIT）二次开发。本文为架构说明，评测数字标注口径：上游自报数字未独立复现，本机数字来自部署日志记录、未重跑。

## 链路

Next.js 16 前端 (:3000) → FastAPI (:8000) → DeepAgents/LangGraph Agent Core → FastMCP (:9000，23 个 ERP 工具) → ERP/Mock ERP (:8081)；MongoDB (:27017) 存会话、记忆、RAG、审批与状态。

## 一次采购请求怎么跑

1. 前端 SSE 发起对话，后端按用户/会话加载 Agent 与工具权限。
2. Planning：判断直答、查 ERP、查知识库、跑沙箱或委派子 Agent。
3. Executing：调用 MCP/RAG/记忆工具；分析委派 `procurement-analyst`，下单委派 `procurement-order`。
4. Review（按需）：复杂任务、工具错误、写操作、委派升级审查；写操作单轮审查防重放。
5. HITL 审批：写操作 interrupt 暂停，审批卡片确认后 resume；`approval_id` 审计与幂等。
6. Result：流式返回，RAG 回答带 `[KB-x]` 引用。

## 核心模块

- Harness 四阶段状态机 + 混合审查路由（规则 + 模型）。
- 三层记忆：HOT 会话状态 / WARM 偏好与近 7 天摘要 / COLD 历史情节按需检索。
- Skills 三层渐进加载：目录 → 正文 → 资源。
- Hybrid RAG：本地 `BAAI/bge-small-zh-v1.5` 向量 + BM25 + RRF。
- MCP 网关：ERP 接口标准化为 23 个工具，Agent 不直连数据库，真实/Mock ERP 可切换。
- 沙箱：隔离执行、资源限额、熔断与故障重建。
- 用户隔离：运行时上下文按用户注入，工具权限按身份校验。

## 部署

- 上游默认：Docker Compose 五服务（frontend/backend/mcp-server/mock-erp/mongo）。
- 本人本机：Windows 进程 + Docker 只跑 MongoDB 的混合形态，缓存/数据在项目目录，补装 fastembed 保证本地 RAG。

## 评测口径

- 上游记录：36 例业务验收、Skills 提示词约缩减 86% 等，为项目方联调记录，未独立复现。
- 本机部署日志：核心测试 184 项，三层记忆 34/34，单元测试 145 通过（3 失败为上游既有、1 为 Windows 路径问题）；RAG 12 条查询 Hybrid Recall@3/@5 = 1.0。未重跑。
