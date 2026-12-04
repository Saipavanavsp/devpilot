import { Link } from "react-router-dom";
import { count, dateTime, duration, money } from "../lib/format";
import type { TaskSummary } from "../lib/types";
import { Status, toneOf, type Tone } from "./ui";

const EDGE: Record<Tone, string> = {
  clear: "border-l-clear",
  hold: "border-l-hold",
  alert: "border-l-alert",
  route: "border-l-route",
  soft: "border-l-rule",
};

export function elapsed(task: TaskSummary): string {
  if (!task.started_at) return "Not started";
  const end = task.finished_at ? new Date(task.finished_at) : new Date();
  return duration(end.getTime() - new Date(task.started_at).getTime());
}

export const tokensOf = (task: TaskSummary) => task.input_tokens + task.output_tokens + task.cache_tokens;

export function TaskStrip({ task }: { task: TaskSummary }) {
  return (
    <li className={`strip border-l-8 ${EDGE[toneOf(task.status)]}`}>
      <div className="grid gap-x-6 gap-y-1 px-4 py-3 lg:grid-cols-[1fr_auto]">
        <div className="min-w-0">
          <Link to={`/tasks/${task.id}`} className="block truncate font-bold text-ink no-underline hover:underline">
            {task.title}
          </Link>
          <p className="truncate text-sm text-soft">
            {task.repository ?? "Empty workspace"}, {dateTime(task.created_at)}, {task.model}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-sm">
          {task.status === "running" && task.stage && <span>At {task.stage.replace("_", " ")}</span>}
          <span>{elapsed(task)}</span>
          <span>{count(tokensOf(task))} tokens</span>
          <span>{money(task.cost_usd)}</span>
          <Status value={task.status} />
        </div>
      </div>
    </li>
  );
}
