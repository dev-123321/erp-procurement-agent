"""
/goal 目标模式（借鉴 Pi / Codex 的 goal 机制，适配采购场景）

一个普通 prompt 只说"下一步做什么"，/goal 说的是"什么必须成为真"：

    /goal 把低于安全库存的物料列出来，逐个比价，预算 5 万元内给出补货方案
    /goal            查看当前目标状态
    /goal pause      暂停（当前轮跑完后不再自动续跑）
    /goal resume     恢复暂停/受阻的目标，继续推进
    /goal replace <新目标>  换掉当前目标
    /goal clear      取消目标

设计要点（与 Pi 的对应关系）：
- 持久目标：目标按 thread 存 MongoDB，刷新页面、重启后端都不丢；
  同一会话同时只有一个目标。
- 跨轮续跑：每轮结束由现有 Harness 审查器（RubricMiddleware grader）
  对照目标完成标准判定 satisfied / needs_revision；未达成且预算未用完时，
  系统自动注入续跑指令再跑一轮，而不是等用户再发一句"继续"。
- 证据判定：完成不看模型自述，只看审查器对照工具证据的判定；
  审查不可用（无判定）时目标转 blocked，绝不假装完成。
- 预算兜底：自动续跑有轮次上限（GOAL_MAX_TURNS，默认 3），
  用完转 paused，等用户 /goal resume 再续。
- 采购安全线（Pi 没有、这里必须有）：
  * 写操作照常走人工审批中断，目标模式不绕过审批；等审批时目标转
    waiting_approval，批准/拒绝后按结果决定是否继续。
  * 一轮里尝试过写工具但目标未被判定达成时，不自动续跑，防重复下单；
    转 blocked 等人工核对后 /goal resume。
  * 用户拒绝审批后目标转 paused，不自动重试被拒的写操作。

本模块只做纯逻辑（解析、状态机、提示词/完成标准生成），不依赖
FastAPI / MongoDB / LLM，可独立单测。持久化在 agent_loader，
流式编排在 api_view/api/chat.py。
"""
from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

# 完成标准（rubric）前缀标记：ReviewPolicy 靠它识别"调用方给定的目标标准"，
# 避免被自动路由的通用 rubric 覆盖。目标结束时 chat 层会清掉 state 里的 rubric。
GOAL_RUBRIC_MARKER = "[GOAL-COMPLETION]"

MAX_OBJECTIVE_CHARS = 2000
DEFAULT_MAX_TURNS = 3
_HISTORY_CAP = 20

# 目标状态
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_BLOCKED = "blocked"
STATUS_WAITING_APPROVAL = "waiting_approval"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
TERMINAL_STATUSES = {STATUS_COMPLETED, STATUS_CANCELLED}
# 还"占着"会话、需要 replace 才能换掉的状态
OPEN_STATUSES = {STATUS_ACTIVE, STATUS_PAUSED, STATUS_BLOCKED, STATUS_WAITING_APPROVAL}

STATUS_LABELS = {
    STATUS_ACTIVE: "推进中",
    STATUS_PAUSED: "已暂停",
    STATUS_BLOCKED: "受阻待处理",
    STATUS_WAITING_APPROVAL: "等待人工审批",
    STATUS_COMPLETED: "已达成",
    STATUS_CANCELLED: "已取消",
}

# 子命令别名（英文与 Pi 对齐，另加中文别名方便演示时输入）
_SUBCOMMANDS = {
    "status": "status", "状态": "status",
    "pause": "pause", "暂停": "pause",
    "resume": "resume", "恢复": "resume", "继续": "resume",
    "clear": "clear", "cancel": "clear", "stop": "clear", "off": "clear",
    "reset": "clear", "none": "clear", "取消": "clear", "清除": "clear",
    "help": "help", "帮助": "help",
    "replace": "replace", "替换": "replace",
}

_GOAL_RE = re.compile(r"^[/／]goal(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


@dataclass
class GoalCommand:
    """解析后的 /goal 命令。action: set/status/pause/resume/clear/replace/help/invalid"""

    action: str
    objective: str = ""
    error: str = ""


def parse_goal_command(message: str) -> Optional[GoalCommand]:
    """把用户消息解析为 /goal 命令；不是 /goal 命令返回 None。

    只有消息以 /goal 开头才算命令，正文里提到 /goal 不触发。
    """
    if not message:
        return None
    match = _GOAL_RE.match(message.strip())
    if not match:
        return None
    rest = (match.group(1) or "").strip()
    if not rest:
        return GoalCommand(action="status")

    first, _, remainder = rest.partition(" ")
    action = _SUBCOMMANDS.get(first.strip().lower())
    remainder = remainder.strip()

    if action == "replace":
        if not remainder:
            return GoalCommand(action="invalid", error="用法：/goal replace <新目标>")
        return _objective_command("replace", remainder)
    if action is not None:
        if remainder:
            return GoalCommand(
                action="invalid",
                error=f"/goal {first} 不带参数。想设定目标请直接写：/goal <目标内容>",
            )
        return GoalCommand(action=action)
    return _objective_command("set", rest)


def _objective_command(action: str, objective: str) -> GoalCommand:
    objective = objective.strip()
    if len(objective) > MAX_OBJECTIVE_CHARS:
        return GoalCommand(
            action="invalid",
            error=f"目标太长了（{len(objective)} 字，上限 {MAX_OBJECTIVE_CHARS} 字），请精简成一句可验证的完成条件。",
        )
    return GoalCommand(action=action, objective=objective)


def max_turns_from_env() -> int:
    """自动续跑轮次上限（预算兜底），GOAL_MAX_TURNS 可调，夹在 1~20。"""
    try:
        value = int(os.getenv("GOAL_MAX_TURNS", str(DEFAULT_MAX_TURNS)))
    except ValueError:
        value = DEFAULT_MAX_TURNS
    return max(1, min(20, value))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_goal(thread_id: str, user_id: str, objective: str,
             max_turns: int | None = None) -> dict[str, Any]:
    """新建一个 active 目标记录（dict 形态，直接存 MongoDB）。"""
    budget = max_turns if max_turns is not None else max_turns_from_env()
    goal = {
        "id": str(uuid.uuid4()),
        "thread_id": thread_id,
        "user_id": user_id,
        "objective": objective,
        "status": STATUS_ACTIVE,
        "turns_used": 0,
        "turn_budget": budget,
        "max_turns": budget,
        "last_verdict": None,
        "last_reason": "",
        "created_at": _now(),
        "updated_at": _now(),
        "history": [],
    }
    _record(goal, "created", f"目标已设定，自动续跑预算 {budget} 轮")
    return goal


def _record(goal: dict[str, Any], event: str, detail: str = "") -> None:
    history = goal.setdefault("history", [])
    history.append({"event": event, "detail": detail, "at": _now()})
    del history[:-_HISTORY_CAP]
    goal["updated_at"] = _now()


def transition(goal: dict[str, Any], status: str, reason: str = "",
               verdict: str | None = None) -> dict[str, Any]:
    """就地更新目标状态并记一条历史，返回目标本身。"""
    goal["status"] = status
    if reason:
        goal["last_reason"] = reason
    if verdict is not None:
        goal["last_verdict"] = verdict
    _record(goal, status, reason)
    return goal


def resume_goal(goal: dict[str, Any]) -> dict[str, Any]:
    """恢复目标：转 active；预算已用完时再发一轮预算窗口。"""
    if goal.get("turns_used", 0) >= goal.get("turn_budget", DEFAULT_MAX_TURNS):
        goal["turn_budget"] = goal.get("turn_budget", 0) + goal.get("max_turns", DEFAULT_MAX_TURNS)
        _record(goal, "budget_extended", f"续跑预算延长到 {goal['turn_budget']} 轮")
    return transition(goal, STATUS_ACTIVE, "用户恢复目标，继续推进")


def public_goal(goal: dict[str, Any] | None) -> dict[str, Any] | None:
    """给前端/SSE 的目标视图（不带内部历史细节之外的东西）。"""
    if not goal:
        return None
    return {
        "id": goal.get("id"),
        "objective": goal.get("objective", ""),
        "status": goal.get("status", ""),
        "status_label": STATUS_LABELS.get(goal.get("status", ""), goal.get("status", "")),
        "turns_used": goal.get("turns_used", 0),
        "turn_budget": goal.get("turn_budget", 0),
        "last_verdict": goal.get("last_verdict"),
        "last_reason": goal.get("last_reason", ""),
        "created_at": goal.get("created_at", ""),
        "updated_at": goal.get("updated_at", ""),
    }


def goal_rubric(goal: dict[str, Any]) -> str:
    """目标完成标准，注入 RubricMiddleware 由审查器对照工具证据判定。

    关键：审查器只能依据执行记录（工具结果、订单号、审批结果）判 satisfied，
    模型自述"已完成"不算证据；缺信息/等审批/等用户决策一律 needs_revision
    并在 explanation 里写清卡点，chat 层据此决定续跑还是停下等人。
    """
    return (
        f"{GOAL_RUBRIC_MARKER} 目标完成标准（逐条核对，全部满足才可判 satisfied）：\n"
        f"目标：{goal.get('objective', '')}\n"
        "1. 目标中每个可验证的完成条件都有真实工具结果作为证据"
        "（如库存数字、供应商报价、订单号、审批结果），仅有模型自述不算达成。\n"
        "2. 涉及写操作（下单/改单/出入库）时，必须已走人工审批且审批结果为批准、"
        "工具已真实执行成功；未审批、被拒绝或仅生成草稿都不算达成。\n"
        "3. 若还缺用户提供的信息、等待人工审批、或需要用户做决策，判 needs_revision，"
        "并在 explanation 中明确写出卡点，不要判 satisfied。\n"
        "4. 金额、数量、日期等关键数字与工具证据一致，未编造、未把模拟/草稿数据说成已落库。\n"
        "5. 已明确告知用户目标达成情况与关键证据（订单号/金额/结论），无遗漏的子条件。"
    )


def goal_prompt(goal: dict[str, Any], user_message: str = "",
                continuation_reason: str = "") -> str:
    """注入 Agent 的目标指令块（用户在界面上看到的仍是自己输入的原文）。"""
    turn = goal.get("turns_used", 0) + 1
    lines = [
        "【目标模式 /goal】",
        f"持久目标：{goal.get('objective', '')}",
        f"这是目标推进的第 {turn} 轮（自动续跑预算共 {goal.get('turn_budget', 0)} 轮）。",
        "要求：先用待办清单拆解目标，再逐步用工具核实和执行；每一步结论都要有工具证据，"
        "不要凭记忆或猜测下结论。写操作（下单/改单/出入库）必须走既有人工审批，"
        "目标模式不构成绕过审批的授权。若缺信息或需要用户决策，明确说清卡点并停下等用户，"
        "不要编造数据硬凑完成。目标全部达成时，汇总关键证据（如订单号、金额、库存数字）告知用户。",
    ]
    if continuation_reason:
        lines.append(f"上一轮审查未通过，原因：{continuation_reason}。本轮只补未达成的部分，"
                     "先核对已有证据，避免重复执行已经成功的写操作。")
    if user_message:
        lines.append(f"用户本轮输入：{user_message}")
    else:
        lines.append("请继续推进该目标，直到达成或明确卡住。")
    return "\n".join(lines)


def decide_after_run(goal: dict[str, Any], *, verdict: str | None,
                     verdict_reason: str = "", interrupted: bool = False,
                     error: bool = False, write_attempted: bool = False,
                     resume_rejected: bool = False) -> tuple[str, str]:
    """一轮跑完后决定目标下一步。返回 (action, reason)。

    action: complete（达成）/ continue（自动续跑）/ stop（停下等人，
    具体状态已写入 goal）。调用方负责在 continue 时注入续跑指令。
    """
    if interrupted:
        transition(goal, STATUS_WAITING_APPROVAL,
                   "已触发人工审批，批准后自动继续推进目标", verdict=verdict)
        return "stop", goal["last_reason"]
    if resume_rejected:
        transition(goal, STATUS_PAUSED,
                   "用户拒绝了审批，目标已暂停，不自动重试被拒的写操作；"
                   "调整后可用 /goal resume 继续", verdict=verdict)
        return "stop", goal["last_reason"]
    if error:
        transition(goal, STATUS_BLOCKED,
                   "本轮执行出错，目标受阻；排查后可用 /goal resume 继续", verdict=verdict)
        return "stop", goal["last_reason"]
    if verdict == "satisfied":
        transition(goal, STATUS_COMPLETED,
                   verdict_reason or "审查器对照工具证据判定目标已达成", verdict=verdict)
        return "complete", goal["last_reason"]
    if write_attempted:
        # 写过 ERP 但审查没判达成：自动续跑可能重复下单，必须停下人工核对。
        transition(goal, STATUS_BLOCKED,
                   "本轮已尝试写操作但目标未被判定达成，为防重复下单已停下；"
                   "请核对订单/库存后用 /goal resume 继续", verdict=verdict)
        return "stop", goal["last_reason"]
    if verdict in (None, "grader_error"):
        # 没有审查判定就没有证据，宁可停下也不假装完成（也不盲目续跑烧额度）。
        transition(goal, STATUS_BLOCKED,
                   "审查器未给出完成判定，无法凭证据确认目标是否达成；"
                   "可用 /goal resume 重试，或 /goal clear 取消", verdict=verdict)
        return "stop", goal["last_reason"]
    if goal.get("turns_used", 0) >= goal.get("turn_budget", DEFAULT_MAX_TURNS):
        transition(goal, STATUS_PAUSED,
                   f"已用完自动续跑预算（{goal.get('turn_budget', 0)} 轮）但目标未达成；"
                   "用 /goal resume 可再续一轮预算", verdict=verdict)
        return "stop", goal["last_reason"]
    transition(goal, STATUS_ACTIVE,
               verdict_reason or "审查未通过，自动续跑下一轮", verdict=verdict)
    return "continue", goal["last_reason"]


def format_help() -> str:
    return (
        "🎯 **/goal 目标模式**：给 Agent 一个持久目标，它会跨轮自动推进，"
        "直到审查器对照工具证据判定达成，或卡住/用完轮次预算停下等你。\n\n"
        "- `/goal <目标>` 设定目标并立即开始（如：`/goal 查出低于安全库存的物料，"
        "逐个比价，5 万元预算内给出补货方案`）\n"
        "- `/goal` 查看当前目标状态\n"
        "- `/goal pause` 暂停 · `/goal resume` 恢复 · `/goal clear` 取消\n"
        "- `/goal replace <新目标>` 换掉当前目标\n\n"
        "下单等写操作仍走人工审批，目标模式不会绕过审批。"
    )


def format_status(goal: dict[str, Any] | None) -> str:
    if not goal:
        return "当前会话没有目标。用 `/goal <目标>` 设定一个，或 `/goal help` 看用法。"
    label = STATUS_LABELS.get(goal.get("status", ""), goal.get("status", ""))
    lines = [
        f"🎯 **当前目标**：{goal.get('objective', '')}",
        f"- 状态：{label}",
        f"- 自动续跑：已用 {goal.get('turns_used', 0)}/{goal.get('turn_budget', 0)} 轮",
    ]
    if goal.get("last_reason"):
        lines.append(f"- 最近进展：{goal['last_reason']}")
    if goal.get("status") in (STATUS_PAUSED, STATUS_BLOCKED):
        lines.append("- 用 `/goal resume` 继续，`/goal clear` 取消，`/goal replace <新目标>` 换目标。")
    elif goal.get("status") == STATUS_ACTIVE:
        lines.append("- 用 `/goal pause` 暂停，`/goal clear` 取消。")
    return "\n".join(lines)
