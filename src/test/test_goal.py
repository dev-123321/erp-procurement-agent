""" /goal 纯逻辑单测：解析、状态机、完成标准。不依赖 Mongo/LLM/FastAPI。"""
import os
import unittest
from unittest.mock import patch

from src.agent.goal import (
    GOAL_RUBRIC_MARKER,
    decide_after_run,
    format_status,
    goal_prompt,
    goal_rubric,
    max_turns_from_env,
    new_goal,
    parse_goal_command,
    resume_goal,
)


class ParseGoalCommandTests(unittest.TestCase):
    def test_non_goal_messages_pass_through(self):
        self.assertIsNone(parse_goal_command("查一下库存"))
        self.assertIsNone(parse_goal_command("这个 /goal 是什么意思"))
        self.assertIsNone(parse_goal_command(""))

    def test_set_objective(self):
        cmd = parse_goal_command("/goal 把低于安全库存的物料比价后给出补货方案")
        self.assertEqual(cmd.action, "set")
        self.assertIn("安全库存", cmd.objective)

    def test_bare_goal_is_status(self):
        self.assertEqual(parse_goal_command("/goal").action, "status")
        self.assertEqual(parse_goal_command("  /goal  ").action, "status")

    def test_subcommands_and_chinese_aliases(self):
        for text, action in [
            ("/goal pause", "pause"), ("/goal 暂停", "pause"),
            ("/goal resume", "resume"), ("/goal 继续", "resume"),
            ("/goal clear", "clear"), ("/goal cancel", "clear"),
            ("/goal 取消", "clear"), ("/goal status", "status"),
            ("/goal help", "help"),
        ]:
            self.assertEqual(parse_goal_command(text).action, action, text)

    def test_replace_needs_objective(self):
        cmd = parse_goal_command("/goal replace 新目标")
        self.assertEqual((cmd.action, cmd.objective), ("replace", "新目标"))
        self.assertEqual(parse_goal_command("/goal replace").action, "invalid")

    def test_subcommand_with_args_is_invalid(self):
        self.assertEqual(parse_goal_command("/goal pause 一下").action, "invalid")

    def test_objective_too_long_is_invalid(self):
        self.assertEqual(parse_goal_command("/goal " + "长" * 2001).action, "invalid")

    def test_objective_starting_with_reserved_word_via_replace(self):
        # 目标本身以 pause 开头时用 replace 表达，避免被当子命令吞掉。
        cmd = parse_goal_command("/goal replace pause 旧供应商的合作并找替代")
        self.assertEqual(cmd.action, "replace")
        self.assertTrue(cmd.objective.startswith("pause"))


class GoalStateMachineTests(unittest.TestCase):
    def make_goal(self, budget=3, used=1):
        goal = new_goal("t1", "u1", "补齐缺货物料", max_turns=budget)
        goal["turns_used"] = used
        return goal

    def test_satisfied_completes(self):
        goal = self.make_goal()
        action, _ = decide_after_run(goal, verdict="satisfied", verdict_reason="订单 PO-1 已创建")
        self.assertEqual(action, "complete")
        self.assertEqual(goal["status"], "completed")

    def test_needs_revision_continues_within_budget(self):
        goal = self.make_goal(budget=3, used=1)
        action, _ = decide_after_run(goal, verdict="needs_revision", verdict_reason="还差比价")
        self.assertEqual(action, "continue")
        self.assertEqual(goal["status"], "active")

    def test_budget_exhausted_pauses(self):
        goal = self.make_goal(budget=2, used=2)
        action, _ = decide_after_run(goal, verdict="needs_revision")
        self.assertEqual(action, "stop")
        self.assertEqual(goal["status"], "paused")

    def test_resume_extends_budget(self):
        goal = self.make_goal(budget=2, used=2)
        goal["status"] = "paused"
        resume_goal(goal)
        self.assertEqual(goal["status"], "active")
        self.assertGreater(goal["turn_budget"], goal["turns_used"])

    def test_interrupt_waits_for_approval(self):
        goal = self.make_goal()
        action, _ = decide_after_run(goal, verdict=None, interrupted=True)
        self.assertEqual(action, "stop")
        self.assertEqual(goal["status"], "waiting_approval")

    def test_write_attempted_blocks_auto_continue(self):
        # 写过 ERP 但未判定达成：防重复下单，必须停下人工核对。
        goal = self.make_goal()
        action, _ = decide_after_run(
            goal, verdict="needs_revision", write_attempted=True)
        self.assertEqual(action, "stop")
        self.assertEqual(goal["status"], "blocked")

    def test_no_verdict_blocks_instead_of_fake_complete(self):
        for verdict in (None, "grader_error"):
            goal = self.make_goal()
            action, _ = decide_after_run(goal, verdict=verdict)
            self.assertEqual(action, "stop")
            self.assertEqual(goal["status"], "blocked")

    def test_rejected_approval_pauses_without_retry(self):
        goal = self.make_goal()
        action, _ = decide_after_run(
            goal, verdict="needs_revision", write_attempted=True, resume_rejected=True)
        self.assertEqual(action, "stop")
        self.assertEqual(goal["status"], "paused")

    def test_error_blocks(self):
        goal = self.make_goal()
        action, _ = decide_after_run(goal, verdict=None, error=True)
        self.assertEqual((action, goal["status"]), ("stop", "blocked"))


class GoalPromptTests(unittest.TestCase):
    def test_rubric_carries_marker_objective_and_approval_line(self):
        goal = new_goal("t1", "u1", "5 万元内补齐缺货", max_turns=3)
        rubric = goal_rubric(goal)
        self.assertTrue(rubric.startswith(GOAL_RUBRIC_MARKER))
        self.assertIn("5 万元内补齐缺货", rubric)
        self.assertIn("人工审批", rubric)
        self.assertIn("不算达成", rubric)

    def test_prompt_carries_goal_block_and_user_message(self):
        goal = new_goal("t1", "u1", "补齐缺货", max_turns=3)
        prompt = goal_prompt(goal, user_message="先查 A 物料")
        self.assertIn("【目标模式 /goal】", prompt)
        self.assertIn("先查 A 物料", prompt)
        self.assertIn("不构成绕过审批", prompt)

    def test_status_format(self):
        self.assertIn("没有目标", format_status(None))
        goal = new_goal("t1", "u1", "补齐缺货", max_turns=3)
        text = format_status(goal)
        self.assertIn("补齐缺货", text)
        self.assertIn("0/3 轮", text)

    def test_max_turns_env_clamped(self):
        with patch.dict(os.environ, {"GOAL_MAX_TURNS": "99"}):
            self.assertEqual(max_turns_from_env(), 20)
        with patch.dict(os.environ, {"GOAL_MAX_TURNS": "abc"}):
            self.assertEqual(max_turns_from_env(), 3)


if __name__ == "__main__":
    unittest.main()
