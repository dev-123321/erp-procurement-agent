"""
核心 SSE 流式对话 + 中断检测 + 中断恢复 + 展示消息持久化 + /goal 目标模式

关键设计：
- 双模式流: stream_mode=["messages", "values"], subgraphs=True
- 输出格式: (namespace, mode, data) 三元组
- 中断检测在 messages 处理之前（values 流优先）
- display_messages 实时累积（用户消息 + 助手回复 + 工具调用）
- SSE 事件协议: token / tool_start / tool_args / tool_result / tool_end /
  interrupt / goal_update / done
- /goal（见 agent/goal.py）：持久目标跨轮自动续跑，每轮由 Harness 审查器
  对照目标完成标准判定达成与否；审批中断、写操作、预算用完都会停下等人，
  目标模式不绕过人工审批，也不自动重试被拒/已执行的写操作。
"""
import json
import uuid
from typing import AsyncGenerator
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from langgraph.types import Command

from ..agent_loader import agent_loader
from ...agent.schema import ChatRequest, ResumeRequest
from ...agent.log_utils import web_logger
from ...agent.goal import (
    OPEN_STATUSES,
    STATUS_ACTIVE,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_PAUSED,
    STATUS_WAITING_APPROVAL,
    decide_after_run,
    format_help,
    format_status,
    goal_prompt,
    goal_rubric,
    new_goal,
    parse_goal_command,
    public_goal,
    resume_goal,
    transition,
)
from ...agent.mcp_tools_bean import WRITE_TOOLS

router = APIRouter(prefix="/api/chat", tags=["chat"])


def sse_event(event: str, data: dict) -> str:
    """格式化 SSE 事件（严格遵循 event:/data: 协议）"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# Harness 阶段 → 前端展示文案
PHASE_LABELS = {
    "planning": "📝 规划中",
    "executing": "⚙️ 执行中",
    "reviewing": "🔍 审查中",
    "result": "📊 已完成",
    "thinking": "💭 思考中",
}


from ...agent.observability import traced_stream, traced_config, event
from ...agent.approval_flow import prepare_resume
from ...agent.approval_view import build_sse_interrupt


async def _load_goal(thread_id: str, user_id: str) -> dict | None:
    """读目标（fail-soft：目标存储故障不拖垮普通对话，只当没有目标）。"""
    try:
        goal = await agent_loader.get_goal(thread_id)
    except Exception as e:  # noqa: BLE001 - 降级为无目标模式
        web_logger.warning(f"Load goal failed for thread {thread_id}: {e}")
        return None
    if goal and goal.get("user_id") not in (None, user_id):
        return None
    return goal


async def _save_goal(goal: dict | None) -> None:
    if not goal:
        return
    try:
        await agent_loader.save_goal(goal)
    except Exception as e:  # noqa: BLE001 - 持久化失败只记日志，本轮继续
        web_logger.warning(f"Save goal failed for thread {goal.get('thread_id')}: {e}")


def _goal_event(goal: dict | None) -> str:
    return sse_event("goal_update", {"goal": public_goal(goal)})


async def _command_reply(message: str, thread_id: str, reply: str,
                         goal: dict | None) -> AsyncGenerator[str, None]:
    """不跑 Agent 的 /goal 管理命令回复（status/pause/clear/help 等，零模型调用）。"""
    display_messages = await agent_loader.get_display_messages(thread_id)
    display_messages.append({
        "id": str(uuid.uuid4()),
        "role": "user",
        "content": message,
        "timestamp": datetime.now().isoformat(),
    })
    display_messages.append({
        "id": str(uuid.uuid4()),
        "role": "assistant",
        "content": reply,
        "timestamp": datetime.now().isoformat(),
    })
    await agent_loader.save_display_messages(thread_id, display_messages)
    if goal is not None:
        yield _goal_event(goal)
    yield sse_event("token", {"content": reply, "source": "main"})
    yield sse_event("done", {
        "thread_id": thread_id,
        "interrupted": False,
        "goal": public_goal(goal),
    })


async def _fetch_verdict(session, config) -> tuple[str | None, str]:
    """读本轮审查器判定（goal 完成证据）。无判定返回 (None, "")，不猜。"""
    try:
        state = await session.agent.aget_state(config)
        values = getattr(state, "values", None) or {}
        review = values.get("review_result") or {}
        verdict = review.get("verdict") or values.get("_rubric_status")
        return verdict, str(review.get("explanation") or "")
    except Exception as e:  # noqa: BLE001 - 拿不到判定就按无证据处理
        web_logger.warning(f"Fetch goal verdict failed: {e}")
        return None, ""


async def _run_once(session, config, current_input, resume_data, thread_id,
                    display_messages, harness_trace, outcome,
                    separator: str = "") -> AsyncGenerator[str, None]:
    """跑一轮 Agent 流。outcome 回填 kind/tool_names，供外层目标判定。

    kind: completed / interrupted / error / replay。不发射 done 事件，
    done 由外层在目标判定后统一发射（续跑时多轮共用一条 SSE 流）。
    """
    assistant_content = separator
    tool_calls_buffer = []
    tool_names: list[str] = []
    thinking_emitted = False
    phase = "thinking"
    last_phase = "thinking"
    last_todos_sig = None
    last_review_sig = None
    outcome["kind"] = "completed"
    outcome["tool_names"] = tool_names

    yield sse_event("thinking", {"status": "start"})
    if separator:
        yield sse_event("token", {"content": separator, "source": "main"})
        thinking_emitted = True

    # 写审批必须对上当前中断的 approval_id。已执行过的审批直接回放，不再写 ERP。
    if resume_data is not None:
        prepared = await prepare_resume(session.agent, config, resume_data, thread_id)
        if prepared["kind"] == "error":
            yield sse_event("thinking", {"status": "end"})
            yield sse_event("error", {"message": prepared["message"]})
            outcome["kind"] = "error"
            outcome["message"] = prepared["message"]
            return
        if prepared["kind"] == "replay":
            yield sse_event("thinking", {"status": "end"})
            yield sse_event("token", {"content": prepared["message"], "source": "main"})
            outcome["kind"] = "replay"
            outcome["message"] = prepared["message"]
            return
        current_input = prepared["input"]

    try:
        async for namespace, chunk_type, chunk in session.agent.astream(
            input=current_input,
            config=config,
            stream_mode=["messages", "values", "custom"],
            subgraphs=True,
        ):
            # ===== 中断检测 + 结构化 Harness 状态读取（必须在 messages 处理之前）=====
            if chunk_type == "values":
                if isinstance(chunk, dict):
                    if not namespace and chunk.get("review_decision"):
                        decision = chunk["review_decision"]
                        event('review.decision', review=decision.get('decision') == 'review')
                        signature = json.dumps(decision, ensure_ascii=False, sort_keys=True)
                        if signature != last_review_sig:
                            last_review_sig = signature
                            harness_trace.append({"type": "review_decision", **decision,
                                                  "timestamp": datetime.now().isoformat()})
                    # --- 结构化阶段流转（来自 HarnessPhaseMiddleware 写入的 state.phase）---
                    new_phase = chunk.get("phase")
                    if new_phase and new_phase != last_phase:
                        last_phase = new_phase
                        phase = new_phase
                        label = PHASE_LABELS.get(new_phase, new_phase)
                        harness_trace.append({
                            "type": "phase",
                            "phase": new_phase,
                            "label": label,
                            "timestamp": datetime.now().isoformat(),
                        })
                        yield sse_event("phase", {
                            "phase": new_phase,
                            "label": label,
                        })

                    # --- 结构化 todo 列表（来自 TodoListMiddleware 的 write_todos 状态）---
                    todos = chunk.get("todos")
                    if todos is not None:
                        todos_sig = json.dumps(todos, ensure_ascii=False, sort_keys=True)
                        if todos_sig != last_todos_sig:
                            last_todos_sig = todos_sig
                            plan_items = [
                                {
                                    "id": f"todo-{i}",
                                    "content": t.get("content", ""),
                                    "status": t.get("status", "pending"),
                                }
                                for i, t in enumerate(todos)
                            ]
                            if plan_items:
                                yield sse_event("todo_update", {
                                    "phase": "planning",
                                    "todos": plan_items,
                                })

                    # --- 中断检测 ---
                    # LangGraph emits __interrupt__; retain the legacy state key.
                    interrupts = chunk.get("__interrupt__") or chunk.get("interrupts")
                    if interrupts:
                        for interrupt_item in interrupts:
                            interrupt_value = (
                                interrupt_item.value
                                if hasattr(interrupt_item, "value")
                                else interrupt_item
                            )
                            if isinstance(interrupt_value, dict):
                                # 判断中断类型
                                if interrupt_value.get("type") == "order_info_request":
                                    yield sse_event("interrupt", {
                                        "interrupt_type": "order_info_supplement",
                                        "missing_fields": interrupt_value.get("missing_fields", []),
                                        "message": interrupt_value.get("message", ""),
                                        "extracted_data": interrupt_value.get("current_data", {}),
                                    })
                                else:
                                    yield sse_event("interrupt", build_sse_interrupt(interrupt_value))

                        # 保存当前累积的消息
                        if assistant_content:
                            display_messages.append({
                                "id": str(uuid.uuid4()),
                                "role": "assistant",
                                "content": assistant_content,
                                "toolCalls": tool_calls_buffer,
                                "timestamp": datetime.now().isoformat(),
                            })
                        await agent_loader.save_display_messages(thread_id, display_messages)
                        await agent_loader.save_harness_trace(thread_id, harness_trace)
                        outcome["kind"] = "interrupted"
                        return
                continue

            # ===== Custom 流处理（评审器等中间件的结构化事件）=====
            if chunk_type == "custom":
                if isinstance(chunk, dict):
                    ev_type = chunk.get("type", "")
                    if ev_type == "rubric_evaluation_start":
                        event('grader.start')
                        # 评审器开始 grading → 进入审查阶段
                        if phase != "reviewing":
                            phase = "reviewing"
                            last_phase = "reviewing"
                            yield sse_event("phase", {"phase": "reviewing", "label": "🔍 审查中"})
                    elif ev_type == "rubric_evaluation_end":
                        event('grader.end', satisfied=chunk.get('result') == 'satisfied',
                              iteration=chunk.get('iteration', 0))
                        # 评审器产出结构化判定 → 发射 review_result 事件
                        review_data = {
                            "verdict": chunk.get("result", ""),
                            "explanation": chunk.get("explanation", ""),
                            "criteria": chunk.get("criteria", []),
                            "iteration": chunk.get("iteration", 0),
                        }
                        harness_trace.append({
                            "type": "review",
                            **review_data,
                            "timestamp": datetime.now().isoformat(),
                        })
                        yield sse_event("review_result", review_data)
                continue

            # ===== Messages 流处理 =====
            if chunk_type == "messages":
                # Routing output is internal control data, never assistant text
                # or a user-visible tool invocation.
                metadata = chunk[1] if isinstance(chunk, (tuple, list)) and len(chunk) > 1 else {}
                if isinstance(metadata, dict) and ({"review_router", "internal_grader"} & set(metadata.get("tags") or [])):
                    continue
                # chunk 格式: (message_chunk, metadata_dict)
                if isinstance(chunk, (list, tuple)) and len(chunk) >= 1:
                    token = chunk[0]
                else:
                    token = chunk

                if token is None:
                    continue

                token_type = getattr(token, "type", "")
                content = getattr(token, "content", "")
                tool_call_chunks = getattr(token, "tool_call_chunks", None)

                # AIMessage with tool_call_chunks → tool_start / tool_args
                if tool_call_chunks:
                    # 首次收到工具调用时结束 thinking 状态
                    if not thinking_emitted:
                        yield sse_event("thinking", {"status": "end"})
                        thinking_emitted = True
                    for tc in tool_call_chunks:
                        if isinstance(tc, dict):
                            if tc.get("name"):
                                tool_names.append(tc["name"])
                                tool_calls_buffer.append({
                                    "id": tc.get("id", str(uuid.uuid4())),
                                    "name": tc["name"],
                                    "args": "",
                                    "status": "running",
                                })
                                yield sse_event("tool_start", {
                                    "name": tc["name"],
                                    "id": tc.get("id", ""),
                                })
                            if tc.get("args"):
                                # 追加到最近的 tool_call
                                if tool_calls_buffer:
                                    tool_calls_buffer[-1]["args"] += tc["args"]
                                yield sse_event("tool_args", {"args": tc["args"]})
                    continue

                # ToolMessage → tool_result / tool_end
                if token_type == "tool":
                    tool_name = getattr(token, "name", "unknown")
                    # 审批恢复后写工具直接执行、可能没有 tool_start，结果也要记，
                    # 否则目标判定会漏掉"本轮写过 ERP"。
                    tool_names.append(tool_name)
                    tool_content = content if isinstance(content, str) else str(content)
                    # 更新 buffer 中对应工具的状态
                    for tc in tool_calls_buffer:
                        if tc["name"] == tool_name and tc["status"] == "running":
                            tc["result"] = tool_content[:1000]
                            tc["status"] = "done"
                            break

                    # 检测 TODO 工具调用，发射任务列表更新事件
                    if "todo" in tool_name.lower() or "task" in tool_name.lower():
                        try:
                            # 尝试从工具参数中提取 todo 列表
                            todo_args = None
                            for tc in tool_calls_buffer:
                                if tc["name"] == tool_name and tc.get("args"):
                                    todo_args = tc["args"]
                                    break
                            if todo_args:
                                yield sse_event("todo_update", {
                                    "tool": tool_name,
                                    "args": todo_args[:2000],
                                    "result": tool_content[:500],
                                })
                        except Exception:
                            pass

                    yield sse_event("tool_result", {
                        "name": tool_name,
                        "content": tool_content[:2000],
                    })
                    yield sse_event("tool_end", {
                        "id": getattr(token, "tool_call_id", ""),
                    })
                    continue

                # AIMessage 纯文本 → token 事件（忽略 RubricMiddleware 注入的内部 HumanMessage）
                if token_type not in ("ai", "AIMessageChunk"):
                    continue
                if content and isinstance(content, str):
                    # 首次收到 token 时结束 thinking
                    if not thinking_emitted:
                        yield sse_event("thinking", {"status": "end"})
                        thinking_emitted = True
                    assistant_content += content

                    # 判断来源（通过 namespace 元组）
                    source = "main"
                    if namespace:
                        ns_str = str(namespace)
                        if "analyst" in ns_str:
                            source = "analyst"
                        elif "order" in ns_str:
                            source = "order"
                    yield sse_event("token", {"content": content, "source": source})
    except Exception as e:
        web_logger.error(f"Stream error for thread {thread_id}: {e}", exc_info=True)
        yield sse_event("error", {"message": f"服务内部错误: {str(e)[:200]}"})
        outcome["kind"] = "error"
        outcome["message"] = str(e)[:200]
        return

    # ===== 本轮流正常结束 =====
    if assistant_content:
        display_messages.append({
            "id": str(uuid.uuid4()),
            "role": "assistant",
            "content": assistant_content,
            "toolCalls": tool_calls_buffer if tool_calls_buffer else None,
            "timestamp": datetime.now().isoformat(),
        })
    await agent_loader.save_display_messages(thread_id, display_messages)
    await agent_loader.save_harness_trace(thread_id, harness_trace)


@traced_stream
async def stream_chat_response(
    message: str,
    thread_id: str,
    user_id: str = "default_user",
    username: str = "用户",
    resume_data: dict = None,
) -> AsyncGenerator[str, None]:
    """
    核心流式响应生成器（含 /goal 跨轮续跑循环）。

    普通消息跑一轮；目标推进时一轮结束先由审查器判定，未达成且预算未用完、
    未碰写操作/审批/错误时，自动注入续跑指令再跑一轮，多轮共用一条 SSE 流。
    """
    command = parse_goal_command(message) if resume_data is None else None
    goal = await _load_goal(thread_id, user_id)
    goal_open = bool(goal and goal.get("status") in OPEN_STATUSES)

    # ===== 不跑 Agent 的 /goal 管理命令（零模型调用）=====
    if command is not None:
        if command.action == "invalid":
            async for chunk in _command_reply(message, thread_id,
                                              f"⚠️ {command.error}\n\n{format_help()}", goal):
                yield chunk
            return
        if command.action == "help":
            async for chunk in _command_reply(message, thread_id, format_help(), goal):
                yield chunk
            return
        if command.action == "status":
            async for chunk in _command_reply(message, thread_id, format_status(goal), goal):
                yield chunk
            return
        if command.action == "pause":
            if goal_open and goal.get("status") == STATUS_WAITING_APPROVAL:
                reply = ("目标正在等待人工审批，不能直接暂停；请先批准/拒绝审批卡片，"
                         "或用 `/goal clear` 取消目标。\n\n" + format_status(goal))
            elif goal_open:
                transition(goal, STATUS_PAUSED, "用户暂停目标（当前轮结束后不再自动续跑）")
                await _save_goal(goal)
                reply = format_status(goal)
            else:
                reply = "当前没有可暂停的目标。" + format_status(goal)
            async for chunk in _command_reply(message, thread_id, reply, goal):
                yield chunk
            return
        if command.action == "clear":
            if goal_open:
                transition(goal, STATUS_CANCELLED, "用户取消目标")
                await _save_goal(goal)
                reply = f"已取消目标：{goal.get('objective', '')}"
            else:
                reply = "当前没有可取消的目标。"
            async for chunk in _command_reply(message, thread_id, reply, goal):
                yield chunk
            return
        if command.action == "replace" and goal_open and \
                goal.get("status") == STATUS_WAITING_APPROVAL:
            reply = ("目标正在等待人工审批，不能直接替换；请先批准/拒绝审批卡片，"
                     "或用 `/goal clear` 取消目标后再设定。\n\n" + format_status(goal))
            async for chunk in _command_reply(message, thread_id, reply, goal):
                yield chunk
            return
        if command.action == "set" and goal_open:
            # 与 Pi 一致：已有未完成目标时不静默覆盖，先让用户确认替换。
            reply = ("已有未完成的目标，未覆盖。\n\n" + format_status(goal) +
                     f"\n\n确认换掉请用：`/goal replace {command.objective}`")
            async for chunk in _command_reply(message, thread_id, reply, goal):
                yield chunk
            return
        if command.action == "resume":
            if not goal_open:
                async for chunk in _command_reply(
                        message, thread_id,
                        "当前没有可恢复的目标。用 `/goal <目标>` 设定一个。", goal):
                    yield chunk
                return
            if goal.get("status") == STATUS_WAITING_APPROVAL:
                async for chunk in _command_reply(
                        message, thread_id,
                        "目标正在等待人工审批，请先处理上面的审批卡片；"
                        "批准后会自动继续推进。\n\n" + format_status(goal), goal):
                    yield chunk
                return
            if goal.get("status") == STATUS_ACTIVE:
                async for chunk in _command_reply(
                        message, thread_id,
                        "目标已在推进中。\n\n" + format_status(goal), goal):
                    yield chunk
                return

    # ===== 组装本轮输入（目标设定/恢复/普通消息/审批恢复）=====
    goal_run = False          # 本轮是否按目标推进（注入目标指令 + 完成标准）
    count_this_turn = False   # 是否消耗续跑预算（用户普通消息/审批恢复不重复计）
    goal_paused_run = False   # 目标暂停期间的审批恢复：跑完不自动续跑
    resume_rejected = False
    agent_message = message

    if command is not None and command.action in ("set", "replace"):
        goal = new_goal(thread_id, user_id, command.objective)
        await _save_goal(goal)
        goal_run = True
        count_this_turn = True
        agent_message = goal_prompt(goal)
        event('goal.created')
    elif command is not None and command.action == "resume":
        reason = goal.get("last_reason", "")
        resume_goal(goal)
        await _save_goal(goal)
        goal_run = True
        count_this_turn = True
        agent_message = goal_prompt(goal, continuation_reason=reason)
        event('goal.resumed')
    elif resume_data is not None:
        decisions = resume_data.get('decisions', []) if isinstance(resume_data, dict) else []
        resume_rejected = any(
            isinstance(d, dict) and d.get('type') == 'reject' for d in decisions)
        event('hitl.resume',
              approved=any(d.get('type') == 'approve' for d in decisions if isinstance(d, dict)),
              rejected=resume_rejected)
        if goal_open:
            if goal.get("status") == STATUS_PAUSED:
                goal_paused_run = True
            else:
                transition(goal, STATUS_ACTIVE, "审批已处理，继续推进目标")
                await _save_goal(goal)
                goal_run = True
    elif goal_open and goal.get("status") == STATUS_ACTIVE:
        # 目标推进期间的普通消息也带上目标上下文，回答不偏离目标。
        goal_run = True
        agent_message = goal_prompt(goal, user_message=message)

    # 每个用户有独立 Agent（含 Proxy、中间件缓存和 SandboxManager 映射）。
    session = await agent_loader.get_session(user_id, username)
    config = traced_config(agent_loader.create_config(thread_id, user_id))

    display_messages = await agent_loader.get_display_messages(thread_id)
    if resume_data is None:
        display_messages.append({
            "id": str(uuid.uuid4()),
            "role": "user",
            "content": message,
            "timestamp": datetime.now().isoformat(),
        })
        current_input = {"messages": [{"role": "user", "content": agent_message}]}
        if goal_run:
            # 完成标准注入 RubricMiddleware，审查器据此判定目标是否达成。
            current_input["rubric"] = goal_rubric(goal)
    else:
        current_input = Command(resume=resume_data)

    harness_trace: list = []

    # 同一用户的整个流串行运行，避免两个会话同时覆盖 /tmp、/workspace 中的文件。
    # ContextVar 让图表、文档、Skill 工具在并发用户之间取到正确的稳定 Proxy。
    from ...agent.backends.sandbox_holder import bind_sandbox, reset_sandbox
    from ...agent.backends.sandbox_manager import sandbox_manager
    from ...agent.runtime_context import bind_runtime, reset_runtime

    import time
    lock_started = time.perf_counter()
    await session.run_lock.acquire()
    event('request.lock_wait', duration_ms=(time.perf_counter() - lock_started) * 1000)
    lease_acquired = sandbox_manager.acquire_lease(user_id)
    sandbox_token = bind_sandbox(user_id)
    from ...agent.gateway import session as gateway_session
    binding = gateway_session.set((user_id, thread_id))
    runtime_tokens = bind_runtime(user_id, agent_loader.store)

    try:
        separator = ""
        while True:
            if goal_run:
                if count_this_turn:
                    goal["turns_used"] = goal.get("turns_used", 0) + 1
                    await _save_goal(goal)
                yield _goal_event(goal)

            outcome: dict = {}
            async for chunk in _run_once(
                    session, config, current_input, resume_data, thread_id,
                    display_messages, harness_trace, outcome, separator):
                yield chunk
            separator = ""
            resume_data = None  # 续跑轮不再是审批恢复
            count_this_turn = True  # 自动续跑轮消耗预算

            if outcome["kind"] == "replay":
                if goal_run or goal_paused_run:
                    transition(goal, STATUS_BLOCKED,
                               "审批已执行过（幂等回放，未重复写 ERP）；"
                               "请核对结果后用 /goal resume 继续")
                    await _save_goal(goal)
                    yield _goal_event(goal)
                yield sse_event("done", {
                    "thread_id": thread_id,
                    "interrupted": False,
                    "idempotent_replay": True,
                    "goal": public_goal(goal),
                })
                return

            if outcome["kind"] == "interrupted":
                if goal_run or goal_paused_run:
                    decide_after_run(goal, verdict=None, interrupted=True)
                    await _save_goal(goal)
                    yield _goal_event(goal)
                yield sse_event("done", {
                    "thread_id": thread_id,
                    "interrupted": True,
                    "goal": public_goal(goal),
                })
                return

            if outcome["kind"] == "error":
                if goal_run or goal_paused_run:
                    decide_after_run(goal, verdict=None, error=True)
                    await _save_goal(goal)
                    yield _goal_event(goal)
                yield sse_event("done", {
                    "thread_id": thread_id,
                    "interrupted": False,
                    "goal": public_goal(goal),
                })
                return

            # 本轮正常结束：非目标模式直接收尾；目标模式先判定再决定续跑。
            if not goal_run and not goal_paused_run:
                break

            verdict, verdict_reason = await _fetch_verdict(session, config)
            event('goal.verdict', satisfied=verdict == 'satisfied',
                  turns=goal.get("turns_used", 0))

            if goal_paused_run:
                # 暂停期间只处理审批恢复本身，不自动续跑；若恰好达成则标记完成。
                if verdict == "satisfied":
                    transition(goal, STATUS_COMPLETED,
                               verdict_reason or "审查器判定目标已达成", verdict=verdict)
                await _save_goal(goal)
                yield _goal_event(goal)
                break

            write_attempted = any(name in WRITE_TOOLS
                                  for name in outcome.get("tool_names", []))
            action, reason = decide_after_run(
                goal, verdict=verdict, verdict_reason=verdict_reason,
                write_attempted=write_attempted, resume_rejected=resume_rejected)
            resume_rejected = False
            await _save_goal(goal)
            yield _goal_event(goal)
            if action != "continue":
                if action == "complete":
                    event('goal.completed', turns=goal.get("turns_used", 0))
                break

            # 续跑前复查：用户可能在另一请求里已 pause/clear，尊重最新状态。
            fresh = await _load_goal(thread_id, user_id)
            if fresh is not None and fresh.get("status") != STATUS_ACTIVE:
                goal = fresh
                yield _goal_event(goal)
                break

            short_reason = (reason or "审查未通过")[:200]
            separator = (f"\n\n---\n🎯 目标未达成（{short_reason}），"
                         f"自动续跑第 {goal.get('turns_used', 0) + 1} 轮…\n\n")
            current_input = {
                "messages": [{
                    "role": "user",
                    "content": goal_prompt(goal, continuation_reason=reason),
                }],
                "rubric": goal_rubric(goal),
            }

        # 会话标题：普通消息用首句；设定目标用目标本身；管理命令不覆盖标题。
        if command is not None and command.action in ("set", "replace"):
            title = f"🎯 {command.objective[:20]}"
            await agent_loader.save_conversation(thread_id, user_id, title)
        elif message and command is None:
            title = message[:20] + "..." if len(message) > 20 else message
            await agent_loader.save_conversation(thread_id, user_id, title)

        yield sse_event("done", {
            "thread_id": thread_id,
            "interrupted": False,
            "goal": public_goal(goal),
        })

    finally:
        gateway_session.reset(binding)
        reset_runtime(runtime_tokens)
        reset_sandbox(sandbox_token)
        if lease_acquired:
            sandbox_manager.release_lease(user_id)
        session.run_lock.release()


@router.post("/stream")
async def chat_stream(request: ChatRequest):
    """SSE 流式对话端点"""
    await agent_loader.initialize()

    thread_id = request.thread_id or agent_loader.generate_thread_id()
    from ...agent.gateway import enabled
    if enabled():
        from ..web_config import get_db
        from pymongo.errors import DuplicateKeyError
        try:
            await get_db().gateway_threads.update_one(
                {"_id": thread_id, "owner": request.user_id},
                {"$setOnInsert": {"owner": request.user_id}}, upsert=True)
        except DuplicateKeyError:
            raise HTTPException(status_code=403, detail="Thread owner mismatch")
    existing_owner = await agent_loader.get_conversation_user_id(thread_id)
    if existing_owner and existing_owner != request.user_id:
        raise HTTPException(status_code=403, detail="该会话不属于当前用户")

    # 在流开始时就记录归属，确保在中断后 resume 能找到同一个用户沙箱。
    # /goal 管理命令不覆盖已有标题；设定目标时标题用目标本身。
    command = parse_goal_command(request.message)
    if command is not None and command.action in ("set", "replace"):
        title = f"🎯 {command.objective[:20]}"
    elif command is not None:
        title = None
    else:
        title = request.message[:20] + "..." if len(request.message) > 20 else request.message
    await agent_loader.save_conversation(thread_id, request.user_id, title)

    return StreamingResponse(
        stream_chat_response(
            message=request.message,
            thread_id=thread_id,
            user_id=request.user_id,
            username=request.username,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Thread-Id": thread_id,
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{thread_id}/resume")
async def chat_resume(thread_id: str, request: ResumeRequest):
    """中断恢复端点"""
    await agent_loader.initialize()
    user_id = await agent_loader.get_conversation_user_id(thread_id) or "default_user"

    try:
        resume_payload = request.payload()
    except ValueError:
        raise HTTPException(status_code=400, detail="缺少 resume")

    return StreamingResponse(
        stream_chat_response(
            message="",
            thread_id=thread_id,
            user_id=user_id,
            resume_data=resume_payload,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Thread-Id": thread_id,
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{thread_id}/state")
async def chat_state(thread_id: str):
    """获取 Agent 状态（是否处于中断中）"""
    await agent_loader.initialize()
    user_id = await agent_loader.get_conversation_user_id(thread_id) or "default_user"
    session = await agent_loader.get_session(user_id)
    config = agent_loader.create_config(thread_id, user_id)
    try:
        state = await session.agent.aget_state(config)
        is_interrupted = bool(state.next) if state else False
        return {"thread_id": thread_id, "interrupted": is_interrupted}
    except Exception:
        return {"thread_id": thread_id, "interrupted": False}


@router.get("/{thread_id}/goal")
async def chat_goal(thread_id: str):
    """获取会话当前 /goal 目标（前端打开历史会话时恢复目标横幅）。"""
    user_id = await agent_loader.get_conversation_user_id(thread_id) or "default_user"
    goal = await _load_goal(thread_id, user_id)
    return {"thread_id": thread_id, "goal": public_goal(goal)}


@router.get("/{thread_id}/history")
async def chat_history(thread_id: str):
    """获取对话消息历史"""
    messages = await agent_loader.get_display_messages(thread_id)
    return {"thread_id": thread_id, "messages": messages}
