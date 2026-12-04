import type { ReactNode } from "react";
import { clock, count, duration, label, money } from "../lib/format";
import type { TraceEvent } from "../lib/types";

interface ToolCallPayload {
  tool: string;
  input: Record<string, unknown>;
  result: string;
  is_error: boolean;
}

const str = (value: unknown) => (typeof value === "string" ? value : value == null ? "" : String(value));
const num = (value: unknown) => (typeof value === "number" ? value : 0);
const list = <T,>(value: unknown) => (Array.isArray(value) ? (value as T[]) : []);
const record = (value: unknown) =>
  value && typeof value === "object" ? (value as Record<string, unknown>) : {};

function ToolCall({ call }: { call: ToolCallPayload }) {
  const target = str(call.input.path ?? call.input.command ?? call.input.query ?? call.input.target);
  return (
    <details className="mt-1">
      <summary className={call.is_error ? "text-alert" : ""}>
        <code className="font-mono text-sm break-all">
          {call.tool} {target}
        </code>
        {call.is_error && " (error)"}
      </summary>
      <pre className="code wrap mt-1 max-h-80">{JSON.stringify(call.input, null, 2)}</pre>
      <pre className="code wrap mt-1 max-h-96">{call.result}</pre>
    </details>
  );
}

function describe({ type, payload }: TraceEvent): ReactNode {
  switch (type) {
    case "agent_started":
      return `Starts ${str(payload.node).replace("_", " ")}`;
    case "agent_finished":
      return `${label(str(payload.status))} after ${duration(num(payload.duration_ms))}${
        payload.detail ? `: ${str(payload.detail)}` : ""
      }`;
    case "transition":
      return (
        <>
          <strong>
            {str(payload.source)} to {str(payload.target)}
          </strong>
          : {str(payload.reason)}
        </>
      );
    case "model_call": {
      const usage = record(payload.usage);
      return (
        <span className="text-soft">
          {str(payload.model)} read {count(num(usage.input_tokens) + num(usage.cache_read_tokens))} tokens and wrote{" "}
          {count(num(usage.output_tokens))} in {duration(num(payload.latency_ms))}, {money(num(payload.cost_usd))}
          {payload.error ? <span className="text-alert"> Failed: {str(payload.error)}</span> : null}
        </span>
      );
    }
    case "step":
      return (
        <>
          {payload.thought ? <p className="wrap">{str(payload.thought)}</p> : null}
          {list<ToolCallPayload>(payload.tool_calls).map((call, index) => (
            <ToolCall key={index} call={call} />
          ))}
        </>
      );
    case "tests":
      return `Tests (${label(str(payload.phase)).toLowerCase()}): ${num(payload.passed)} passed, ${num(payload.failed)} failed, ${num(payload.skipped)} skipped`;
    case "review":
      return `Review finished, ${list(payload.findings).length} finding(s)`;
    case "retrieval":
      return (
        <details>
          <summary>Retrieved {list(payload.results).length} excerpts from the index</summary>
          <ul className="mt-1 font-mono text-sm">
            {list<Record<string, unknown>>(payload.results).map((hit, index) => (
              <li key={index} className="break-all">
                {str(hit.citation)} {str(hit.symbol)}
              </li>
            ))}
          </ul>
        </details>
      );
    case "sandbox_usage":
      return `The sandbox used ${Math.round(num(payload.peak_memory_bytes) / 1e6)} MB of memory at most, and ${num(payload.cpu_seconds).toFixed(1)}s of CPU time`;
    case "approval_requested":
      return `Asks a person to approve the ${payload.kind === "plan" ? "plan" : "publication"}`;
    case "published":
      return `Opened a pull request from ${str(payload.branch)}`;
    case "security":
      return (
        <span className="text-alert">
          {label(str(payload.warning))}: {list<string>(payload.why).join(", ")}
        </span>
      );
    default:
      return null;
  }
}

export function Trace({ events }: { events: TraceEvent[] }) {
  return (
    <ol>
      {events.map((event) => {
        const content = describe(event);
        if (!content) return null;
        return (
          <li
            key={event.seq}
            className="grid grid-cols-[4.75rem_1fr] gap-x-3 border-b border-rule py-2 sm:grid-cols-[4.75rem_7.5rem_1fr]"
          >
            <time className="font-mono text-sm text-soft" dateTime={event.created_at}>
              {clock(event.created_at)}
            </time>
            <span className="font-bold">{event.agent ? label(event.agent) : "Workflow"}</span>
            <div className="col-span-2 min-w-0 break-words sm:col-span-1">{content}</div>
          </li>
        );
      })}
    </ol>
  );
}
