# ERP Procurement Agent（ERP 智能采购 Agent）

面向采购场景的智能 Agent：用户在 Web 工作台用自然语言发起采购查询、价格分析与下单，系统经任务规划、工具调用、按需审查和人工审批后，再通过 MCP 网关访问 ERP 数据。写操作不由模型直接落库，必须走审批与幂等控制。

> **出处与许可证**：本仓库为本人维护的 ERP 智能采购 Agent 版本，项目源自开源项目 [wodrake/ERP-AGENT-open-source](https://github.com/wodrake/ERP-AGENT-open-source) 二次开发，遵循其 MIT License（见 `LICENSE`，版权归原作者 wodrake）。本人的改造与部署点见下方「与上游的区别」。

## 架构链路

```text
Next.js 前端 (:3000)
  → FastAPI 后端 (:8000)
  → Agent Core：DeepAgents + LangGraph
      ├─ Harness 四阶段：Planning → Executing → Review → Result
      ├─ 子 Agent：procurement-analyst（分析）/ procurement-order（下单）
      ├─ 三层记忆：HOT / WARM / COLD
      ├─ Skills 渐进加载：目录 → 正文 → 资源
      └─ Hybrid RAG：本地向量 + BM25 + RRF，回答带 [KB-x] 引用
  → FastMCP 网关 (:9000，23 个 ERP 工具)
  → ERP / Mock ERP (:8081)
MongoDB (:27017)：会话、记忆、RAG、审批与状态
```

核心机制：

- **人工审批下单**：写操作经 LangGraph interrupt 暂停，前端展示审批卡片，批准后 resume；`approval_id` 做审计与幂等，防重复下单。
- **按需审查**：简单请求直通，复杂任务、工具错误、写操作、子 Agent 委派升级到 Review。
- **三层记忆**：HOT 会话状态、WARM 偏好与近 7 天摘要、COLD 历史情节按需检索，控制上下文成本。
- **Skills 渐进加载**：先注入技能目录，命中再加载正文与资源（上游记录提示词约缩减 86%，为项目方记录，未独立复现）。
- **用户隔离与沙箱**：运行时上下文按用户注入；代码执行走隔离沙箱，支持故障熔断与重建。
- **/goal 目标模式**：借鉴 Pi/Codex 的 goal 机制，`/goal <目标>` 设定持久目标后跨轮自动推进，审查器对照工具证据判定达成与否，轮次预算兜底；下单仍走人工审批，写后不自动续跑防重复下单。见 [docs/GOAL.md](docs/GOAL.md)。

## 本机部署形态（本人部署）

除上游 Docker Compose 全栈外，本仓库记录并适配了 Windows 本机混合部署：

- Windows 本机进程跑 Mock ERP (:8081)、MCP (:9000)、后端 (:8000)、前端 (:3000)，Docker 只跑 MongoDB (:27017)。
- Python 虚拟环境 + 便携 Node，缓存与数据落在项目目录内（`.cache` / `.data`），不占 C 盘。
- 补装 `fastembed` 保证本地 RAG 向量检索可用（上游 lock 文件漏了该依赖，缺失时会静默回退 BM25）。
- 一键启动脚本依次拉起各服务并做端口健康检查。

部署验证记录（本机日志口径，未重跑）：核心测试 184 项，三层记忆 34/34 通过，单元测试 145 通过（3 个失败为上游既有问题、1 个为 Windows 路径分隔符问题）；RAG 混合检索 Recall@3/@5 为 1.0（12 条查询）。

## 快速启动

1. 复制 `.env.example` 为 `.env`，填入 `DEEPSEEK_API_KEY`（不要提交 `.env`）。
2. Docker Compose：`docker compose up -d`，访问 http://localhost:3000 。
3. 健康检查：http://localhost:8000/health 。

## 与上游的区别

- 项目改名与 README 重写：中文说明、架构链路、部署形态与诚实边界。
- 新增 `docs/ARCHITECTURE.md`（架构整理）与 `docs/INTERVIEW_NOTES.md`（面试讲法要点）。
- `.env.example` 补齐 DeepSeek 变量说明（`LLM_MODEL=deepseek-flash`）。
- `.gitignore` 补齐本地部署产物（`.data/`、`.cache/`、`.tools/`、日志等）。
- 前端品牌文案改为「ERP 智能采购 Agent」。
- Windows 本机混合部署适配与验证记录（见上）。
- 新增 /goal 目标模式（持久目标、跨轮自动续跑、证据判定与采购安全线，见 docs/GOAL.md）。

## 文档

- [架构整理](docs/ARCHITECTURE.md)
- [面试讲法要点](docs/INTERVIEW_NOTES.md)
- [/goal 目标模式](docs/GOAL.md)

## License

MIT，见 [LICENSE](LICENSE)。上游版权归 wodrake 所有。
