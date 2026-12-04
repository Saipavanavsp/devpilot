import { Link } from "react-router-dom";
import { TaskStrip } from "../components/TaskStrip";
import { Empty, Panel, Problem } from "../components/ui";
import { count, duration, label, money } from "../lib/format";
import { useResource, useSession } from "../lib/hooks";
import type { Paged, Stats, TaskSummary } from "../lib/types";

function Daily({ days }: { days: Stats["daily"] }) {
  const most = Math.max(1, ...days.map((day) => day.finished + day.other));
  const height = 110;
  const scale = (value: number) => (value / most) * height;
  return (
    <figure>
      <svg
        viewBox="0 0 560 140"
        className="w-full"
        role="img"
        aria-label={`Tasks per day: ${days.map((d) => `${d.date}: ${d.finished} finished, ${d.other} other`).join("; ")}`}
      >
        <path d={`M0 ${height + 4.5}H560`} className="stroke-rule" />
        {days.map((day, index) => {
          const x = index * 40 + 6;
          const other = scale(day.other);
          const finished = scale(day.finished);
          return (
            <g key={day.date}>
              <title>{`${day.date}: ${day.finished} finished, ${day.other} other, ${money(day.cost_usd)}`}</title>
              <rect x={x - 6} y={0} width={40} height={140} fill="transparent" />
              <rect x={x} y={height + 4 - finished} width={28} height={finished} className="fill-clear" />
              <rect
                x={x}
                y={height + 2 - finished - other}
                width={28}
                height={other}
                className="fill-hold"
              />
              {index % 3 === 1 && (
                <text x={x + 14} y={134} textAnchor="middle" className="fill-soft text-[12px]">
                  {new Date(day.date).toLocaleDateString("en-GB", { day: "numeric", month: "short" })}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      <figcaption className="flex gap-5 text-sm">
        <span className="flex items-center gap-2">
          <span className="size-3 bg-clear" aria-hidden /> Finished and verified
        </span>
        <span className="flex items-center gap-2">
          <span className="size-3 bg-hold" aria-hidden /> Everything else
        </span>
      </figcaption>
    </figure>
  );
}

export function Dashboard() {
  const base = `/orgs/${useSession().org.id}`;
  const stats = useResource<Stats>(`${base}/stats`, 10_000);
  const recent = useResource<Paged<TaskSummary>>(`${base}/tasks?limit=8`, 5_000);
  const data = stats.data;
  if (!data) return stats.error ? <Problem>{stats.error}</Problem> : <p>Loading…</p>;

  const facts: [string, string][] = [
    ["Tasks", count(data.total)],
    ["Finished", count(data.finished)],
    ["Not finished", count(data.failed)],
    ["Active", count(data.active)],
    ["Agents running", count(data.running_agents)],
    ["Tokens", count(data.input_tokens + data.output_tokens + data.cache_tokens)],
    ["Estimated cost", money(data.cost_usd)],
  ];
  return (
    <div className="space-y-5">
      <h1>
        {data.success_rate === null
          ? "No task has ended yet"
          : `${Math.round(data.success_rate * 100)}% of ended tasks finished with passing tests`}
      </h1>
      {data.awaiting_approval > 0 && (
        <p className="border-l-8 border-hold bg-hold-fill px-4 py-3">
          {data.awaiting_approval} {data.awaiting_approval === 1 ? "task is" : "tasks are"} waiting for a decision.{" "}
          <Link to="/tasks?status=awaiting_approval">Decide now</Link>
        </p>
      )}
      <dl className="strip flex flex-wrap">
        {facts.map(([name, value]) => (
          <div key={name} className="grow border-r border-rule px-4 py-3 last:border-r-0">
            <dt className="text-sm text-soft">{name}</dt>
            <dd className="text-lg font-bold">{value}</dd>
          </div>
        ))}
      </dl>
      <div className="grid items-start gap-5 xl:grid-cols-2">
        <Panel title="Last 14 days">
          <Daily days={data.daily} />
        </Panel>
        <Panel title="Work by agent">
          {data.agents.length === 0 ? (
            <Empty>Agents appear here after the first task.</Empty>
          ) : (
            <div className="overflow-x-auto">
              <table className="data">
                <thead>
                  <tr>
                    <th>Agent</th>
                    <th>Model calls</th>
                    <th>Tokens</th>
                    <th>Cost</th>
                    <th>Average wait</th>
                    <th>Errors</th>
                  </tr>
                </thead>
                <tbody>
                  {data.agents.map((agent) => (
                    <tr key={agent.agent}>
                      <td>{label(agent.agent)}</td>
                      <td>{count(agent.calls)}</td>
                      <td>{count(agent.tokens)}</td>
                      <td>{money(agent.cost_usd)}</td>
                      <td>{duration(agent.average_latency_ms)}</td>
                      <td>{agent.errors}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
      </div>
      <section aria-label="Recent tasks">
        <div className="mb-2 flex items-baseline justify-between">
          <h2>Recent tasks</h2>
          <Link to="/tasks">All tasks</Link>
        </div>
        {recent.data?.items.length ? (
          <ul className="space-y-1.5">
            {recent.data.items.map((task) => (
              <TaskStrip key={task.id} task={task} />
            ))}
          </ul>
        ) : (
          <Empty>
            Nothing here yet. <Link to="/tasks/new">Submit the first task</Link>.
          </Empty>
        )}
      </section>
    </div>
  );
}
