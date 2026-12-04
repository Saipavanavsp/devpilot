import { useState } from "react";
import { Link } from "react-router-dom";
import { Findings } from "../components/Findings";
import { Empty, Pager, Problem, Status } from "../components/ui";
import { safeUrl } from "../lib/format";
import { useResource, useSession } from "../lib/hooks";
import type { Finding, Paged, TaskDetail } from "../lib/types";

const SEVERITIES = ["critical", "high", "medium", "low"];

export function Reviews() {
  const { org } = useSession();
  const [severity, setSeverity] = useState("");
  const [resolved, setResolved] = useState(false);
  const [offset, setOffset] = useState(0);
  const query = new URLSearchParams({ limit: "20", offset: String(offset) });
  if (severity) query.set("severity", severity);
  if (resolved) query.set("include_resolved", "true");
  const findings = useResource<Paged<Finding>>(`/orgs/${org.id}/findings?${query}`);
  return (
    <div className="space-y-4">
      <h1>Review findings</h1>
      <p className="max-w-2xl text-soft">
        Problems in code the agents wrote. A finding marked confirmed comes from an analysis tool; the others are
        comments by the reviewing model.
      </p>
      <div className="flex flex-wrap items-center gap-4">
        <select
          className="field w-auto"
          aria-label="Severity"
          value={severity}
          onChange={(event) => {
            setSeverity(event.target.value);
            setOffset(0);
          }}
        >
          <option value="">Every severity</option>
          {SEVERITIES.map((value) => (
            <option key={value}>{value}</option>
          ))}
        </select>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={resolved} onChange={(event) => setResolved(event.target.checked)} />
          Show resolved ones
        </label>
      </div>
      <Problem>{findings.error}</Problem>
      {findings.data &&
        (findings.data.items.length ? (
          <div className="strip px-4 pb-4">
            <Findings findings={findings.data.items} />
            <Pager page={findings.data} onChange={setOffset} />
          </div>
        ) : (
          <Empty>No open findings.</Empty>
        ))}
    </div>
  );
}

export function PullRequests() {
  const { org } = useSession();
  const [offset, setOffset] = useState(0);
  const pulls = useResource<Paged<TaskDetail>>(`/orgs/${org.id}/pull-requests?limit=20&offset=${offset}`, 10_000);
  return (
    <div className="space-y-4">
      <h1>Pull requests</h1>
      <Problem>{pulls.error}</Problem>
      {pulls.data?.items.length === 0 && (
        <Empty>Verified changes to GitHub repositories show up here, first for approval.</Empty>
      )}
      {pulls.data && pulls.data.items.length > 0 && (
        <div className="strip overflow-x-auto px-4 pb-3">
          <table className="data">
            <thead>
              <tr>
                <th>Task</th>
                <th>Repository</th>
                <th>Branch</th>
                <th>Commit</th>
                <th>Tests</th>
                <th>Approval</th>
                <th>Pull request</th>
              </tr>
            </thead>
            <tbody>
              {pulls.data.items.map((task) => {
                const approval = task.approvals.findLast((item) => item.kind === "publish");
                const url = safeUrl(task.pr_url);
                return (
                  <tr key={task.id}>
                    <td>
                      <Link to={`/tasks/${task.id}`}>{task.title}</Link>
                    </td>
                    <td>{task.repository}</td>
                    <td className="break-all">{task.branch}</td>
                    <td>
                      <code className="font-mono text-sm">{task.commit_sha?.slice(0, 8) ?? "None yet"}</code>
                    </td>
                    <td>{task.tests_passed === null ? "See task" : task.tests_passed ? "Passed" : "Failed"}</td>
                    <td>{approval ? <Status value={approval.status} /> : "Not asked"}</td>
                    <td>{url ? <a href={url}>#{url.split("/").pop()}</a> : "Not opened"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <Pager page={pulls.data} onChange={setOffset} />
        </div>
      )}
    </div>
  );
}
