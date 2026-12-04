import { useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { TaskStrip } from "../components/TaskStrip";
import { Empty, Field, Pager, Panel, Problem } from "../components/ui";
import { api, DEMO } from "../lib/api";
import { label } from "../lib/format";
import { useAction, useCan, useResource, useSession } from "../lib/hooks";
import type { Paged, Repository, TaskSummary } from "../lib/types";

const FILTERS = ["active", "awaiting_approval", "finished", "unverified", "failed", "rejected", "cancelled"];

export function Tasks() {
  const { org } = useSession();
  const canSubmit = useCan("developer");
  const [params, setParams] = useSearchParams();
  const offset = Number(params.get("offset") ?? 0) || 0;
  const query = new URLSearchParams({ limit: "20", offset: String(offset) });
  for (const name of ["status", "query"]) {
    const value = params.get(name);
    if (value) query.set(name, value);
  }
  const tasks = useResource<Paged<TaskSummary>>(`/orgs/${org.id}/tasks?${query}`, 5_000);

  const change = (name: string, value: string) =>
    setParams((old) => {
      const next = new URLSearchParams(old);
      if (value) next.set(name, value);
      else next.delete(name);
      if (name !== "offset") next.delete("offset");
      return next;
    });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1>Tasks</h1>
        {canSubmit && (
          <Link to="/tasks/new" className="btn btn-main no-underline">
            New task
          </Link>
        )}
      </div>
      <div className="flex flex-wrap gap-3">
        <select
          className="field w-auto"
          aria-label="Status"
          value={params.get("status") ?? ""}
          onChange={(event) => change("status", event.target.value)}
        >
          <option value="">Every status</option>
          {FILTERS.map((value) => (
            <option key={value} value={value}>
              {label(value)}
            </option>
          ))}
        </select>
        {!DEMO && (
          <input
            className="field w-64"
            type="search"
            aria-label="Search in descriptions"
            placeholder="Search in descriptions"
            defaultValue={params.get("query") ?? ""}
            onChange={(event) => change("query", event.target.value)}
          />
        )}
      </div>
      <Problem>{tasks.error}</Problem>
      {tasks.data && tasks.data.items.length === 0 && <Empty>No tasks match.</Empty>}
      {tasks.data && (
        <>
          <ul className="space-y-1.5">
            {tasks.data.items.map((task) => (
              <TaskStrip key={task.id} task={task} />
            ))}
          </ul>
          <Pager page={tasks.data} onChange={(value) => change("offset", String(value))} />
        </>
      )}
    </div>
  );
}

export function NewTask() {
  const { org } = useSession();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const repositories = useResource<Paged<Repository>>(`/orgs/${org.id}/repositories?limit=100`);
  const [repositoryId, setRepositoryId] = useState(params.get("repository") ?? "");
  const [source, setSource] = useState(params.get("ci_run") ? "ci" : "text");
  const usable = repositories.data?.items.filter((item) => item.kind !== "folder") ?? [];
  const github = usable.find((item) => item.id === repositoryId)?.kind === "github";
  const kind = github ? source : "text";

  const submit = useAction(async (form: FormData) => {
    const number = Number(form.get("number")) || undefined;
    const task = await api<TaskSummary>("POST", `/orgs/${org.id}/tasks`, {
      repository_id: repositoryId || undefined,
      description: kind === "text" ? form.get("description") : undefined,
      issue_number: kind === "issue" ? number : undefined,
      ci_run_id: kind === "ci" ? number : undefined,
      open_pr: github ? form.get("open_pr") === "on" : undefined,
    });
    navigate(`/tasks/${task.id}`);
  });

  return (
    <div className="max-w-2xl space-y-4">
      <h1>New task</h1>
      <Panel title="What should change?">
        <form
          className="space-y-4"
          onSubmit={(event: FormEvent<HTMLFormElement>) => {
            event.preventDefault();
            void submit.run(new FormData(event.currentTarget));
          }}
        >
          <Field name="Repository" hint="Without one, the agents start in an empty workspace.">
            <select className="field" value={repositoryId} onChange={(event) => setRepositoryId(event.target.value)}>
              <option value="">No repository</option>
              {usable.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.full_name}
                </option>
              ))}
            </select>
          </Field>
          {github && (
            <Field name="Start from">
              <select className="field" value={source} onChange={(event) => setSource(event.target.value)}>
                <option value="text">A description</option>
                <option value="issue">A GitHub issue</option>
                <option value="ci">A failed GitHub Actions run</option>
              </select>
            </Field>
          )}
          {kind === "text" ? (
            <Field
              name="Description"
              hint="Say what should be true afterwards, with an example input and the result you expect."
            >
              <textarea className="field min-h-40" name="description" required maxLength={20_000} />
            </Field>
          ) : (
            <Field name={kind === "issue" ? "Issue number" : "Run id"}>
              <input
                className="field"
                name="number"
                type="number"
                min={1}
                required
                defaultValue={params.get("ci_run") ?? ""}
              />
            </Field>
          )}
          {github && (
            <label className="flex items-center gap-2">
              <input type="checkbox" name="open_pr" defaultChecked />
              Open a pull request after someone approves the result
            </label>
          )}
          <Problem>{submit.error}</Problem>
          <button className="btn btn-main" disabled={submit.pending}>
            Submit task
          </button>
        </form>
      </Panel>
    </div>
  );
}
