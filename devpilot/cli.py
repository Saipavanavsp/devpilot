import argparse
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from devpilot import __version__
from devpilot.config import ConfigError, Settings, load_settings
from devpilot.github_client import GitHubError
from devpilot.pipeline import RunOutcome, run_on_github, run_task
from devpilot.planner import PlanningError
from devpilot.providers import ProviderError
from devpilot.runlog import Event
from devpilot.sandbox import SandboxError


def print_event(event: Event) -> None:
    data: dict[str, Any] = event["data"]
    if event["type"] == "started":
        print(f"Run {data['run_id']} using {data['model']}")
    elif event["type"] == "plan":
        print("\nPlan:")
        for number, step in enumerate(data["plan"], start=1):
            print(f"  {number}. {step}")
        print()
    elif event["type"] == "step":
        _print_step(data)
    elif event["type"] == "agent_started":
        print(f"\n--- {data['agent']}: {data['node']}")
    elif event["type"] == "transition":
        print(f"    {data['source']} -> {data['target']}: {data['reason']}")
    elif event["type"] == "tests":
        print(
            f"    tests ({data['phase']}): {data['passed']} passed, {data['failed']} failed, "
            f"{data['skipped']} skipped"
        )
    elif event["type"] == "review":
        for finding in data["findings"]:
            marker = "BLOCKING " if finding["blocking"] else ""
            print(
                f"    {marker}{finding['severity']} {finding['file']}:{finding['line'] or '?'} "
                f"{finding['description'][:100]} ({finding['source']})"
            )


def _print_step(step: dict[str, Any]) -> None:
    if step["thought"]:
        first_line = step["thought"].splitlines()[0]
        print(f"[{step['step']}] {first_line[:120]}")
    for call in step["tool_calls"]:
        detail = call["input"].get("path") or call["input"].get("command") or ""
        marker = "error" if call["is_error"] else "ok"
        print(f"[{step['step']}]   {call['tool']}({detail}) -> {marker}")


def print_outcome(outcome: RunOutcome) -> None:
    print(f"\nStatus: {outcome.status}")
    print(f"Steps: {outcome.steps}   Estimated cost: ${outcome.cost_usd:.4f}")
    print(f"Tests passing: {outcome.tests_passed}")
    print(f"Log: {outcome.log_path}")
    if outcome.branch:
        print(f"Branch: {outcome.branch}")
    if outcome.pr_url:
        print(f"Pull request: {outcome.pr_url}")
    elif outcome.pr_skipped:
        print(outcome.pr_skipped)
    print(f"\nSummary:\n{outcome.summary}")
    if outcome.status == "awaiting_approval":
        print(f"\nDecide with: devpilot approve {outcome.run_id}   (or --reject)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="devpilot", description="Autonomous coding agents that plan, code, test and review."
    )
    parser.add_argument("--env-file", default=".env", help="Path to the .env file.")
    parser.add_argument("--version", action="version", version=f"devpilot {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help_text)

    def add_mode(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--multi",
            action="store_true",
            help="Use the multi-agent workflow (research, plan, code, test, review, repair).",
        )
        command.add_argument(
            "--yes", action="store_true", help="With --multi, approve publishing in advance."
        )

    run = add("run", "Solve a task in a local directory or a GitHub repo.")
    run.add_argument("task", help="What the agent should do.")
    run.add_argument("--workspace", type=Path, default=Path("."), help="Local directory to edit.")
    run.add_argument("--repo", help="owner/name: clone this repo and open a pull request.")
    run.add_argument("--no-pr", action="store_true", help="With --repo, skip the pull request.")
    add_mode(run)

    issue = add("issue", "Solve a GitHub issue and open a pull request.")
    issue.add_argument("repo", help="owner/name")
    issue.add_argument("number", type=int)
    issue.add_argument("--no-pr", action="store_true", help="Solve it but skip the pull request.")
    add_mode(issue)

    ci = add("ci", "Explain a failed GitHub Actions run, and optionally prepare a fix.")
    ci.add_argument("repo", help="owner/name")
    ci.add_argument("--run", type=int, help="Run id; the newest unresolved failure by default.")
    ci.add_argument("--branch", help="Only look at runs of this branch.")
    ci.add_argument(
        "--fix", action="store_true", help="Work on a fix with the multi-agent workflow."
    )
    ci.add_argument(
        "--yes", action="store_true", help="Approve opening the pull request in advance."
    )

    approve = add("approve", "Approve or reject a multi-agent task that is waiting.")
    approve.add_argument("task_id")
    approve.add_argument("--reject", action="store_true")
    approve.add_argument("--comment", default="")

    retry = add("retry", "Continue a failed multi-agent task from its last checkpoint.")
    retry.add_argument("task_id")

    tasks = add("tasks", "List recent multi-agent tasks.")
    tasks.add_argument("--limit", type=int, default=20)

    index = add("index", "Index a local directory for code search.")
    index.add_argument("path", type=Path, nargs="?", default=Path("."))

    search = add("search", "Search an indexed directory.")
    search.add_argument("query")
    search.add_argument("--path", type=Path, default=Path("."))
    search.add_argument("--limit", type=int, default=5)
    search.add_argument("--mode", choices=["hybrid", "semantic", "keyword"], default="hybrid")

    web = add("web", "Start the web server.")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--no-worker", action="store_true", help="Only serve; run workers separately.")

    worker = add("worker", "Run queued tasks from the database.")
    worker.add_argument("--concurrency", type=int, help="Tasks at once (DEVPILOT_WEB_MAX_JOBS).")

    add("migrate", "Create or upgrade the database schema.")
    cleanup = add("cleanup", "Remove leftover containers and old workspaces.")
    cleanup.add_argument("--days", type=int, default=14, help="Keep workspaces this many days.")
    return parser


def _ask_approval(approval: Any, task: Any) -> tuple[bool, str] | None:
    """Ask on the terminal. Without one, the task keeps waiting for `devpilot approve`."""
    payload = approval.payload
    if approval.kind == "publish":
        action, verification = payload["action"], payload["verification"]
        print(f"\n{task.diff}")
        print(f"Verification: {verification['reason']}")
        for note in [*verification["attention"], *payload["security_warnings"]]:
            print(f"Please check: {note}")
        question = f"Push {action['branch']} and open a pull request on {action['repository']}?"
    else:
        question = "Start coding with this plan?"
    if not sys.stdin.isatty():
        return None
    answer = input(f"\n{question} [y/N] ").strip().lower()
    return (answer in {"y", "yes"}, "")


def _approve_all(_approval: Any, _task: Any) -> tuple[bool, str]:
    return True, "approved in advance with --yes"


def _run_multi(args: argparse.Namespace, settings: Settings) -> RunOutcome:
    from devpilot.runtime.local import LocalRunner

    runner = LocalRunner(settings)
    approver = _approve_all if args.yes else _ask_approval
    if args.command == "run" and not args.repo:
        return runner.run_folder(args.task, args.workspace, [print_event])
    options = {"open_pr": not args.no_pr}
    if args.command == "issue":
        return runner.run_github(
            args.repo, [print_event], approver, issue_number=args.number, options=options
        )
    return runner.run_github(args.repo, [print_event], approver, text=args.task, options=options)


def _ci(args: argparse.Namespace, settings: Settings) -> int:
    from devpilot.ci import analyse_run, fix_refusal, latest_failure
    from devpilot.github_client import GitHubClient
    from devpilot.runtime.local import LocalRunner

    github = GitHubClient(settings.require_github_token())
    run_id = args.run
    if run_id is None:
        run = latest_failure(github, args.repo, args.branch)
        if run is None:
            print("No unresolved failure among the recent runs.")
            return 0
        run_id = run.id
    failure = analyse_run(github, args.repo, run_id)
    print(f"{failure.run.name} failed on {failure.run.head_branch}: {failure.run.url}")
    for job in failure.jobs:
        print(f"\nJob {job.job}, step {job.step} ({job.category})\n  {job.command}")
        for error in job.errors:
            print(f"  {error}")
        if job.files:
            print(f"  Files: {', '.join(job.files)}")
    if not args.fix:
        return 0
    if refusal := fix_refusal(failure.run):
        raise GitHubError(refusal)
    outcome = LocalRunner(settings).run_github(
        args.repo,
        [print_event],
        _approve_all if args.yes else _ask_approval,
        text=f"Fix CI run {run_id}",
        options={"ci_run_id": run_id},
    )
    print_outcome(outcome)
    return 0 if outcome.status == "finished" else 1


def _continue_task(args: argparse.Namespace, settings: Settings) -> int:
    from devpilot.runtime.local import LocalRunner

    runner = LocalRunner(settings)
    if args.command == "approve":
        runner.tasks.decide(args.task_id, approved=not args.reject, comment=args.comment)
    else:
        runner.tasks.retry(args.task_id)
    outcome = runner.drive(args.task_id, [print_event], _ask_approval)
    print_outcome(outcome)
    return 0 if outcome.status in {"finished", "rejected"} else 1


def _list_tasks(args: argparse.Namespace, settings: Settings) -> int:
    from sqlalchemy import select

    from devpilot.db.models import Task
    from devpilot.runtime.local import open_database

    with open_database(settings).session() as session:
        rows = session.scalars(select(Task).order_by(Task.created_at.desc()).limit(args.limit))
        for task in rows:
            print(f"{task.id}  {task.status:<18} ${task.cost_usd:<8.4f} {task.title[:70]}")
    return 0


def _index_or_search(args: argparse.Namespace, settings: Settings) -> int:
    from devpilot.rag.embeddings import make_embedder
    from devpilot.rag.index import RepositoryIndexer
    from devpilot.rag.retrieval import Retriever
    from devpilot.runtime.local import open_database
    from devpilot.runtime.tasks import local_repository

    root: Path = args.path
    if not root.is_dir():
        raise ConfigError(f"{root} is not a directory.")
    database = open_database(settings)
    embedder = make_embedder(settings)
    _, repository_id = local_repository(database, root)
    skip = frozenset({settings.runs_dir.resolve(), settings.workspace_dir.resolve()})
    started = time.perf_counter()
    report = RepositoryIndexer(database, embedder).index(repository_id, root.resolve(), skip=skip)
    if args.command == "index":
        print(
            f"{report.files} files, {report.chunks} chunks ({report.added} added, "
            f"{report.updated} updated, {report.removed} removed, {report.unchanged} unchanged) "
            f"in {time.perf_counter() - started:.1f}s with {embedder.name}"
        )
        return 0
    hits = Retriever(database, embedder, repository_id).search(
        args.query, limit=args.limit, mode=args.mode
    )
    for hit in hits:
        print(f"{hit.citation}  {hit.symbol or hit.kind}  ({', '.join(hit.matched_by)})")
        print("\n".join(f"    {line}" for line in hit.content.splitlines()[:4]) + "\n")
    return 0


def _cleanup(args: argparse.Namespace, settings: Settings) -> int:
    from sqlalchemy import select

    from devpilot.db.models import Task, utcnow
    from devpilot.runtime.engine import FINAL_STATUSES
    from devpilot.runtime.local import open_database
    from devpilot.runtime.workspaces import remove_tree
    from devpilot.sandbox import remove_stale_containers

    print(f"Removed {remove_stale_containers()} leftover container(s).")
    root = settings.workspace_dir.resolve()
    with open_database(settings).session() as session:
        old = list(
            session.scalars(
                select(Task.id).where(
                    Task.status.in_(FINAL_STATUSES),
                    Task.finished_at < utcnow() - timedelta(days=args.days),
                )
            )
        )
    # Only folders named after a task are touched, so a user's own folder never is.
    removed = 0
    for task_id in old:
        if (root / task_id).is_dir():
            remove_tree(root / task_id)
            removed += 1
    print(f"Removed {removed} workspace(s) older than {args.days} days.")
    return 0


def _worker(args: argparse.Namespace, settings: Settings) -> int:
    from devpilot.runtime.engine import TaskEngine
    from devpilot.runtime.local import open_database
    from devpilot.runtime.tasks import TaskService
    from devpilot.runtime.worker import Worker, make_notifier

    database = open_database(settings)
    worker = Worker(
        TaskEngine(settings, database),
        TaskService(database, settings),
        make_notifier(settings),
        args.concurrency or settings.web_max_jobs,
    )
    worker.install_signal_handlers()
    worker.run_forever()
    return 0


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    from devpilot.observability import configure_logging

    command = args.command
    if command in {"web", "worker"}:
        configure_logging(settings.log_json)
    if command == "web":
        from devpilot.web.app import serve

        serve(settings, host=args.host, port=args.port, run_worker=not args.no_worker)
        return 0
    if command == "worker":
        return _worker(args, settings)
    if command == "migrate":
        from devpilot.runtime.local import open_database

        open_database(settings)
        print("The database schema is up to date.")
        return 0
    if command == "ci":
        return _ci(args, settings)
    if command in {"approve", "retry"}:
        return _continue_task(args, settings)
    if command == "tasks":
        return _list_tasks(args, settings)
    if command in {"index", "search"}:
        return _index_or_search(args, settings)
    if command == "cleanup":
        return _cleanup(args, settings)

    if args.multi:
        outcome = _run_multi(args, settings)
    elif command == "issue":
        outcome = run_on_github(
            args.repo,
            settings,
            issue_number=args.number,
            open_pr=not args.no_pr,
            listeners=[print_event],
        )
    elif args.repo:
        outcome = run_on_github(
            args.repo, settings, task=args.task, open_pr=not args.no_pr, listeners=[print_event]
        )
    else:
        outcome = run_task(args.task, args.workspace, settings, listeners=[print_event])
    print_outcome(outcome)
    return 0 if outcome.status == "finished" else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Model output can contain any character; a Windows console can't print all of them.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace", line_buffering=True)
    from devpilot.runtime.tasks import TaskError

    try:
        return _dispatch(args, load_settings(args.env_file))
    except (
        ConfigError, GitHubError, SandboxError, PlanningError, ProviderError, TaskError,
    ) as exc:  # fmt: skip
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
