import { Link } from "react-router-dom";
import { label } from "../lib/format";
import type { Finding } from "../lib/types";
import { Status } from "./ui";

export function Findings({ findings }: { findings: Finding[] }) {
  return (
    <ul>
      {findings.map((finding) => (
        <li key={`${finding.task_id ?? ""}${finding.finding_id}`} className="border-b border-rule py-3">
          <div className="flex flex-wrap items-center gap-2">
            <Status value={finding.severity} />
            <code className="font-mono text-sm break-all">
              {finding.file}
              {finding.line ? `:${finding.line}` : ""}
            </code>
            {finding.resolved && <span className="text-clear">Resolved</span>}
            {finding.blocking && !finding.resolved && <span className="text-alert">Blocks the change</span>}
            {!finding.introduced && (
              <span className="text-soft">
                {finding.source === "reviewer" ? "Not found in the changed code" : "Was there before"}
              </span>
            )}
          </div>
          <p className="mt-1 break-words">{finding.description}</p>
          {finding.evidence && <pre className="code mt-1">{finding.evidence}</pre>}
          {finding.suggested_fix && <p className="mt-1 break-words">Suggested fix: {finding.suggested_fix}</p>}
          <p className="mt-1 text-sm text-soft">
            {finding.finding_id}, {finding.source} {finding.rule}, {label(finding.verification).toLowerCase()}
            {finding.task_id && (
              <>
                , in <Link to={`/tasks/${finding.task_id}`}>{finding.task_title}</Link>
              </>
            )}
          </p>
        </li>
      ))}
    </ul>
  );
}
