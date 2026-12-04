import type { TraceEvent } from "./types";

export type StationState = "pending" | "running" | "completed" | "failed" | "waiting";

export const STATIONS = [
  { id: "supervisor", name: "Supervisor", job: "Understands the task" },
  { id: "researcher", name: "Researcher", job: "Finds the code" },
  { id: "planner", name: "Planner", job: "Writes the plan" },
  { id: "coder", name: "Coder", job: "Changes the code" },
  { id: "tester", name: "Tester", job: "Writes and runs tests" },
  { id: "reviewer", name: "Reviewer", job: "Looks for defects" },
  { id: "debugger", name: "Debugger", job: "Explains failures" },
  { id: "documenter", name: "Documentation", job: "Updates the docs" },
] as const;

export type StationId = (typeof STATIONS)[number]["id"];

export interface Station {
  state: StationState;
  runs: number;
  durationMs: number;
}

export interface WorkflowView {
  stations: Record<StationId, Station>;
  repairs: number;
  approval: StationState;
}

const text = (value: unknown) => (typeof value === "string" ? value : "");

/** The state of every agent after the given events. Used live and to replay finished tasks. */
export function workflowAt(events: TraceEvent[], taskStatus?: string): WorkflowView {
  const stations = Object.fromEntries(
    STATIONS.map(({ id }) => [id, { state: "pending", runs: 0, durationMs: 0 }]),
  ) as Record<StationId, Station>;
  let repairs = 0;
  let approval: StationState = "pending";

  for (const { type, payload } of events) {
    const node = text(payload.node);
    const station = stations[text(payload.agent) as StationId];
    if (type === "agent_started") {
      if (station) station.state = "running";
      if (node === "debugger") repairs += 1;
      if (node === "approval") approval = "running";
    } else if (type === "agent_finished" && station) {
      const status = text(payload.status);
      station.runs += 1;
      station.durationMs += typeof payload.duration_ms === "number" ? payload.duration_ms : 0;
      station.state = status === "completed" || status === "waiting" ? status : "failed";
      if (node === "approval") approval = station.state;
    }
  }
  // A worker that died leaves its agent "running"; the status of the task is the truth.
  if (taskStatus && taskStatus !== "running") {
    for (const station of Object.values(stations)) {
      if (station.state === "running") station.state = "failed";
    }
  }
  return { stations, repairs, approval };
}
