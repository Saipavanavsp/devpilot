import { useEffect, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { Findings } from "../components/Findings";
import { Route } from "../components/Route";
import { elapsed, tokensOf } from "../components/TaskStrip";
import { Trace } from "../components/Trace";
import { Diff, Empty, Panel, Problem, Status } from "../components/ui";
import { api, DEMO, followTask } from "../lib/api";
import { count, duration, label, money, safeUrl } from "../lib/format";
import { useAction, useCan, useResource, useSession } from "../lib/hooks";
import { FINAL, type Approval, type Finding, type ModelCall, type TaskDetail, type TestReport, type TraceEvent } from "../lib/types";
import { workflowAt } from "../lib/workflow";

const TABS = ["trace", "plan", "changes", "tests", "review", "cost"] as const;
type Tab = (typeof TABS)[number];
const EVENTS_PER_PAGE = 1000;
const REPLAY_MS = 220;

/** All events of a task: the recorded ones first, then live ones until it ends. */
function useEvents(base: string, onStatus: () => void) {
  const [events, setEvents] = useState<TraceEvent[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const abort = new AbortController();
    const load = async () => {
      let after = 0;
      const all: TraceEvent[] = [];
      for (;;) {
        const page = await api<TraceEvent[]>("GET", `${base}/events?count=${EVENTS_PER_PAGE}&after=${after}`);
        if (abort.signal.aborted) return;
        all.push(...page);
        setEvents([...all]);
        after = all.at(-1)?.seq ?? 0;
        if (DEMO || page.length < EVENTS_PER_PAGE) break;
      }
      if (DEMO) return;
      await followTask(
        base,
        after,
        { onEvent: (event) => setEvents((old) => [...old, event]), onStatus },
        abort.signal,
      );
    };
    load().catch((problem: Error) => {
      if (!abort.signal.aborted) setError(problem.message);
    });
    return () => abort.abort();
  }, [base, onStatus]);

  return { events, error };
}

function Replay({
  total,
  position,
  onChange,
}: {
  total: number;
  position: number | null;
  onChange: (value: number | null) => void;
}) {
  const [playing, setPlaying] = useState(false);
  const current = position ?? total;

  useEffect(() => {
    if (!playing) return;
    if (current >= total) {
      setPlaying(false);
      onChange(null);
      return;
    }
    const timer = setTimeout(() => onChange(current + 1), REPLAY_MS);
    return () => clearTimeout(timer);
  }, [playing, current, total, onChange]);

  return (
    <div className="mt-3 flex items-center gap-3">
      <button
        className="btn"
        onClick={() => {
          if (!playing && current >= total) onChange(1);
          setPlaying(!playing);
        }}
      >
        {playing ? "Pause" : "Replay"}
      </button>
      <input
        type="range"
        className="grow accent-route"
        min={1}
        max={total}
        value={current}
        aria-label="Position in the recorded run"
        aria-valuetext={`Event ${current} of ${total}`}
        onChange={(event) => {
          setPlaying(false);
          const value = Number(event.target.value);
          onChange(value === total ? null : value);
        }}
      />
      <span className="w-24 text-right text-sm text-soft">
        {current} of {total}
      </span>
    </div>
  );
}

function Decision({ approval, base, onDone }: { approval: Approval; base: string; onDone: () => void }) {
  const canDecide = useCan("admin");
  const [comment, setComment] = useState("");
  const decide = useAction(async (approved: boolean) => {
    await api("POST", `${base}/decision`, { approved, comment });
    onDone();
  });
  const { action, verification, security_warnings: warnings = [] } = approval.payload;
  const notes = [...(verification?.attention ?? []), ...warnings.map((text) => `The task text ${text}.`)];
  return (
    <section className="border-l-8 border-hold bg-hold-fill p-4" aria-label="Decision needed">
      <h2>{approval.kind === "plan" ? "Should the agents follow this plan?" : "Should this be published?"}</h2>
      {action && (
        <p className="break-words">
          Pushes branch {action.branch} and opens a pull request into {action.base} of {action.repository}.
        </p>
      )}
      {verification && <p>Final check: {verification.reason}</p>}
      {notes.length > 0 && (
        <ul className="mt-2 list-disc pl-5">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {canDecide ? (
        <div className="mt-3 flex flex-wrap gap-2">
          <input
            className="field max-w-sm"
            aria-label="Comment"
            placeholder={approval.kind === "plan" ? "Comment, or what to change" : "Comment"}
            value={comment}
            onChange={(event) => setComment(event.target.value)}
          />
          <button className="btn btn-main" disabled={decide.pending} onClick={() => void decide.run(true)}>
            Approve
          </button>
          <button className="btn btn-danger" disabled={decide.pending} onClick={() => void decide.run(false)}>
            Reject
          </button>
        </div>
      ) : (
        <p className="mt-2">An administrator has to decide.</p>
      )}
      <Problem>{decide.error}</Problem>
    </section>
  );
}

function PlanTab({ task }: { task: TaskDetail }) {
  const { steps = [], acceptance_criteria: criteria = [], risks = [] } = task.plan;
  if (!steps.length) return <Empty>The planner hasn&apos;t finished yet.</Empty>;
  return (
    <div className="max-w-3xl space-y-5">
      <ol className="list-decimal space-y-2 pl-6">
        {steps.map((step) => (
          <li key={step.id}>
            <strong>{step.title}</strong>
            <p>{step.description}</p>
            {step.files.length > 0 && <code className="font-mono text-sm">{step.files.join(", ")}</code>}
          </li>
        ))}
      </ol>
      <div>
        <h3 className="font-bold">Done when</h3>
        <ul className="list-disc pl-6">
          {criteria.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </div>
      {risks.length > 0 && (
        <div>
          <h3 className="font-bold">Risks</h3>
          <ul className="list-disc pl-6">
            {risks.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function ChangesTab({ base, version }: { base: string; version: string }) {
  const diff = useResource<string>(`${base}/diff?v=${version}`);
  if (diff.error) return <Problem>{diff.error}</Problem>;
  return diff.data === null ? <p>Loading…</p> : <Diff text={diff.data} />;
}

function TestsTab({ base, live }: { base: string; live: boolean }) {
  const { data, error } = useResource<TestReport[]>(`${base}/tests`, live ? 5_000 : undefined);
  if (!data) return <Problem>{error}</Problem>;
  if (!data.length) return <Empty>No tests have run yet.</Empty>;
  return (
    <div className="space-y-4">
      <div className="overflow-x-auto">
        <table className="data">
          <thead>
            <tr>
              <th>Run</th>
              <th>Found</th>
              <th>Passed</th>
              <th>Failed</th>
              <th>Skipped</th>
              <th>Coverage</th>
              <th>Time</th>
            </tr>
          </thead>
          <tbody>
            {data.map((report) => (
              <tr key={report.created_at}>
                <td>{label(report.phase)}</td>
                <td>{report.discovered}</td>
                <td>{report.passed}</td>
                <td className={report.failed ? "font-bold text-alert" : ""}>{report.failed}</td>
                <td>{report.skipped}</td>
                <td>{report.coverage_percent === null ? "Not measured" : `${report.coverage_percent}%`}</td>
                <td>{report.duration_seconds}s</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {data.flatMap((report) =>
        report.failures.map((failure, index) => (
          <details key={`${report.created_at}${index}`}>
            <summary className="break-words">
              {label(report.phase)}: {failure.test} {failure.message}
            </summary>
            <pre className="code wrap mt-1">{failure.trace}</pre>
          </details>
        )),
      )}
    </div>
  );
}

function ReviewTab({ task, base, live }: { task: TaskDetail; base: string; live: boolean }) {
  const { data, error } = useResource<Finding[]>(`${base}/review`, live ? 5_000 : undefined);
  const tools = Object.entries(task.report.review_tools ?? {});
  return (
    <div className="space-y-4">
      {task.report.review_summary && <p className="max-w-3xl">{task.report.review_summary}</p>}
      <Problem>{error}</Problem>
      {data && (data.length ? <Findings findings={data} /> : <Empty>No findings.</Empty>)}
      {tools.length > 0 && (
        <details>
          <summary>What was checked</summary>
          <table className="data mt-2">
            <tbody>
              {tools.map(([tool, result]) => (
                <tr key={tool}>
                  <td>{tool}</td>
                  <td className="break-words">{result}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
    </div>
  );
}

function CostTab({ base, live }: { base: string; live: boolean }) {
  const { data, error } = useResource<ModelCall[]>(`${base}/model-calls`, live ? 5_000 : undefined);
  if (!data) return <Problem>{error}</Problem>;
  if (!data.length) return <Empty>No model has been called yet.</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="data">
        <thead>
          <tr>
            <th>Agent</th>
            <th>Model</th>
            <th>Tokens in</th>
            <th>From cache</th>
            <th>Tokens out</th>
            <th>Time</th>
            <th>Cost</th>
          </tr>
        </thead>
        <tbody>
          {data.map((call, index) => (
            <tr key={index} className={call.error ? "text-alert" : ""}>
              <td>{label(call.agent)}</td>
              <td>{call.error ?? call.model}</td>
              <td>{count(call.input_tokens)}</td>
              <td>{count(call.cache_tokens)}</td>
              <td>{count(call.output_tokens)}</td>
              <td>{duration(call.latency_ms)}</td>
              <td>{money(call.cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function TaskView() {
  const { id } = useParams();
  const base = `/orgs/${useSession().org.id}/tasks/${id}`;
  const canRun = useCan("developer");
  const task = useResource<TaskDetail>(base, DEMO ? undefined : 5_000);
  const { events, error } = useEvents(base, task.reload);
  const [tab, setTab] = useState<Tab>("trace");
  const [position, setPosition] = useState<number | null>(null);
  const control = useAction(async (action: "cancel" | "retry") => {
    await api("POST", `${base}/${action}`, {});
    task.reload();
  });
  const data = task.data;
  const shown = useMemo(() => (position === null ? events : events.slice(0, position)), [events, position]);
  const view = useMemo(
    () => workflowAt(shown, position === null ? data?.status : undefined),
    [shown, position, data?.status],
  );
  if (!data) return task.error ? <Problem>{task.error}</Problem> : <p>Loading…</p>;

  const live = !FINAL.includes(data.status);
  const pending = data.approvals.find((approval) => approval.status === "pending");
  const pullRequest = safeUrl(data.pr_url);
  return (
    <div className="space-y-4">
      <header>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <h1 className="max-w-4xl break-words">{data.title}</h1>
          <div className="flex items-center gap-3">
            <Status value={data.status} />
            {canRun && live && (
              <button className="btn btn-danger" disabled={control.pending} onClick={() => void control.run("cancel")}>
                Cancel task
              </button>
            )}
            {canRun && data.status === "failed" && (
              <button className="btn" disabled={control.pending} onClick={() => void control.run("retry")}>
                Continue task
              </button>
            )}
          </div>
        </div>
        <p className="mt-1 text-soft">
          {data.repository ?? "Empty workspace"}, {data.model}, {elapsed(data)}, {count(tokensOf(data))} tokens,{" "}
          {money(data.cost_usd)}, trace <code className="font-mono text-sm">{data.trace_id.slice(0, 12)}</code>
        </p>
        {data.description.trim() !== data.title && (
          <details className="mt-2">
            <summary>Full description</summary>
            <p className="wrap mt-1 max-w-3xl">{data.description}</p>
          </details>
        )}
      </header>
      <Problem>{control.error ?? error}</Problem>
      {pending && data.status === "awaiting_approval" && (
        <Decision approval={pending} base={base} onDone={task.reload} />
      )}
      <Panel title="Workflow">
        <Route view={view} />
        {!live && events.length > 1 && <Replay total={events.length} position={position} onChange={setPosition} />}
      </Panel>
      {!live && (
        <Panel title="Result">
          {data.error && <p className="mb-2 font-bold break-words">{data.error}</p>}
          {data.summary && <p className="wrap max-w-3xl">{data.summary}</p>}
          {!data.summary && !data.error && <p>The task ended before it produced a result.</p>}
          {data.report.verification?.attention?.map((note) => (
            <p key={note} className="mt-2 border-l-4 border-hold pl-3">
              {note}
            </p>
          ))}
          {pullRequest && (
            <p className="mt-2">
              Pull request: <a href={pullRequest}>{pullRequest}</a>
            </p>
          )}
        </Panel>
      )}
      <div className="strip min-w-0">
        <div role="tablist" aria-label="Details" className="flex overflow-x-auto border-b border-rule">
          {TABS.map((name) => (
            <button
              key={name}
              role="tab"
              id={`tab-${name}`}
              aria-selected={tab === name}
              aria-controls="tab-panel"
              className={`border-b-4 px-4 py-2 ${tab === name ? "border-route font-bold" : "border-transparent"}`}
              onClick={() => setTab(name)}
            >
              {label(name)}
            </button>
          ))}
        </div>
        <div role="tabpanel" id="tab-panel" aria-labelledby={`tab-${tab}`} className="p-4">
          {tab === "trace" && (shown.length ? <Trace events={shown} /> : <Empty>{live ? "Waiting for a worker." : "Nothing was recorded."}</Empty>)}
          {tab === "plan" && <PlanTab task={data} />}
          {tab === "changes" && <ChangesTab base={base} version={data.status} />}
          {tab === "tests" && <TestsTab base={base} live={live} />}
          {tab === "review" && <ReviewTab task={data} base={base} live={live} />}
          {tab === "cost" && <CostTab base={base} live={live} />}
        </div>
      </div>
    </div>
  );
}
