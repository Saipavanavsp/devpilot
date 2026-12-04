import type { ReactNode } from "react";
import { label } from "../lib/format";

export type Tone = "clear" | "hold" | "alert" | "route" | "soft";

const TONES: Record<string, Tone> = {
  finished: "clear",
  ready: "clear",
  success: "clear",
  completed: "clear",
  approved: "clear",
  active: "clear",
  awaiting_approval: "hold",
  pending: "hold",
  queued: "hold",
  unverified: "hold",
  budget_exceeded: "hold",
  stale: "hold",
  medium: "hold",
  running: "route",
  indexing: "route",
  in_progress: "route",
  failed: "alert",
  failure: "alert",
  refused: "alert",
  critical: "alert",
  high: "alert",
};

const TONE_CLASS: Record<Tone, string> = {
  clear: "bg-clear-fill text-clear",
  hold: "bg-hold-fill text-hold",
  alert: "bg-alert-fill text-alert",
  route: "bg-route text-route-ink",
  soft: "bg-inset text-soft",
};

export const toneOf = (status: string): Tone => TONES[status] ?? "soft";

export function Status({ value }: { value: string }) {
  return (
    <span className={`inline-block rounded-sm px-2 py-0.5 text-sm whitespace-nowrap ${TONE_CLASS[toneOf(value)]}`}>
      {label(value)}
    </span>
  );
}

export function Problem({ children }: { children: ReactNode }) {
  if (!children) return null;
  return (
    <p role="alert" className="my-2 border-l-4 border-alert bg-alert-fill px-3 py-2">
      {children}
    </p>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="py-4 text-soft">{children}</p>;
}

export function Panel({
  title,
  action,
  children,
}: {
  title: string;
  action?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="strip min-w-0 p-4 sm:p-5" aria-label={title}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2>{title}</h2>
        {action}
      </div>
      {children}
    </section>
  );
}

export function Field({ name, hint, children }: { name: string; hint?: string; children: ReactNode }) {
  return (
    // eslint-disable-next-line jsx-a11y/label-has-associated-control -- the control is the child
    <label className="block">
      <span className="mb-1 block font-bold">{name}</span>
      {children}
      {hint && <span className="mt-1 block text-sm text-soft">{hint}</span>}
    </label>
  );
}

export function Pager({
  page,
  onChange,
}: {
  page: { total: number; limit: number; offset: number };
  onChange: (offset: number) => void;
}) {
  const { total, limit, offset } = page;
  if (total <= limit) return null;
  return (
    <nav className="mt-4 flex items-center gap-3" aria-label="Pages">
      <button className="btn" disabled={offset === 0} onClick={() => onChange(Math.max(0, offset - limit))}>
        Newer
      </button>
      <span className="text-soft">
        {offset + 1} to {Math.min(offset + limit, total)} of {total}
      </span>
      <button className="btn" disabled={offset + limit >= total} onClick={() => onChange(offset + limit)}>
        Older
      </button>
    </nav>
  );
}

function diffTone(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---")) return "font-bold";
  if (line.startsWith("+")) return "bg-clear-fill text-clear";
  if (line.startsWith("-")) return "bg-alert-fill text-alert";
  return line.startsWith("@@") ? "text-route" : "";
}

export function Diff({ text }: { text: string }) {
  if (!text.trim()) return <Empty>No files were changed.</Empty>;
  return (
    // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable by keyboard
    <pre className="code max-h-[70vh]" tabIndex={0} aria-label="Changes">
      {text.split("\n").map((line, index) => (
        <span key={index} className={`block min-w-max ${diffTone(line)}`}>
          {line || " "}
        </span>
      ))}
    </pre>
  );
}
