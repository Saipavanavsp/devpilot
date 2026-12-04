import type { TraceEvent } from "./types";

export const DEMO = import.meta.env.MODE === "demo";
const TOKEN_KEY = "devpilot-session";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export const session = {
  get token() {
    return sessionStorage.getItem(TOKEN_KEY);
  },
  set token(value: string | null) {
    if (value) sessionStorage.setItem(TOKEN_KEY, value);
    else sessionStorage.removeItem(TOKEN_KEY);
  },
};

let recording: Promise<Record<string, unknown>> | null = null;

/** The demo answers from a recording of a real server. Nothing it shows was written by hand. */
async function demoRequest(method: string, path: string): Promise<unknown> {
  if (method !== "GET") {
    throw new ApiError(403, "read_only", "This is a read-only recording. Install DevPilot to do this.");
  }
  recording ??= fetch("./demo.json").then((response) => response.json());
  const data = await recording;
  const answer = data[path] ?? data[path.split("?")[0] ?? path];
  if (answer === undefined) {
    throw new ApiError(404, "not_recorded", "This view is not part of the recording.");
  }
  return answer;
}

function headers(body: boolean): HeadersInit {
  const result: Record<string, string> = {};
  if (session.token) result.Authorization = `Bearer ${session.token}`;
  if (body) result["Content-Type"] = "application/json";
  return result;
}

async function failure(response: Response): Promise<ApiError> {
  if (response.status === 401 && session.token) {
    session.token = null;
    window.dispatchEvent(new Event("devpilot-signed-out"));
  }
  try {
    const { error } = (await response.json()) as {
      error: { code: string; message: string; details?: { field: string; message: string }[] };
    };
    const details = error.details?.map((item) => `${item.field}: ${item.message}`).join("; ");
    return new ApiError(response.status, error.code, details || error.message);
  } catch {
    return new ApiError(response.status, "unexpected", `The server answered ${response.status}.`);
  }
}

export async function api<T>(method: string, path: string, body?: unknown): Promise<T> {
  if (DEMO) return (await demoRequest(method, path)) as T;
  const response = await fetch(`/api/v1${path}`, {
    method,
    headers: headers(body !== undefined),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await failure(response);
  if (response.status === 204) return undefined as T;
  const json = response.headers.get("content-type")?.includes("json");
  return (json ? await response.json() : await response.text()) as T;
}

export function parseEventBlock(block: string): { event: string; data: string } | null {
  let event = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event: ")) event = line.slice(7);
    else if (line.startsWith("data: ")) data.push(line.slice(6));
  }
  return data.length ? { event, data: data.join("\n") } : null;
}

interface StreamHandlers {
  onEvent: (event: TraceEvent) => void;
  onStatus: (status: string) => void;
}

/** Follow a task until it ends. Reads with fetch, because EventSource can't send the session. */
export async function followTask(
  path: string,
  after: number,
  handlers: StreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  let last = after;
  while (!signal.aborted) {
    const response = await fetch(`/api/v1${path}/events/stream?after=${last}`, {
      headers: headers(false),
      signal,
    });
    if (!response.ok || !response.body) throw await failure(response);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break; // the server ends long streams; continue after the last event
      buffer += decoder.decode(value, { stream: true });
      let end: number;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const block = parseEventBlock(buffer.slice(0, end));
        buffer = buffer.slice(end + 2);
        if (!block) continue;
        if (block.event === "end") return;
        if (block.event === "status") {
          handlers.onStatus((JSON.parse(block.data) as { status: string }).status);
        } else if (block.event === "trace") {
          const event = JSON.parse(block.data) as TraceEvent;
          last = event.seq;
          handlers.onEvent(event);
        }
      }
    }
  }
}
