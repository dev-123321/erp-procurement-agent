"use client";

import { GoalInfo } from "@/lib/types";

interface Props {
  goal: GoalInfo | null;
  streaming: boolean;
  onCommand: (command: string) => void;
}

const STATUS_STYLE: Record<GoalInfo["status"], string> = {
  active: "bg-blue-50 border-blue-200 text-blue-800",
  paused: "bg-gray-50 border-gray-200 text-gray-600",
  blocked: "bg-amber-50 border-amber-200 text-amber-800",
  waiting_approval: "bg-orange-50 border-orange-200 text-orange-800",
  completed: "bg-green-50 border-green-200 text-green-800",
  cancelled: "bg-gray-50 border-gray-200 text-gray-500",
};

/**
 * /goal 目标横幅：显示持久目标、状态与自动续跑轮次。
 * 按钮只是替用户输入对应 /goal 命令，逻辑全在后端。
 */
export default function GoalBar({ goal, streaming, onCommand }: Props) {
  if (!goal || goal.status === "cancelled") return null;

  const open = goal.status !== "completed";
  return (
    <div className="px-6 pt-2">
      <div
        className={`max-w-3xl mx-auto flex items-center gap-2 border rounded-xl px-3 py-2 text-xs ${STATUS_STYLE[goal.status]}`}
      >
        <span className="shrink-0">🎯</span>
        <span className="flex-1 min-w-0 truncate" title={goal.objective}>
          <span className="font-medium">{goal.objective}</span>
          {goal.last_reason && (
            <span className="opacity-70"> · {goal.last_reason}</span>
          )}
        </span>
        <span className="shrink-0 whitespace-nowrap">
          {goal.status_label} · {goal.turns_used}/{goal.turn_budget} 轮
        </span>
        {open && goal.status === "active" && (
          <button
            onClick={() => onCommand("/goal pause")}
            className="shrink-0 px-2 py-0.5 rounded-full bg-white/70 hover:bg-white border border-current/20"
            title={streaming ? "当前轮结束后暂停" : "暂停目标"}
          >
            暂停
          </button>
        )}
        {open && (goal.status === "paused" || goal.status === "blocked") && (
          <button
            onClick={() => onCommand("/goal resume")}
            disabled={streaming}
            className="shrink-0 px-2 py-0.5 rounded-full bg-white/70 hover:bg-white border border-current/20 disabled:opacity-50"
          >
            继续
          </button>
        )}
        {open && (
          <button
            onClick={() => onCommand("/goal clear")}
            className="shrink-0 px-2 py-0.5 rounded-full bg-white/70 hover:bg-white border border-current/20"
            title={streaming ? "当前轮结束后取消" : "取消目标"}
          >
            取消
          </button>
        )}
      </div>
    </div>
  );
}
