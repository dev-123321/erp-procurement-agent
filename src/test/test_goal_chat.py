""" /goal 聊天流集成测试：假 Agent + 假存储，不连 Mongo/模型。

覆盖：设定后自动续跑到达成、预算用完暂停、写操作后停下防重复下单、
无审查判定不假完成、管理命令零模型调用、审批中断/拒绝后的目标状态。
"""
import asyncio
import json
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.api_view.api import chat
from src.agent.backends.sandbox_manager import sandbox_manager
from src.agent.goal import new_goal


def _token(text):
    return (), "messages", (
        SimpleNamespace(type="ai", content=text, tool_call_chunks=None), {})


def _tool_call(name):
    return (), "messages", (
        SimpleNamespace(
            type="ai", content="",
            tool_call_chunks=[{"name": name, "id": "tc-1", "args": "{}"}],
        ), {})


class FakeAgent:
    """按脚本逐轮产出事件；aget_state 按脚本逐轮返回审查判定。"""

    def __init__(self, runs, verdicts):
        self.runs = runs            # list[list[event]]
        self.verdicts = verdicts    # list[str | None]
        self.inputs = []
        self._run_index = 0
        self._verdict_index = 0

    async def astream(self, input=None, config=None, stream_mode=None, subgraphs=None):
        self.inputs.append(input)
        events = self.runs[min(self._run_index, len(self.runs) - 1)]
        self._run_index += 1
        for event in events:
            yield event

    async def aget_state(self, config):
        verdict = self.verdicts[min(self._verdict_index, len(self.verdicts) - 1)]
        self._verdict_index += 1
        review = {"verdict": verdict, "explanation": f"判定 {verdict}"} if verdict else None
        return SimpleNamespace(values={"review_result": review}, next=(), interrupts=[])


class GoalChatTests(unittest.IsolatedAsyncioTestCase):
    async def run_chat(self, message, *, agent=None, goal=None, resume_data=None):
        saved_goals = []
        session = SimpleNamespace(
            agent=agent or FakeAgent([[_token("好的")]], ["satisfied"]),
            run_lock=asyncio.Lock(),
        )
        get_session = AsyncMock(return_value=session)

        async def fake_save_goal(g):
            saved_goals.append(dict(g))

        with ExitStack() as stack:
            stack.enter_context(patch.object(chat.agent_loader, "get_session", get_session))
            stack.enter_context(patch.object(
                chat.agent_loader, "get_display_messages", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(
                chat.agent_loader, "get_goal", AsyncMock(return_value=goal)))
            stack.enter_context(patch.object(
                chat.agent_loader, "save_goal", side_effect=fake_save_goal))
            for name in ("save_display_messages", "save_harness_trace", "save_conversation"):
                stack.enter_context(patch.object(chat.agent_loader, name, AsyncMock()))
            stack.enter_context(patch.object(
                sandbox_manager, "acquire_lease", return_value=False))
            chunks = [c async for c in chat.stream_chat_response.__wrapped__(
                message, "thread-goal", "user-goal", resume_data=resume_data)]
        events = [(c.split("\n")[0][7:], json.loads(c.split("\n")[1][6:])) for c in chunks]
        return events, saved_goals, get_session

    async def test_goal_auto_continues_until_satisfied(self):
        agent = FakeAgent(
            [[_token("第一轮：查到缺货")], [_token("第二轮：方案已给出")]],
            ["needs_revision", "satisfied"],
        )
        events, saved, _ = await self.run_chat(
            "/goal 查出缺货物料并给出补货方案", agent=agent)
        self.assertEqual(len(agent.inputs), 2)
        # 第一轮带目标指令 + 完成标准；第二轮是自动续跑指令
        self.assertIn("【目标模式 /goal】", agent.inputs[0]["messages"][0]["content"])
        self.assertIn("[GOAL-COMPLETION]", agent.inputs[0]["rubric"])
        self.assertIn("上一轮审查未通过", agent.inputs[1]["messages"][0]["content"])
        done = events[-1][1]
        self.assertEqual(done["goal"]["status"], "completed")
        self.assertEqual(done["goal"]["turns_used"], 2)
        self.assertTrue(any(k == "goal_update" for k, _ in events))
        self.assertEqual(saved[-1]["status"], "completed")

    async def test_goal_budget_exhausted_pauses(self):
        agent = FakeAgent([[_token("推进中")]], ["needs_revision"])
        with patch.dict(os.environ, {"GOAL_MAX_TURNS": "2"}):
            events, _, _ = await self.run_chat("/goal 持续推进的任务", agent=agent)
        self.assertEqual(len(agent.inputs), 2)
        self.assertEqual(events[-1][1]["goal"]["status"], "paused")

    async def test_write_attempt_blocks_auto_continue(self):
        agent = FakeAgent(
            [[_tool_call("order_create"), _token("已下单")]],
            ["needs_revision"],
        )
        events, _, _ = await self.run_chat("/goal 给缺货物料下单", agent=agent)
        self.assertEqual(len(agent.inputs), 1)  # 不自动续跑，防重复下单
        self.assertEqual(events[-1][1]["goal"]["status"], "blocked")

    async def test_no_verdict_does_not_fake_complete(self):
        agent = FakeAgent([[_token("做完了")]], [None])
        events, _, _ = await self.run_chat("/goal 做一件事", agent=agent)
        self.assertEqual(len(agent.inputs), 1)
        self.assertEqual(events[-1][1]["goal"]["status"], "blocked")

    async def test_status_command_needs_no_agent(self):
        events, _, get_session = await self.run_chat("/goal")
        get_session.assert_not_called()
        text = "".join(v.get("content", "") for k, v in events if k == "token")
        self.assertIn("没有目标", text)

    async def test_set_does_not_silently_replace_open_goal(self):
        goal = new_goal("thread-goal", "user-goal", "旧目标", max_turns=3)
        events, _, get_session = await self.run_chat("/goal 新目标", goal=goal)
        get_session.assert_not_called()
        text = "".join(v.get("content", "") for k, v in events if k == "token")
        self.assertIn("replace", text)
        self.assertIn("旧目标", text)

    async def test_pause_and_clear_are_deterministic(self):
        goal = new_goal("thread-goal", "user-goal", "目标甲", max_turns=3)
        events, saved, get_session = await self.run_chat("/goal pause", goal=goal)
        get_session.assert_not_called()
        self.assertEqual(saved[-1]["status"], "paused")

        goal2 = new_goal("thread-goal", "user-goal", "目标乙", max_turns=3)
        events, saved, _ = await self.run_chat("/goal clear", goal=goal2)
        self.assertEqual(saved[-1]["status"], "cancelled")
        self.assertEqual(events[-1][1]["goal"]["status"], "cancelled")

    async def test_approval_interrupt_parks_goal(self):
        interrupt = (), "values", {
            "__interrupt__": [SimpleNamespace(value={
                "action_requests": [{"name": "order_create", "args": {}}]})],
        }
        agent = FakeAgent([[interrupt]], ["needs_revision"])
        events, saved, _ = await self.run_chat("/goal 下单补货", agent=agent)
        self.assertTrue(events[-1][1]["interrupted"])
        self.assertEqual(events[-1][1]["goal"]["status"], "waiting_approval")
        self.assertEqual(saved[-1]["status"], "waiting_approval")

    async def test_rejected_approval_pauses_goal(self):
        goal = new_goal("thread-goal", "user-goal", "下单补货", max_turns=3)
        goal["status"] = "waiting_approval"
        goal["turns_used"] = 1
        agent = FakeAgent([[_token("已取消下单")]], ["needs_revision"])
        # prepare_resume 需要真实中断状态，这里直接绕过它验证目标判定分支。
        prepared = {"kind": "ok", "input": {"messages": []}}
        with patch.object(chat, "prepare_resume", AsyncMock(return_value=prepared)):
            events, saved, _ = await self.run_chat(
                "", agent=agent, goal=goal,
                resume_data={"decisions": [{"type": "reject"}]})
        self.assertEqual(len(agent.inputs), 1)  # 不自动重试被拒的写操作
        self.assertEqual(events[-1][1]["goal"]["status"], "paused")

    async def test_normal_message_carries_active_goal_without_burning_budget(self):
        goal = new_goal("thread-goal", "user-goal", "补齐缺货", max_turns=3)
        goal["turns_used"] = 1
        agent = FakeAgent([[_token("A 物料库存 5 件，目标达成")]], ["satisfied"])
        events, _, _ = await self.run_chat("先查 A 物料", agent=agent, goal=goal)
        content = agent.inputs[0]["messages"][0]["content"]
        self.assertIn("补齐缺货", content)
        self.assertIn("先查 A 物料", content)
        self.assertEqual(events[-1][1]["goal"]["status"], "completed")
        self.assertEqual(events[-1][1]["goal"]["turns_used"], 1)


if __name__ == "__main__":
    unittest.main()
