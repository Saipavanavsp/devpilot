import { useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Empty, Field, Pager, Panel, Problem, Status } from "../components/ui";
import { api, DEMO } from "../lib/api";
import { count, dateTime, label, safeUrl } from "../lib/format";
import { useAction, useCan, useResource, useSession } from "../lib/hooks";
import type { CiAnalysis, CiRun, MemoryItem, Paged, Repository, SearchHit } from "../lib/types";

export function Repositories() {
  const { org } = useSession();
  const canAdd = useCan("developer");
  const [offset, setOffset] = useState(0);
  const path = `/orgs/${org.id}/repositories`;
  const repositories = useResource<Paged<Repository>>(`${path}?limit=20&offset=${offset}`, 5_000);
  const [kind, setKind] = useState("github");
  const add = useAction(async (form: HTMLFormElement) => {
    await api("POST", path, { kind, full_name: new FormData(form).get("full_name") });
    form.reset();
    repositories.reload();
  });

  return (
    <div className="space-y-5">
      <h1>Repositories</h1>
      {canAdd && (
        <Panel title="Connect a repository">
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event: FormEvent<HTMLFormElement>) => {
              event.preventDefault();
              void add.run(event.currentTarget);
            }}
          >
            <Field name="From">
              <select className="field" value={kind} onChange={(event) => setKind(event.target.value)}>
                <option value="github">GitHub</option>
                <option value="local">A folder on the server</option>
              </select>
            </Field>
            <Field name={kind === "github" ? "Owner and name" : "Folder name"}>
              <input
                className="field w-72"
                name="full_name"
                required
                placeholder={kind === "github" ? "octocat/hello-world" : "my-project"}
              />
            </Field>
            <button className="btn btn-main" disabled={add.pending}>
              Connect
            </button>
          </form>
          <Problem>{add.error}</Problem>
        </Panel>
      )}
      <Problem>{repositories.error}</Problem>
      {repositories.data?.items.length === 0 && <Empty>No repository is connected yet.</Empty>}
      {repositories.data && repositories.data.items.length > 0 && (
        <div className="strip overflow-x-auto px-4 pb-2">
          <table className="data">
            <thead>
              <tr>
                <th>Repository</th>
                <th>Branch</th>
                <th>Index</th>
                <th>Files</th>
                <th>Excerpts</th>
                <th>Last indexed</th>
              </tr>
            </thead>
            <tbody>
              {repositories.data.items.map((item) => (
                <tr key={item.id}>
                  <td>
                    <Link to={`/repositories/${item.id}`} className="break-all">
                      {item.full_name}
                    </Link>
                  </td>
                  <td>{item.default_branch ?? "None"}</td>
                  <td>
                    <Status value={item.index_status} />
                  </td>
                  <td>{count(item.file_count)}</td>
                  <td>{count(item.chunk_count)}</td>
                  <td>{item.last_indexed_at ? dateTime(item.last_indexed_at) : "Never"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <Pager page={repositories.data} onChange={setOffset} />
        </div>
      )}
    </div>
  );
}

function Search({ base }: { base: string }) {
  const [hits, setHits] = useState<SearchHit[] | null>(null);
  const search = useAction(async (query: string) => {
    setHits(await api<SearchHit[]>("POST", `${base}/search`, { query }));
  });
  return (
    <Panel title="Search the code">
      <form
        className="flex gap-2"
        onSubmit={(event: FormEvent<HTMLFormElement>) => {
          event.preventDefault();
          void search.run(String(new FormData(event.currentTarget).get("query")));
        }}
      >
        <input
          className="field"
          name="query"
          required
          aria-label="Search the code"
          placeholder="Where are prices rounded?"
        />
        <button className="btn" disabled={search.pending}>
          Search
        </button>
      </form>
      <Problem>{search.error}</Problem>
      {hits?.length === 0 && <Empty>No matches. Has the repository been indexed?</Empty>}
      <ul>
        {hits?.map((hit) => (
          <li key={hit.citation} className="mt-3">
            <code className="font-mono text-sm break-all">{hit.citation}</code> {hit.symbol}{" "}
            <span className="text-sm text-soft">found by {hit.matched_by.map((name) => (name === "semantic" ? "vector" : name)).join(" and ")} search</span>
            <pre className="code mt-1 max-h-60">{hit.content}</pre>
          </li>
        ))}
      </ul>
    </Panel>
  );
}

function Memories({ base }: { base: string }) {
  const canDelete = useCan("developer");
  const [offset, setOffset] = useState(0);
  const memories = useResource<Paged<MemoryItem>>(`${base}/memories?limit=10&offset=${offset}`);
  const remove = useAction(async (id: string) => {
    await api("DELETE", `${base}/memories/${id}`);
    memories.reload();
  });
  return (
    <Panel title="Engineering memory">
      <Problem>{memories.error ?? remove.error}</Problem>
      {memories.data?.items.length === 0 && <Empty>Finished tasks leave what they learned here.</Empty>}
      <ul>
        {memories.data?.items.map((memory) => (
          <li key={memory.id} className="border-b border-rule py-2">
            <details>
              <summary className="break-words">
                <strong>{label(memory.kind)}:</strong> {memory.title}{" "}
                {memory.status === "stale" && <Status value="stale" />}
              </summary>
              <p className="wrap mt-1">{memory.content}</p>
              <p className="mt-1 text-sm text-soft">
                {dateTime(memory.updated_at)}
                {memory.evidence.task_id && (
                  <>
                    , learned in <Link to={`/tasks/${memory.evidence.task_id}`}>this task</Link>
                  </>
                )}
              </p>
              {canDelete && (
                <button className="btn btn-danger mt-2" onClick={() => void remove.run(memory.id)}>
                  Forget this
                </button>
              )}
            </details>
          </li>
        ))}
      </ul>
      {memories.data && <Pager page={memories.data} onChange={setOffset} />}
    </Panel>
  );
}

function CiRuns({ repository, base }: { repository: Repository; base: string }) {
  const runs = useResource<CiRun[]>(`${base}/ci-runs`);
  const [selected, setSelected] = useState<{ id: number; analysis: CiAnalysis } | null>(null);
  const explain = useAction(async (id: number) => {
    setSelected({ id, analysis: await api<CiAnalysis>("GET", `${base}/ci-runs/${id}/analysis`) });
  });
  return (
    <Panel title="GitHub Actions">
      <Problem>{runs.error ?? explain.error}</Problem>
      {runs.data?.length === 0 && <Empty>This repository has no workflow runs.</Empty>}
      <ul>
        {runs.data?.map((run) => (
          <li key={run.id} className="border-b border-rule py-2">
            <div className="flex flex-wrap items-center gap-3">
              <Status value={run.conclusion ?? run.status} />
              {safeUrl(run.url) ? <a href={run.url}>{run.name}</a> : run.name}
              <span className="text-soft">
                {run.head_branch}, {dateTime(run.created_at)}
              </span>
              {run.conclusion === "failure" && (
                <button className="btn" disabled={explain.pending} onClick={() => void explain.run(run.id)}>
                  Explain failure
                </button>
              )}
            </div>
            {selected?.id === run.id && (
              <div className="mt-2 space-y-2">
                {selected.analysis.jobs.map((job) => (
                  <div key={job.job}>
                    <p>
                      Job {job.job}, step {job.step}: {job.category} failure
                    </p>
                    <pre className="code wrap max-h-72">{job.errors.join("\n") || job.excerpt}</pre>
                  </div>
                ))}
                {selected.analysis.fix_refusal ?? (
                  <Link to={`/tasks/new?repository=${repository.id}&ci_run=${run.id}`}>Prepare a fix</Link>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </Panel>
  );
}

export function RepositoryView() {
  const { id } = useParams();
  const { org } = useSession();
  const navigate = useNavigate();
  const canIndex = useCan("developer");
  const canDelete = useCan("admin");
  const base = `/orgs/${org.id}/repositories/${id}`;
  const repository = useResource<Repository>(base, 4_000);
  const index = useAction(async () => {
    await api("POST", `${base}/index`, {});
    repository.reload();
  });
  const remove = useAction(async () => {
    if (!window.confirm("Remove this repository with its index and memories?")) return;
    await api("DELETE", base);
    navigate("/repositories");
  });
  const data = repository.data;
  if (!data) return repository.error ? <Problem>{repository.error}</Problem> : <p>Loading…</p>;
  const busy = ["queued", "indexing"].includes(data.index_status);
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="break-all">{data.full_name}</h1>
        <div className="flex gap-2">
          {canIndex && (
            <button className="btn" disabled={index.pending || busy} onClick={() => void index.run()}>
              {busy ? "Indexing" : "Update index"}
            </button>
          )}
          {canDelete && (
            <button className="btn btn-danger" disabled={remove.pending} onClick={() => void remove.run()}>
              Remove
            </button>
          )}
        </div>
      </div>
      <p className="text-soft">
        <Status value={data.index_status} /> {count(data.file_count)} files in {count(data.chunk_count)} excerpts,{" "}
        {data.last_indexed_at ? `indexed ${dateTime(data.last_indexed_at)}` : "never indexed"}
        {data.embedding_model && `, ${data.embedding_model.split("#")[0]}`}
        {Object.keys(data.languages).length > 0 &&
          `, ${Object.entries(data.languages)
            .slice(0, 4)
            .map(([language, files]) => `${files} ${language}`)
            .join(", ")}`}
      </p>
      <Problem>{data.index_error ?? index.error ?? remove.error}</Problem>
      {!DEMO && <Search base={base} />}
      <Memories base={base} />
      {data.kind === "github" && <CiRuns repository={data} base={base} />}
    </div>
  );
}
