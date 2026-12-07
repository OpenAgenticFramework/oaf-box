---
title: How it works
nav_order: 2
---

# How it works

> **Design, not built.** This page describes how the code inside a box is designed to work. No code
> exists yet; each part names the phase that builds it. The authorities are the contracts
> [M10](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M10-runner.html),
> [M09](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M09-orchestrator.html)
> and [M05](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M05-tools.html).

## The parts

| Part | Phase | What it will do |
|---|---|---|
| Box agent | 2 | Load the run and broker tokens, call the public API with the run token and the claim's fencing, send run events in order, stop on a stale claim or an expired token. |
| Diagnostic runner and image | 2 | Run a scripted list of actions so the run engine is proven before agents exist; probe the box's isolation from the inside for the runner check. |
| In-box tool library | 3 | Verify and install signed tool packages offline at box start, run pinned tools through their broker routes, reconcile uncertain outcomes. |
| Built-in tools and `oaf-ext` | 3 | The platform's own signed tool package (HTTP, web, RSS, email, Gmail, Calendar, GitHub, files); a tool for third parties to pack and sign extensions. |
| MCP client tool | 3 | Run imported MCP tools against their pinned snapshot, through the broker. |
| Knowledge ingestion | 3 | Parse uploaded files and URL sources inside a box, chunk, embed, and write chunks through the API. |
| Assistant's platform tools | 3 | One public API call per tool, on behalf of the user the assistant is working for. |
| Step executor | 4 | Run the tool, data and output steps of a workflow run and report the results. |
| Code runner, `oaf` helper, workflow image | 4 | Run code nodes in a second container that holds no tokens. |
| GitHub App tools | 6 | Issues, labels, pull requests and reviews. |

It ships as a Python package (`oaf_box`) and container images: a diagnostic image (phase 2), a box image
with the built-in tools installed (phase 3), and one workflow image with two entry points (phase 4).
[oaf-engines](https://openagenticframework.github.io/oaf-engines/) builds its engine images from this
repository's library and built-in package.

Planned source layout: `src/oaf_box/` with `agent/`, `diagnostic/`, `library/`, `builtin/`,
`mcp_client/`, `ingestion/`, `assistant_tools/`, `executor/`, `coderunner/`, `oaf/` (the helper code
nodes import) and `tools/github/`; images under `images/`.

## Main flows

### Box start and the event path (phase 2)

```mermaid
sequenceDiagram
  participant R as oaf-runner (M10)
  participant B as box agent
  participant A as public API (M9, through the relay)
  R->>B: start the box: run token and fencing on tmpfs, API and broker addresses, broker token
  B->>B: load tokens (missing file: exit 78)
  B->>A: getRun (run token, fencing)
  loop work
    B->>A: appendRunEvents {fencing, up to 50 events}
    A-->>B: ids and sequence numbers
  end
  alt API unreachable
    B->>B: buffer, retry with back-off up to 60 s, keep order
  else stale fencing
    B->>B: stop at once, exit 75, send nothing more
  else token expired
    B->>B: exit 77
  end
  R->>B: SIGTERM
  B->>A: flush events within 5 s
  B->>B: exit 0
```

### A tool call that changes something (phases 3 and 4)

The box never decides approval and never writes the ledger itself. It asks M9 first, and follows M9's
answer.

```mermaid
sequenceDiagram
  participant E as engine or step executor
  participant L as tool library
  participant A as M9 (beginOperation / completeOperation)
  participant K as broker /c/route/
  E->>A: beginOperation {step, item, tool pin, fencing, args digest}
  alt proceed
    A-->>E: proceed, with the key M9 derived
    E->>L: execute the call
    L->>K: HTTP to the route (broker token)
    K-->>L: response (the broker added and redacted the secret)
    L-->>E: result, marked untrusted
    E->>A: completeOperation {fencing, outcome}
  else already done
    A-->>E: stored result, the call is not repeated
  else outcome unknown
    E->>L: reconcile: done, not done or unknown
  else needs approval
    A-->>E: the run waits for a person
  end
```

### The workflow box (phase 4)

A workflow box runs two containers. The **executor** (user 10001) holds the tokens. The **code runner**
(user 10002) holds no tokens and, on Docker, has no network. They talk over a Unix socket on a shared
scratch volume that the code runner creates and the executor checks before connecting. Each code node
runs in a fresh subprocess with memory, CPU-time and file-size limits; the executor treats every
message and file from the code runner as untrusted.

## Data it owns

No tables and no schema. Run data exists only for the life of the box, on a scratch disk; anything kept
is saved as an artifact through the files API (M18).

## Security boundaries it will enforce

1. **Two tokens, nothing else.** The run token and fencing in a tmpfs file (mode `0400`), never an
   environment variable; the broker token from the environment. No tenant secret or provider key is in
   the box, except a connection an admin marked "enters the box", which the runner injects and which is
   refused on remote runners.
2. **Masking first.** A masking filter is installed on every log handler before any other code runs;
   no token or secret is ever logged, returned or stored.
3. **Reach only the relay and the broker.** No database, no internal listener, no DNS, no host.
   Outside services only through `/c/<route>/` broker routes.
4. **Listen on nothing**, loopback included.
5. **Verify signatures at every box start.** Packages are verified against the runner-supplied trust
   root and installed offline before any package code runs.
6. **The code container is hostile.** Allowlisted messages only; files opened beneath the scratch
   directory without following links, size-capped.
7. **Non-root, fixed users, read-only root**, no capabilities, `no_new_privs`, default seccomp.
8. **Mark untrusted input.** Results from tools that reach outside content are flagged, and the box
   reports `run.input.marked_untrusted` the first time it reads such content.
9. **The ledger is M9's.** The idempotency key is derived by M9; the box sends only an argument digest
   and never retries an unknown outcome blindly.
10. **Never evaluate expressions**; that is M8's job, in the orchestrator.

## Exact interfaces

- [M10 runner](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M10-runner.html): boxes, the broker and the API relay.
- [M09 orchestrator](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M09-orchestrator.html): run events, the operation ledger, step work.
- [M05 tools](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M05-tools.html): the `ToolRunner` interface.
- [M06 agents](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M06-agents.html), [M15 meta-assistant](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M15-meta-assistant.html), [M18 files](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M18-files.html).
- ADRs: [0002 extension packages](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0002-extension-package-format.html),
  [0004 code node language](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0004-code-node-language.html),
  [0013 durable execution](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0013-durable-execution.html),
  [0016 vault scheme](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0016-vault-scheme.html),
  [0019 credential broker](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0019-credential-broker.html).
