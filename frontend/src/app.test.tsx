import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { parseEventBlock, session } from "./lib/api";
import { duration, money, safeUrl } from "./lib/format";
import type { TraceEvent } from "./lib/types";
import { workflowAt } from "./lib/workflow";

let seq = 0;
const event = (type: string, payload: Record<string, unknown>): TraceEvent => ({
  seq: ++seq,
  type,
  agent: (payload.agent as string) ?? null,
  payload,
  created_at: "2026-12-04T10:00:00Z",
});
const run = (agent: string, status = "completed", node = agent) => [
  event("agent_started", { agent, node }),
  event("agent_finished", { agent, node, status, duration_ms: 1000 }),
];

describe("workflowAt", () => {
  it("follows agents through a repair", () => {
    const view = workflowAt([...run("coder"), ...run("debugger"), ...run("coder")], "running");
    expect(view.stations.coder).toEqual({ state: "completed", runs: 2, durationMs: 2000 });
    expect(view.repairs).toBe(1);
    expect(view.stations.documenter.state).toBe("pending");
  });

  it("shows a running agent, unless the task has ended", () => {
    const events = [event("agent_started", { agent: "coder", node: "coder" })];
    expect(workflowAt(events, "running").stations.coder.state).toBe("running");
    expect(workflowAt(events, "failed").stations.coder.state).toBe("failed");
  });

  it("shows the approval gate and ignores unknown agents", () => {
    const view = workflowAt([...run("supervisor", "waiting", "approval"), ...run("stranger")]);
    expect(view.approval).toBe("waiting");
  });
});

describe("helpers", () => {
  it("formats and checks values", () => {
    expect(money(0)).toBe("$0");
    expect(money(0.004)).toBe("<$0.01");
    expect(duration(125_000)).toBe("2m 5s");
    expect(safeUrl("javascript:alert(1)")).toBeNull();
    expect(safeUrl("https://github.com/o/r/pull/1")).toContain("pull/1");
  });

  it("parses server-sent events", () => {
    expect(parseEventBlock('id: 1\nevent: trace\ndata: {"a":1}')).toEqual({ event: "trace", data: '{"a":1}' });
    expect(parseEventBlock(": keep-alive")).toBeNull();
  });
});

const TASK = {
  id: "t1",
  title: "Fix <img src=x onerror=alert(1)>",
  repository: "o/r",
  status: "awaiting_approval",
  stage: "approval",
  provider: "ollama",
  model: "qwen3:8b",
  input_tokens: 100,
  output_tokens: 10,
  cache_tokens: 0,
  cost_usd: 0,
  created_at: "2026-12-04T10:00:00Z",
  started_at: "2026-12-04T10:00:00Z",
  finished_at: null,
  trace_id: "abcdef1234567890",
  description: "Fix it",
  plan: {},
  report: {},
  pr_url: null,
  approvals: [
    {
      id: "a1",
      kind: "publish",
      status: "pending",
      payload: {
        action: { repository: "o/r", branch: "devpilot/x", base: "main", title: "Fix" },
        verification: { reason: "3 passed", attention: ["Existing tests were edited"] },
      },
    },
  ],
};

describe("App", () => {
  let role = "owner";
  const requests: { method: string; url: string; body: unknown }[] = [];
  const answers: Record<string, unknown> = {
    "/auth/setup": { needs_setup: false, setup_token_required: false, registration_open: false },
    "/auth/login": { token: "secret-session" },
    "/orgs/o1/tasks": { items: [TASK], total: 1, limit: 20, offset: 0 },
    "/orgs/o1/tasks/t1": TASK,
    "/orgs/o1/tasks/t1/events": run("coder"),
    "/orgs/o1/tasks/t1/decision": {},
  };

  beforeEach(() => {
    role = "owner";
    requests.length = 0;
    window.location.hash = "#/tasks";
    vi.stubGlobal("fetch", (input: string, init: RequestInit = {}) => {
      const url = input.replace("/api/v1", "").split("?")[0]!;
      const method = init.method ?? "GET";
      requests.push({ method, url, body: init.body ? JSON.parse(init.body as string) : null });
      if (url.endsWith("/stream")) return Promise.resolve(new Response("event: end\ndata: {}\n\n"));
      const answer =
        url === "/auth/me"
          ? { user: { id: "u1", email: "a@b.co", name: "A" }, organisations: [{ id: "o1", name: "Org", role }] }
          : answers[url];
      return Promise.resolve(
        answer === undefined
          ? Response.json({ error: { code: "not_found", message: "Unknown" } }, { status: 404 })
          : Response.json(answer),
      );
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("signs in and keeps the session out of permanent storage", async () => {
    render(<App />);
    await userEvent.type(await screen.findByLabelText("E-mail address"), "a@b.co");
    await userEvent.type(screen.getByLabelText("Password"), "a long password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("heading", { name: "Tasks" })).toBeInTheDocument();
    expect(session.token).toBe("secret-session");
    expect(JSON.stringify(localStorage)).not.toContain("secret-session");
  });

  it("shows task titles as text, not markup", async () => {
    session.token = "x";
    render(<App />);
    expect(await screen.findByText(TASK.title)).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("lets an administrator approve publication", async () => {
    session.token = "x";
    window.location.hash = "#/tasks/t1";
    render(<App />);
    const decision = await screen.findByRole("region", { name: "Decision needed" });
    expect(within(decision).getByText("Existing tests were edited")).toBeInTheDocument();
    await userEvent.click(within(decision).getByRole("button", { name: "Approve" }));

    await waitFor(() =>
      expect(requests).toContainEqual({
        method: "POST",
        url: "/orgs/o1/tasks/t1/decision",
        body: { approved: true, comment: "" },
      }),
    );
  });

  it("doesn't offer decisions to developers", async () => {
    role = "developer";
    session.token = "x";
    window.location.hash = "#/tasks/t1";
    render(<App />);
    expect(await screen.findByText("An administrator has to decide.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });
});
