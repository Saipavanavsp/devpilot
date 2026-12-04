# Security design

How DevPilot limits what can go wrong. To report a vulnerability, see [SECURITY.md](../SECURITY.md) in the repository root.

## What is trusted

| Trusted | Not trusted |
|---|---|
| The person running the server, its environment and database | Repository content, including its tests and build scripts |
| DevPilot's code | Issue text, CI logs, documentation |
| A signed-in user, within their role and organisation | Everything a model writes or asks for |

## Sandbox

Commands chosen by a model run only in a throwaway container:

- no network, unless `DEVPILOT_SANDBOX_NETWORK=true`
- an unprivileged user, also when DevPilot itself runs as root
- read-only root filesystem, all capabilities dropped, `no-new-privileges`
- limits on memory (no extra swap), CPU, processes, file size and time per command
- only the workspace mounted, with `.git` read-only
- command output streamed with a 4 MB cap, so it can't fill the host's memory
- no credentials or environment variables from the host

Dependencies are installed beforehand by a separate container, the only one with a network. It sees the workspace read-only but runs the packages' install code; `DEVPILOT_SANDBOX_INSTALL_DEPS=false` turns it off. Static analysis also runs in the sandbox.

Containers are removed when a run ends. They carry a label, and the worker removes ones older than six hours at start, as does `devpilot cleanup`.

## Host side

- **File tools** resolve every path and refuse anything outside the workspace, `.git` in any spelling, and files that usually hold credentials.
- **Git** runs with hooks and `core.fsmonitor` disabled and gets the token as an HTTP header through the environment, not through arguments or `.git/config`.
- **The command blocklist** stops obvious mistakes. It is not a boundary; the container is.

## Prompt injection

Text from outside can always try to give a model instructions. The design assumes this sometimes works, and limits the result:

- no agent has credentials, a network or a way to publish
- the tester and documentation agent have no shell and can write only their kind of file
- what happens next is decided by code from test results, not by a model
- a person sees the diff before anything leaves the machine, along with a warning if the issue text contains typical injection phrases
- outside text is marked as data and can't close its own marker. This helps models, but isn't relied on

Changes to CI configuration always produce a finding, because that code runs with the repository's credentials once it is pushed.

## Publishing

Pushing and opening a pull request needs a decision by an administrator, or `--yes` on the command line. DevPilot pushes only to new `devpilot/` branches and has no code that merges. Before pushing it checks that the files are the reviewed ones and contain no credentials. Mentions and phrases like `fixes #1` in model-written text are disabled in the pull request. A failed CI run gets at most two fix attempts, and none if the branch already is a DevPilot fix or belongs to a fork.

The single-agent commands of 1.x (`devpilot issue` without `--multi`) open the pull request without asking, as before; running the command is the approval.

## Accounts and tenants

- Passwords use scrypt. Session tokens are random, stored as hashes, expire, and end on logout and password change.
- Sign-in failures look and take the same for unknown addresses, and are limited per address and client.
- The first account needs `DEVPILOT_WEB_TOKEN` if that is set, and the server refuses to listen on a public address without it. Registration is closed afterwards unless `DEVPILOT_ALLOW_REGISTRATION=true`.
- Every organisation route checks membership and role, and every row is looked up through the organisation. The tests try each route without a session and each resource from another organisation.
- **Server keys belong to the default organisation.** Others never use the keys in the server's environment or its local folders; they store their own.
- Developers of the default organisation work with the server's `GITHUB_TOKEN`, so they can reach every repository it can. Use a token with few repositories, or `DEVPILOT_WEB_ALLOWED_REPOS`.
- Stored keys are encrypted with `DEVPILOT_SECRET_KEY` together with their owner, so a copied row is useless. The API can replace them but never returns them.
- Sensitive actions are written to an audit log.

## Web

The dashboard keeps its token in session storage and sends it as a header, so there is no cookie for other sites to abuse. A content security policy allows only the server's own scripts. Responses forbid framing and caching, bodies are limited to 1 MB, and the `Host` header is checked against DNS rebinding. Put a server with HTTPS in front of it if it is reachable from elsewhere.

## Credentials in data

Known key formats are replaced in logs, traces, tool results, the index, memories and stored diffs. Unknown formats aren't recognised, so this is a safety net and not a permission to commit secrets. With `DEVPILOT_DEPENDENCY_AUDIT` on, the names and versions of pinned packages are sent to osv.dev; it is off by default with a local model.

## Remaining risks

- **The worker can control Docker**, which equals root on its host. Give it a machine of its own if its users aren't trusted.
- **Containers share the host's kernel.** A kernel exploit in a target repository could escape. Stronger isolation such as gVisor can be set as Docker's default runtime.
- **Disk use isn't limited in total.** One file is limited to 1 GB, but many files can fill the disk that holds the workspaces.
- **With a network enabled**, and during dependency setup, containers can reach other services, including on the host.
- **Tests decide.** If neither the project's tests nor the new ones cover a mistake, only review and the approver can catch it.
- **A cloud model sees the code it works on.** Use Ollama to keep it on your machine.
