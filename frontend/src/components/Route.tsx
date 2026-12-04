import { duration } from "../lib/format";
import { STATIONS, type Station, type StationId, type StationState, type WorkflowView } from "../lib/workflow";

// The main line runs left to right. Repairs loop back below it; documentation is a detour.
const POSITIONS: Record<StationId, [number, number]> = {
  supervisor: [70, 40],
  researcher: [210, 40],
  planner: [350, 40],
  coder: [490, 40],
  tester: [630, 40],
  reviewer: [770, 40],
  debugger: [630, 170],
  documenter: [850, 170],
};
const APPROVAL: [number, number] = [910, 40];
const MAIN_LINE: StationId[] = ["supervisor", "researcher", "planner", "coder", "tester", "reviewer"];

const FILL: Record<StationState, string> = {
  pending: "fill-strip stroke-rule",
  running: "fill-route stroke-route station-running",
  completed: "fill-clear stroke-clear",
  failed: "fill-alert stroke-alert",
  waiting: "fill-hold stroke-hold",
};

const STATE_TEXT: Record<StationState, string> = {
  pending: "pending",
  running: "running",
  completed: "completed",
  failed: "failed",
  waiting: "waiting for approval",
};

// A shape as well as a colour, so the state is readable without seeing colour.
const MARKS: Partial<Record<StationState, (x: number, y: number) => string>> = {
  completed: (x, y) => `M${x - 6} ${y}l4 5 8-9`,
  failed: (x, y) => `M${x - 5} ${y - 5}l10 10m0-10l-10 10`,
  waiting: (x, y) => `M${x - 3} ${y - 6}v12m6-12v12`,
};

function Dot({ state, x, y }: { state: StationState; x: number; y: number }) {
  const mark = MARKS[state];
  return (
    <>
      <circle cx={x} cy={y} r={14} strokeWidth={3} className={FILL[state]} />
      {mark && <path d={mark(x, y)} className="fill-none stroke-strip" strokeWidth={3} />}
    </>
  );
}

function Stop({ name, note, state, at: [x, y] }: { name: string; note: string; state: StationState; at: [number, number] }) {
  return (
    <g>
      <Dot state={state} x={x} y={y} />
      <text x={x} y={y + 36} textAnchor="middle" className="fill-ink text-[15px] font-bold">
        {name}
      </text>
      <text x={x} y={y + 54} textAnchor="middle" className="fill-soft text-[12.5px]">
        {note}
      </text>
    </g>
  );
}

function noteOf(station: Station, job: string): string {
  if (station.runs === 0) return job;
  return `${duration(station.durationMs)}${station.runs > 1 ? `, ${station.runs} runs` : ""}`;
}

export function Route({ view }: { view: WorkflowView }) {
  const { stations, repairs, approval } = view;
  const line = (active: boolean) => (active ? "stroke-route" : "stroke-rule");
  const reached = (id: StationId) => stations[id].state !== "pending";
  const summary = STATIONS.map(({ id, name }) => `${name} ${STATE_TEXT[stations[id].state]}`);

  return (
    <>
      <div className="hidden overflow-x-auto md:block">
        <svg
          viewBox="0 0 980 235"
          className="w-full min-w-[760px]"
          role="img"
          aria-label={`Workflow: ${summary.join(", ")}. Repairs: ${repairs}.`}
        >
          <g fill="none" strokeWidth={3}>
            {MAIN_LINE.slice(1).map((id, index) => (
              <path
                key={id}
                d={`M${POSITIONS[MAIN_LINE[index]!][0] + 14} 40H${POSITIONS[id][0] - 14}`}
                className={line(reached(id))}
              />
            ))}
            <path d="M784 40H896" className={line(approval !== "pending")} />
            <g strokeDasharray="7 5">
              <path d="M756 44C712 46 700 70 700 110V130Q700 170 668 170H644" className={line(repairs > 0)} />
              <path d="M616 170H592Q560 170 560 130V110C560 70 548 46 504 44" className={line(repairs > 0)} />
              <path d="M836 40V156M864 170Q984 170 972 100Q964 56 923 45" className={line(reached("documenter"))} />
            </g>
          </g>
          {STATIONS.map(({ id, name, job }) => (
            <Stop key={id} name={name} note={noteOf(stations[id], job)} state={stations[id].state} at={POSITIONS[id]} />
          ))}
          <Stop
            name="Approval"
            note={approval === "waiting" ? "Needs a person" : "Before publishing"}
            state={approval}
            at={APPROVAL}
          />
        </svg>
      </div>
      <ol className="space-y-2 md:hidden">
        {STATIONS.map(({ id, name, job }) => (
          <li key={id} className="flex items-center gap-3">
            <svg viewBox="0 0 34 34" className="size-7 shrink-0" aria-hidden>
              <Dot state={stations[id].state} x={17} y={17} />
            </svg>
            <span>
              <strong>{name}</strong>{" "}
              <span className="text-soft">
                {STATE_TEXT[stations[id].state]}, {noteOf(stations[id], job)}
              </span>
            </span>
          </li>
        ))}
      </ol>
    </>
  );
}
