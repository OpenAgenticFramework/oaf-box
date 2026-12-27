# oaf-box — specification

> Section numbers below ("6.10", "8.2") refer to the platform design. The design is
> summarised in the [architecture documents](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md):
> one contract per module, plus the ADRs that decided each shape.


This repository's slice of the OpenAgenticFramework design. The glue repository is the source of truth;
this file points into it and says which parts bind code here. Where this file and a contract disagree,
**the contract wins** — say so on the issue. Every link goes to the glue repository's `main`.

## 1. Purpose and scope

`oaf-box` is **what runs inside a box**: the untrusted, per-run container that M10 (`oaf-runner`) starts
on one machine or a remote runner. It holds:

| Part | Module | First phase | What it does |
|---|---|---|---|
| Box agent | M10 owns it, code here (phase 2 Gaps G43) | 2 | Loads the run and broker tokens, talks to the public API with the run token and the claim's fencing, sends run events in order, stops on a stale claim or an expired token |
| Diagnostic runner and image | M9's diagnostic task, M10's runner check | 2 | Runs a scripted list of actions so the run engine is proven before agents exist; probes isolation from inside a box |
| In-box tool library (`ToolRunner`) | M5 | 3 | Verifies and installs signed tool packages offline at box start, executes pinned tools through their broker routes, reconciles |
| Built-in tools and `oaf-ext` CLI | M5 | 3 | The platform's own signed tool package; pack and sign for third-party publishers |
| MCP client tool | M5 | 3 | Executes imported MCP tools against their pinned snapshot, through the broker |
| Knowledge ingestion | M6 (system run) | 3 | Parses uploaded files and URL sources **in a box**, chunks, embeds, writes chunks through the API |
| The assistant's platform tools | M15 | 3 | One public call per tool, under the assistant run's on-behalf-of credential |
| Step executor | M9 | 4 | Runs tool, data and output nodes of a workflow run and reports results |
| Code runner, `oaf` helper, workflow image | M9 (ADR 0004) | 4 | Runs code nodes in a second, token-less container |
| GitHub App tools | M5 | 6 | Issues, labels, pull requests and reviews with reconcile by marker |

**It ships as** a Python package (`oaf_box`) and images on the private GHCR:
`ghcr.io/openagenticframework/oaf-box-diagnostic` (phase 2), the box image with the built-in tools
pre-installed (phase 3), and the one **workflow image** with two entry points (phase 4). `oaf-engines`
builds its engine images from this repository's library and built-in package (P3-5).

**It must not:**

- evaluate expressions (M8 alone, in the orchestrator; ADR 0003);
- decide approval, choose an idempotency key, or write a ledger row itself (M9's `beginOperation` is the
  one gate; the library is a thin client of it — M05 section 2);
- hold any secret beyond the run token and the broker token (M10 injects the rare "enters the box"
  connection; only M10 injects — design 8.2);
- reach anything but the API relay and the broker (no database, no internal listener, no DNS, no host);
- listen on any port, loopback included (ADR 0004 point 3);
- read or write another module's tables, or reach object storage directly (files go through M18's API;
  ADR 0006);
- implement an engine (that is `oaf-engines`), the broker or box backends (`oaf-runner`), or the run
  engine and ledger (`oaf-orchestrator`).

## 2. Modules and design sections

| Topic | Design | Contract | ADRs |
|---|---|---|---|
| Boxes, runs, the box agent | [6.10](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M10](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M10-runner.md#boxes), [M09](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md) | [0019](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0019-credential-broker.md), [0013](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0013-durable-execution.md), [0015](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0015-queue-and-event-transport.md) |
| Tools in the box | [6.5](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M05 section 2](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M05-tools.md#2-internal-interface) | [0002](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0002-extension-package-format.md), [0018](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0018-bundle-manifest-and-signing.md) |
| Knowledge ingestion | [6.6](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M06](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M06-agents.md) | [0005](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0005-knowledge-retrieval.md) |
| Assistant tools | [6.7](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M15 *Platform-provided tools*](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M15-meta-assistant.md#platform-provided-tools) | — |
| Step executor, code node | [6.8](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M09 section 9](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md#9-workflow-interpreter-and-step-executor--phase-4--finished-at-phase-start) | [0004](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0004-code-node-language.md), [0003](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0003-expression-language.md) |
| Secrets | [6.3](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M03](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M03-vault.md) | [0016](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0016-vault-scheme.md) (masking, point 9) |
| Remote runners | [6.10](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md) | [M10 remote runners](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M10-runner.md#remote-runners-administration) | [0017](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0017-remote-runner-protocol.md), [0022](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0022-remote-runner-packaging.md) |

Architecture section 1 (which repository runs which module):
[docs/architecture/README.md](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md).

## 3. Where this repository sits

```mermaid
flowchart LR
  subgraph host["Runner host (compose or a remote runner)"]
    subgraph net["One internal network per run, no host address"]
      subgraph box["Box (this repository)"]
        agent["box agent<br/>(run token on tmpfs)"]
        lib["tool library<br/>+ built-in tools"]
        exec["step executor<br/>(phase 4)"]
      end
      code["code container<br/>(phase 4, no tokens,<br/>--network none on Docker)"]
      broker["oaf-runner broker<br/>/c/route/ and API relay :8081"]
    end
  end
  api["oaf-api / oaf-orchestrator<br/>public API (M12 gateway)"]
  up["outside services<br/>(provider, Gmail, GitHub, ...)"]
  m18["M18 files<br/>(through the API)"]

  agent -- "run token + fencing<br/>OAF_API_URL" --> broker
  broker -- "relay /v1/... only,<br/>no credential added" --> api
  lib -- "broker token<br/>OAF_ROUTE_NAME" --> broker
  broker -- "injects the secret" --> up
  exec --- lib
  exec -- "Unix socket on the<br/>shared scratch volume" --- code
  api --- m18
```

The box reaches **only** the broker container on its own network: `/c/<route>/` for outside services
(with the broker token) and the **API relay** on `:8081` for `/v1/…` (with the run token; the relay adds
no credential and refuses the broker token — phase 2 Gaps G4).

### Box start and the event path (phase 2, P2-1b)

```mermaid
sequenceDiagram
  participant R as oaf-runner (M10)
  participant B as box agent
  participant A as public API (M9 via relay)
  R->>B: start box: /run/oaf/run_token (tmpfs, 0400), /run/oaf/fencing,<br/>OAF_API_URL, OAF_BROKER_URL, OAF_BROKER_TOKEN
  B->>B: BoxTokens.load() (missing file: exit 78)
  B->>A: getRun (run token, fencing)
  loop work
    B->>A: appendRunEvents {fencing, events ≤ 50}
    A-->>B: {items:[{id,seq}]}
  end
  alt API unreachable
    B->>B: buffer, retry with back-off up to 60 s, keep order
  else run_operation.stale_fencing
    B->>B: stop at once, exit 75, send nothing more
  else auth.unauthenticated (token expired)
    B->>B: exit 77, oaf-box run token expired
  end
  R->>B: SIGTERM
  B->>A: flush events within 5 s
  B->>B: exit 0
```

### A write/act tool call (phases 3–4)

The library and the executor never decide approval; they follow M9's ledger decision
([M09 *Operation ledger*](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md#operation-ledger)).

```mermaid
sequenceDiagram
  participant E as engine or step executor
  participant L as BoxToolRunner
  participant A as M9 (beginOperation / completeOperation)
  participant K as broker /c/route/
  E->>A: beginOperation {step_id, item_index, tool pin, fencing, args_digest}
  alt proceed
    A-->>E: proceed (key derived by M9)
    E->>L: execute(call with idempotency key)
    L->>K: HTTP to the route base URL (broker token)
    K-->>L: response (secret injected and redacted by the broker)
    L-->>E: ToolResult(output | error, untrusted)
    E->>A: completeOperation {fencing, outcome}
  else return_result
    A-->>E: stored result (call not repeated)
  else reconcile
    E->>L: reconcile(call) → done | not_done | unknown
  else await_approval
    A-->>E: run waits (M9 created the pending action)
  else rejected
    A-->>E: tool error back to the agent
  end
```

### The workflow box (phase 4, P4-4b and P4-4c)

```mermaid
sequenceDiagram
  participant X as executor (UID 10001, tokens)
  participant S as scratch volume
  participant C as code runner (UID 10002, no tokens)
  participant A as M9 step work
  C->>S: create /scratch/run/code.sock
  X->>S: check: socket, owned by 10002, not a symlink
  X->>C: connect as client
  loop each step
    X->>A: getStepWork(fencing)
    A-->>X: StepAssignment (node, resolved settings, items, code, tool pin, its routes) or 204
    alt code node
      X->>C: run(code, items, mode, timeout_s)
      C->>C: fresh subprocess: RLIMIT_AS 512 MiB, RLIMIT_CPU=timeout, RLIMIT_FSIZE 100 MiB
      C-->>X: read_file / write_file (allowlist, size caps) then result or error
    else tool, data or output node
      X->>X: prepare the pin's package (first use), keep only this step's routes
      X->>X: run through the tool library (write_act via the ledger)
    end
    X->>A: reportStepResult(fencing, items or ItemsRef over the threshold)
  end
```

### State machines this repository owns

The box agent's process states and exit codes (P2-1b):

```mermaid
stateDiagram-v2
  [*] --> Loading
  Loading --> Exited78: run token file missing or unreadable
  Loading --> Running
  Running --> Running: events sent in order (≤ 50 per call)
  Running --> Buffering: API unreachable
  Buffering --> Running: API back (retry ≤ 60 s back-off)
  Running --> Exited75: run_operation.stale_fencing
  Running --> Exited77: auth.unauthenticated (token expired)
  Running --> Draining: SIGTERM
  Draining --> Exited0: events flushed within 5 s
  Exited0 --> [*]
  Exited75 --> [*]
  Exited77 --> [*]
  Exited78 --> [*]
```

The diagnostic runner resumes after the last action it reported done (`run.progress.reported` with
`message = "diag:<n>:done"`), so a box restarted on a new claim continues where the last one stopped.
The executor loop exits on 204 with no pending work, when a `write_act` call answers `await_approval` (the run waits for a person and the step comes back at the next claim as a new attempt), or at once on `run_operation.stale_fencing`. A `getStepWork` whose answer was lost is asked again with the same `Idempotency-Key`; a repeat `reportStepResult` that M9 already advanced (`run.step_not_found`) is that report.

## 4. Interfaces

### Produces

| Thing | Shape | Contract / source |
|---|---|---|
| `BoxTokens.load() -> BoxTokens` | run token from `/run/oaf/run_token`, fencing from `/run/oaf/fencing`, `OAF_API_URL`, `OAF_BROKER_URL`, `OAF_BROKER_TOKEN`; exit 78 with `oaf-box: run token unavailable` | phase 2 plan Task 1b; Gaps G4 |
| `BoxClient`, `EventSender` | the public API with run token and fencing on every box call; ≤ 50 events per call, in order | M09 [section 3](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md#3-public-api) |
| `run_box(entry) -> int` | SIGTERM: flush within 5 s, exit 0 | phase 2 Task 1b |
| Diagnostic script runner | actions `emit_log`, `emit_progress`, `emit_output`, `sleep` (≤ 300 s), `wait_for_approval`, `side_effect` (`diag.effect.keyed` / `.reconcile` / `.plain`, then `time_out_after_call` / `crash_after_call`), `brokered_call`, `llm_call`, `save_artifact`, `start_child`, `probe_isolation`, `crash`, `hang`, `fail`, `succeed` | phase 2 Gaps G3 |
| `probe_isolation(targets) -> list[RunnerProblem]` | TCP to the database, internal listeners, host gateway, a sibling box; `GET` through the broker; `box_privileged` when any capability or `/` writable | phase 2 Gaps G21 (problem codes) |
| `BoxToolRunner(ToolRunner)` | `prepare_box(mounts, trust)`, `execute(call) -> ToolResult`, `reconcile(call) -> ReconcileOutcome` | [M05 section 2](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M05-tools.md#2-internal-interface) |
| `masking.install()` | kernel `MaskingFilter` on every handler, remembers broker token, run token and minted values | ADR 0016 point 9 |
| Package `oaf/builtin@<platform version>` | HTTP, web, RSS, email (IMAP/SMTP), Gmail, Calendar and GitHub issue tools, `files.save_artifact`, `memory.read` and `memory.save`, Google search through SerpApi and YouTube transcripts through yt2txt (P3-1c, oaf-box#3; see *The built-in package*) | ADR 0002 rule 9 |
| `oaf-ext pack`, `sign`, `root-init` | extension packaging for third-party publishers (`src/oaf_box/ext_cli.py`, oaf-box#3): `root-init` makes a publisher root and a certified key locally and prints the root fingerprint the operator pins; `pack` writes a reproducible `.oafx` and prints its identity; `sign` writes `<key id>.sig` and `.cert` beside it. Never the platform root | ADR 0002, 0018; phase 3 Gaps 5 |
| MCP client executor | `oaf_box.mcp_client.McpToolExecutor`, used through `BoxToolRunner(mcp_tools=...)` (P3-2c, oaf-box#4): `tools/call` only to the server's route `mcps_<id>` (`OAF_ROUTE_MCPS_<ID>`) with the broker token as the only credential; input and output validated against the pinned snapshot's schemas, never fetching a `$ref`; the idempotency key in `_meta["oaf/idempotency_key"]` only when the pin accepts one; every result `untrusted`, bounded, and error messages fixed text | ADR 0002 rule 10 |
| OpenAPI executor | `oaf_box.openapi_client.OpenApiToolExecutor`, used through `BoxToolRunner(openapi_tools=...)` (M05 B5, OpenAgenticFramework#598): the request built from the pinned `http_call` only (declared path, query and header parameters, a JSON body only when the operation takes one); sent on `<connection id>.<opi id>` for a tool with a connection, `free.<server_host>` without, the broker token the only credential; a path value is one segment, `.`, `..` and any value containing `..` refused on every route, and on an import route held to the broker `{id}` set; no redirect followed, body cut at 1 MiB and flagged `truncated`, 60 s per call; any status is a result, only a broker refusal or no answer an error; a write with no answer raises `TimeoutError` (unknown outcome); every result `untrusted` | M05 B5 |
| `python -m oaf_box.ingestion.task` | the `knowledge_ingestion` system task | M06; ADR 0005 |
| Package `oaf/assistant@<platform version>` | the phase 3 tools of M15, one public operation each | [M15](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M15-meta-assistant.md#platform-provided-tools) |
| `ExecutorLoop(client, runner).run()`, `run_workflow(client)` (the box agent runs it for a run of kind `workflow` or `quick_agent`) | tool, data (`data.set`, `data.map`, `data.filter`, `data.sort`, `data.aggregate`) and output (`output.webhook`, `output.write_file`, `output.artifact`, `output.message`) nodes over M9's resolved settings only (no expression library in the box); every `write_act` call through `beginOperation` with the `args_digest` of the resolved input, a tool of unknown effect treated as `write_act`; once an entry is `outcome_unknown` the box never makes that effect again for that item, whatever M9 answers next, and only a reconcile's result settles it (not found fails the item); `output.write_file` and `output.artifact` written through the ledger too (pin: the node kind, no package), so a re-claim never stores a second file; per-item failures as `item_errors` with codes only (never a tool's message); ports over `item_reference_threshold_bytes` uploaded as JSON Lines and reported as `ItemsRef`; stored inputs read through `createDownloadLink`, bounded by the size the reference names; one bound (`MAX_REFERENCE_BYTES`, 200 MiB) for lists read and written, a port over it is `step.output_too_large`; a step is given only its own pin's package (`StepLibrary`: verified and installed on first use, once per box, a refusal remembered and reported as `step.tool_error` with the library's code) and only its own `StepAssignment.routes`, each of which must be a route of the step's own `connection_id`, on this box's own broker under the route's own name, or the step fails `broker.destination_not_bound` before anything runs (oaf-box#96); events `run.tool_call.*`, `run.input.marked_untrusted` (a call of a tool with a connection or hosts, or of a step with a route), `run.output.produced` (`output.artifact`), an event over 64 KiB sent with its data fields replaced by `{"omitted": "too_large"}` | [M09 section 9](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md#9-workflow-interpreter-and-step-executor--phase-4--finished-at-phase-start) |
| `oaf-coderunner`, `oaf-executor`, the `oaf` helper (P4-4c) | the code runner (UID 10002) creates `/scratch/run/code.sock` (listening before it appears at that path); the executor (UID 10001) connects after checking no component is a symlink and the socket is the code user's, then checks the peer with `SO_PEERCRED`. Frames: 4-byte length + JSON, at most `MAX_FRAME_BYTES` from the code side. The executor accepts exactly `read_file` `{file_ref, max_bytes}`, `write_file` `{name, content_type, path}`, `result` `{value, log}` and `error` `{kind, traceback, log}`, plus `exception_type` on a `code_error` the code raised (oaf-kernel#52: the name of the exception's class, at most 128 characters matching `^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$`, never the message or traceback; only a built-in class, bare like `KeyError`, or one of a few standard-library modules', module-qualified like `json.decoder.JSONDecodeError`; a class the code defines is named by its first such base, because code can give a class any name, a secret included; the executor holds the same list and drops a name not on it; passed on as the `step.code_error`'s `details.exception_type`); anything else, an extra field, an invalid `exception_type` or an unknown error kind closes the connection and fails the invocation. `write_file` paths are read with `open_beneath` (relative, `O_NOFOLLOW` per component, regular file, one link, at most 100 MiB). Each invocation is a fresh `python -I` subprocess with an empty environment, its own session, a private temp directory removed afterwards, `RLIMIT_AS` 512 MiB, `RLIMIT_CPU` the timeout, `RLIMIT_FSIZE` 100 MiB; past `timeout_s` its session is killed (`step.timeout`, naming the limit); a refused process or thread is `step.process_limit`; a result over 10 MB is `step.output_too_large`; `print` and the traceback go to `run.log.appended`. `oaf.read_file(ref) -> bytes`, `oaf.write_file(name, data, content_type) -> dict` (the `FileRef`, by alias) | ADR 0004 points 1–6; P4S-20 |
| GitHub App tools | `github.issue.get`, `github.issue.comment.create`, `github.issue.labels.add` / `.remove`, `github.pull_request.create`, `github.pull_request.review.create` | phase 6 plan Task 1e |
| Images | `oaf-box-diagnostic`; the box image with the built-ins (`images/box/Dockerfile`); the workflow image — non-root, read-only root, pushed by digest | ADR 0021 |
| Run events | box-reportable types only: `run.engine.*` (engines), `run.log.appended`, `run.output.produced`, `run.tool_call.started` / `.completed`, `run.progress.reported`, `run.input.marked_untrusted`, `run.limit.reached`, `run.input.accepted`; the executor also reports `run.step.*` through step results | [M09 section 4](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/contracts/M09-orchestrator.md#4-events) |

### Built in slice 2 (oaf-box#15)

Slice 2 ([plan](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md),
S16) builds a subset of the tool library ahead of phase 3, as the package `oaf_box.tools`. Its whole
public API is what `oaf_box.tools` exports; `oaf-engines`' minimal engine (oaf-engines#15) is its
first user.

| Thing | Shape |
|---|---|
| `BuiltinToolRunner(checkout="/w/repo", git=GitBinding \| None, broker_token=SecretStr \| None)` | `execute(call) -> ToolResult` only (the kernel's `ToolRunner`); `descriptors`. No `prepare_box`, no `reconcile`: those stay with P3-1b |
| `GitBinding(repository, base_ref, branch, api_base_url, author_name, author_email)` | `GitBinding.from_run_spec(checkout, routes)` reads it from an `EngineRunSpec` |
| `BUILTIN_TOOLS` | the four descriptors, from `src/oaf_box/tools/builtin_tools.json`, the one source of their schemas; `oaf-api`'s static catalogue (S12) ships the same file |
| `files.list`, `files.read`, `files.write` | confined to the checkout: absolute paths, `..`, symbolic links leading out and anything under `.git` are `tool.path_outside_workspace`; caps `MAX_READ_BYTES` (256 KiB), `MAX_WRITE_BYTES` (1 MiB), `MAX_LIST_ENTRIES` (1000) |
| `git.open_pull_request(title, body)` | M05's five steps: find an open pull request by head; commit only a dirty tree; `git.nothing_to_commit`; push only when the remote lacks the head, never forced; create. Through the `github_api` and `github_git` box routes with the broker token only; no credential in any git config |

`files.list`, `files.read` and `git.open_pull_request` results are always `untrusted`; `files.write`
results are not. Failures are returned, never raised; an exception inside a tool is
`platform.internal` with a fixed message.

### Added in slices 3 and 4 (oaf-box#18)

Slice 4 ([plan](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/README.md)
section 2.5, S35; M05 *Slices 3 and 4 additions*) adds the reviewer's two tools to the same library,
in `src/oaf_box/tools/github.py`. `builtin_tools.json` holds six descriptors; `oaf-api`'s copy (S32)
must equal it byte for byte.

| Thing | Shape |
|---|---|
| `GitBinding(..., run_id=None)` | the run's full `run_…` id, the review tool's marker; when given, `branch` must be `run_branch(run_id)`. `from_run_spec(checkout, routes, run_id=...)` |
| `github.get_pull_request_files(number)` | `GET …/pulls/{number}/files`, `per_page=100`, at most 10 pages. Each patch cut at 64 KiB on a character boundary; entries kept in order while the result, as `json.dumps` writes it by default and with only the reasons it carries, stays at or under 512 KiB. `patch` null and `patch_missing` true when GitHub gives no patch. `truncated_reasons`: `patch_cut`, `result_cut`, `page_limit` (the tenth page came back full) |
| `github.post_pull_request_review(number, verdict, body)` | posts event `COMMENT` only, body `Verdict: <verdict>`, blank line, `body`, blank line, `<!-- oaf-run:<run_id> -->`. A body containing `<!-- oaf-run:` is `tool.input_invalid`. Reconciles first: `GET /user`, every page of reviews (a full tenth page is `github.review_failed`); exactly one review by its own login whose final line is the marker is returned with the verdict parsed from its body; two or more, or an unparsable verdict line, is `github.review_failed`. A new review's verdict is read back from the body GitHub returns; one that differs is `github.review_failed`. Reconcile and post hold a process-wide lock per run and pull request. Not offered (`tool.not_found`) without `run_id` |

Both go through the `github_api` box route with the broker token only, and their results are always
`untrusted`. Their error messages, and `git.open_pull_request`'s API errors, are fixed per code: no GitHub response text, only a broker code the kernel catalogues.

### The in-box tool library (P3-1b, oaf-box#2)

`oaf_box.library` is M05's whole `ToolRunner`. Its public API is what `oaf_box.library` exports (the
module docstring lists it, with how to write a package tool). `BoxToolRunner` runs package tools
and, until the built-ins ship as the signed `oaf/builtin` package (P3-1c), delegates built-in tool
ids to a `BuiltinToolRunner`.

| Thing | Shape |
|---|---|
| Package mount | `/oaf/packages/<64 hex of the identity>/` holds `package.oafx`, one or more `*.sig` envelopes and the publisher certificates `*.cert`; the hex, not `sha256:<hex>`, so the name holds no `:` |
| Trust root | `/oaf/trust/trust.json`, a kernel `TrustRoot` as JSON; `read_trust_root()`; missing or invalid is `trust.root_not_found` |
| `prepare_box(mounts, trust)` | every mount verified before any is installed: `safe_extract`, `verify_package` against the passed trust root, identity, name and version equal to the pin (`package.digest_mismatch`), runtime `python`, Python tag, ABI tag and architecture against the image (`tool.abi_mismatch`); then per package `uv venv` and `uv pip install --offline --no-index --find-links <tree>/wheels` with every proxy at a closed port and no inherited environment; the `oaf.tools` entry points, read from installed metadata, must equal the manifest's tool names (`tool.manifest_mismatch`; a wheelhouse that does not install offline is the same code). Every start builds a fresh venv (never one found on disk: in a box anything a tool can reach is writable by tools of the same user) and takes every write bit off it. A refusal registers nothing |
| `execute(call)` | input and output validated against the pinned schema; the tool runs as the `oaf.tools` entry point in its venv, in a child process `python -I`, called `tool(input, **kwargs)`, `kwargs` holding `oaf_idempotency_key` only when the tool accepts one; its environment holds only the routes both bound to it and declared by its descriptor (none without a connection kind or hosts; only the kind's templates for a kernel-shipped kind) as `OAF_ROUTE_<NAME>`, and `OAF_BROKER_TOKEN` when it has one; every secret handed to it is scrubbed from what it returns; it runs in its own process group, killed when the call ends; an exception with `oaf_error_code` is that error, anything else `platform.internal` without its text; an answer over 8 MiB is `platform.internal`; past `timeout_s` the child is killed and `TimeoutError` raised (the outcome is unknown) |
| `reconcile(call)` | `tool.no_reconcile` for a tool naming none (every built-in); else the named read tool on the same input, answering `{outcome, result}`; anything invalid is `unknown` |
| `OAF_ROUTE_<NAME>` | the route name upper-cased, every character outside `A-Z 0-9` as `_` |
| `masking.install(*secrets)`, `remember`, `attach` | one kernel `MaskingFilter` on every handler; tokens kept 48 h, minted values 2 h |
| `Ledger(client)` | `begin`, `complete`, `complete_unknown`, `complete_reconciled` over `beginOperation` / `completeOperation`; the key is M9's |

### The built-in package (P3-1c, oaf-box#3)

`src/oaf_box/builtin/` holds the package's manifest (`oaf-extension.json`) and its code, one module
per family, standard library only, packed as the wheel `oaf_builtin` (`build.py`). The package goes
through the library like any other: verified and installed into a fresh venv at every box start.

| Thing | Shape |
|---|---|
| Tools | `http.get` (read), `http.request` (write_act, never retried); `web.fetch`, `rss.read` (read); `email.read`, `email.send` → `email.find_sent` (`imap_smtp`); `gmail.search`, `gmail.read`, `gmail.send` → `gmail.find_sent`; `calendar.list_events`, `calendar.create_event` → `calendar.get_event`; `github.get_issue`, `github.list_issues`, `github.create_issue` / `github.comment` → `github.find_by_marker`; `files.save_artifact`, `files.read_text`, `memory.read` and `memory.save` (read, run in the box agent's process). `web.fetch` reads at most 2 MiB and returns at most 200,000 characters of page text; a page cut at either ends its text with a note, after those characters, naming how much of how much it returns (`oaf/builtin` 0.1.3, OpenAgenticFramework#758). The six slice tools (`files.*`, `git.open_pull_request`, the two review tools) stay in the static catalogue under their registered schema versions |
| Routes | a connection tool uses its one connection route (or the one named `.<template>`: `gmail_api`, `calendar_api`, `github_api`, `http`); `web.fetch`, `rss.read` and `http.*` use credential-free routes named `free.<host>`, which the library gives them by name (`FREE_ROUTE_TOOLS`), `http.*` also an HTTP connection's route (`<connection_id>.http`) and no other. A route is chosen by its full name, read from its base URL (`/c/<route>`): the `OAF_ROUTE_*` encoding collides, and the library hands out neither of two routes that share a variable |
| Email (`imap_smtp`) | injection only (P3S-4, C79): the library gives an email tool no broker route and no broker token, only `OAF_INJECTED_FILE`, the path of the one `/run/oaf/injected.<connection_id>.json` its `injected` binding names (a well-formed id, an injection-only kind); a tool of any other kind never gets one. The file's `fields`: `username`, `password`, `imap_host`, `smtp_host`, optional `imap_port` (993), `smtp_port` (465), `sent_mailbox` (`Sent`), `from_address`. Implicit TLS on both, verified against the system store; a refused login is `connection.needs_attention` with fixed text. `email.send` puts the key's digest in `Message-ID` and `X-OAF-Idempotency-Key` and appends a copy to the sent mailbox; `email.find_sent` answers `done` when a copy there carries both, else `unknown`, never `not_done` |
| `files.save_artifact` | runs **in the box agent's process** (`BoxToolRunner(artifacts=, workspace=)`, the agent's `BoxClient.save_file`), because the upload needs the run's credential, which no child gets; a regular file of the workspace under `files.read`'s confinement, at most 16 MiB, or from schema version 2 (`oaf/builtin` 0.1.2, OpenAgenticFramework#740) the text given as `content` in place of `path`: exactly one of the two, `name` required, a text `content_type` only (`text/*`, `application/json`, `application/xml`, `application/yaml`, `application/x-ndjson`, `+json`/`+xml`; `text/plain` when left out), at most 1 MiB of UTF-8, so an agent with no checkout can still produce a file; the platform's refusal is a result, a stop answer is raised; the wheel's entry point refuses if ever started |
| `memory.read`, `memory.save` | text kept under a key between the runs of one workflow or one agent (`oaf/builtin` 0.1.6, oaf-box#22). They run in the box agent's process, as `files.save_artifact` does (`BoxToolRunner(memory=)`, the agent's `BoxClient.read_memory` / `save_memory`): the platform takes the workflow or agent from the run, so a call names only a key. What `memory.read` answers is always untrusted, since it is usually text of a page or a mail that an earlier run kept. Both are `read`: they change nothing outside the platform, and saving the same text twice leaves the same memory |
| `files.read_text` | the text of one of the run's files, such as a PDF someone gave the run (`oaf/builtin` 0.1.10, oaf-box#16). It runs in the box agent's process, as `files.save_artifact` does (`BoxToolRunner(files=)`, the agent's `BoxClient.read_file`), because the download needs the run's credential; the bytes are parsed there, in the box, by the knowledge parser (`oaf_box.ingestion.parsers`). A call names only the file's id (the `$file` of a file in the input), so the format is read from the content: PDF, Word, spreadsheet, else text. At most 32 MiB and, for a PDF, 500 pages (`tool.file_too_large`); the text is cut at 200,000 characters with `truncated`. `pages_without_text` names, by page number, the PDF pages that gave no text, and a PDF with none at all is an answer naming every page, not a failure, so an agent can say a document was only partly read. The answer is always untrusted |
| `serpapi.search`, `yt2txt.transcribe`, `yt2txt.get_transcript` | read, each on its own connection kind and route template (`serpapi`, `yt2txt`; `oaf/builtin` 0.1.7). A search answers one page of web or news results as title, link, text, source and date. `yt2txt.transcribe` waits at most 45 s, then answers `processing` and a job id for `yt2txt.get_transcript`; a video among the account's newest 100 is read again, not started twice; a text over 100,000 characters comes in parts by `next_offset` |
| Reconcile | a reconcile tool takes the acting tool's own input and the key and answers `{outcome, result}`; Email as Gmail; Gmail by the key's digest in `Message-ID` and `X-OAF-Idempotency-Key` (`done` or `unknown`, never `not_done`: a search is no proof of absence), Calendar by an event id derived from the key, GitHub by a `<!-- oaf-key:<digest> -->` marker that no input may contain (`done` or `unknown`, never `not_done`: a marker can be edited out) |
| Signing | `python -m oaf_box.builtin.build release` in `.github/workflows/release.yml`: a fresh `oaf` publisher key per release (`oaf-<version>-<arch>`), certified by the platform root (secret `OAF_PLATFORM_ROOT_KEY`, release workflow only), signs the identity; `release` takes `--root-fingerprint` and refuses (exit 3, nothing written) when the secret is not that root, and refuses (exit 2) when it is unset or not an Ed25519 key; it takes **no version**: each package is signed at its own manifest's version, and `release` refuses (exit 4, nothing written) unless `released.json` records that version for exactly this content (oaf-box#110); `version --package <name>` prints that version under the same check, and the workflow names each package's artifact `oaf-builtin-<its version>` / `oaf-assistant-<its version>` with it; `fingerprint` prints the root's public fingerprint, the value of variable `OAF_PLATFORM_ROOT_FINGERPRINT`; `verify` checks a mount against a root fingerprint. No default key or fingerprint anywhere |
| CI image | the `box` job of `.github/workflows/image.yml` builds `images/box/Dockerfile` on every pull request and push to main with a throwaway root made in the signing step (never a file, output or log line), runs the release smoke test, and plants three refusals (no fingerprint, another root, a package changed after signing) that must fail the build at its verify step; the image has a local tag only and is never pushed, and only `release.yml` names the root secret. The same job builds `images/workflow/Dockerfile` from the same package and runs `tests/image` against it; on a **push to main** it then pushes that image by digest as `ghcr.io/openagenticframework/oaf-workflow-ci` (oaf-box#34), which is a different package from the release's workflow image and is for oaf-runner's real-container tests only |
| Published images | `release.yml` alone pushes the box image (`ghcr.io/openagenticframework/oaf-box`) and the workflow image (`ghcr.io/openagenticframework/oaf-workflow`, oaf-box#35), both built from the one signed package, smoke-tested (starts under the root, refuses another with exit 70) and, for the workflow image, put through `tests/image` before the push; each digest goes to the log, the job summary and the artifact `oaf-box-image-digests-<version>`. Neither is built on a push to main: an image built there can carry only a throwaway root, which no installation pins. What a push to main **does** publish is `oaf-workflow-ci`, a separate package carrying exactly that throwaway root, so oaf-runner's real-container tests have an image to pull (oaf-box#34); its digest is in the `box` job's summary and the artifact `oaf-workflow-ci-digest-<sha>`. Nothing may deploy it: no installation pins a root that existed for the length of one job |
| Image | `images/box/Dockerfile` copies the signed mount to `/opt/oaf/builtin/<64 hex>/` and refuses to build unless it verifies against `PLATFORM_ROOT_FINGERPRINT`; its entry point `oaf-box-entry` verifies again at every start, refuses to start (exit 70) if that fails, then execs the command, the box agent `oaf-box-diagnostic` by default |
| Versions | each package's version is its own manifest's `version` (`oaf-extension.json`), semantic versioning (`1.2.3-rc.1`); the wheel takes its PEP 440 spelling (`1.2.3rc1`); a pre-release other than alpha, beta or rc is refused at build. `oaf/builtin` and `oaf/assistant` move independently, and `released.json` (`released.py`, OpenAgenticFramework#607) records the content each version names, append-only. **The release tag is not a package version** (oaf-box#110): it names the release, the box and workflow images (`<image>:<tag version>`, pushed by digest) and the artifact `oaf-box-image-digests-<tag version>`, and nothing in `release.yml` can stamp it onto a package. Before #110 the tag was passed to both packages as `--version`, so `v0.1.0` (cut from `8e07132`) shipped `oaf/assistant 0.1.0` carrying the content `released.json` records as `0.2.0`. That release is **superseded, not recorded**: `0.1.0` keeps naming its recorded content, and since `released.check` refuses any version not newer than the newest recorded, no build can produce `oaf/assistant 0.1.0` again; an installation that took `v0.1.0` stores the next release's higher version beside it and pins the newest |

### The assistant's platform tools (P3-8a, oaf-box#6)

`oaf_box.assistant_tools` is the package `oaf/assistant`: the 17 model-facing phase 3 tools of M15
section 3 and, from phase 4 (P4-8b, oaf-engines#5, ruling option A), its 12 workflow tools in
`workflows.py` (`assistant.record_change` is not offered: the changing tools call it). It is packed and
signed by `oaf_box.builtin.build` (`release --package assistant`, key id `oaf-assistant-<version>-<arch>`).

| Thing | Shape |
|---|---|
| `_api.STEPS` / `OPERATIONS` | each tool and `<tool>.<step>` -> the one operation it wraps (equal to the kernel's `ASSISTANT_TOOLS`), with its method and path; a tool can call only its own steps, plus its family's draft re-read (`agents.get`, `workflows.get`) and the change record for an agent or workflow tool |
| `assistant_tool_runner(client, conversation_id=, pins=)` | how an assistant run's box builds its library (M15 section 3, *The `oaf/assistant` package*, amended 2026-11-20): the mount of the run's own `oaf/assistant` pin at `/oaf/packages/<64 hex>/`, verified against the run's mounted trust root (`/oaf/trust/`), signed by publisher `oaf`, with the pin's identity digest and version. A spec with no `oaf/assistant` pin gets no tools from anywhere. `OAF_ASSISTANT_DIR`, only when set, is a development fallback that moves where the pinned copy's `<64 hex>` directory is looked for; there is no default and no image sets it. Every installed tool module checked byte for byte against the verified wheel (`CodeMismatch` otherwise); any failure refuses to start. The built-ins' directory and `verify_mount`'s default accept `oaf/builtin` only |
| `AssistantToolExecutor(api, conversation_id=, descriptors=, emit=)` | runs the tools **in the box agent's process** with `BoxClient.call` (the run token is never handed to a child); descriptors come from the verified mount (`verified_descriptors`); input and output checked with `oaf_box.schemas`; one `run.tool_call.started`/`.completed` pair per public call, named for its step (the change record is not shown); `BoxToolRunner(assistant=...)` dispatches to it |
| Changing tools | `agents.update_draft`, `agents.add_tool`, `agents.remove_tool`: re-read (`getAgent`), write with `If-Match`, re-read and retry once on `agent.stale_draft`, then `recordAssistantChange` with the call's `X-Request-ID`; `agents.create` records too. `update_draft` takes only `name`, `prompt`, `guidelines`, `examples`, `model`, `engine`, `engine_settings`, `memory`, `max_run_time`, `input_schema`, `output_schema`, `allowed_hosts` (oaf-box#60: the hosts are approved by a person on the test-run and publish cards, and M6 refuses a host a published version lacks and audits each one added) and `connections` (`agents.update_draft@2`, OpenAgenticFramework#754: distinct `conn_` ids; whether the person may use each and a restricted one is assigned are M5's checks at test and publish). `connections.list@2` drops the run credential's `may_assign` and gives a restricted connection a `who_may_use` text naming where a person assigns it; `connections.list@3` (oaf/assistant 0.10.0, oaf-box#122) answers only the fields it names, at every level (the page's `items` and `next_cursor`, each connection with its `settings` and `limits`, each connection kind), gives every field an explicit type (with M05's enums and the `conn_` id pattern) and drops a value that does not satisfy it, refuses a body whose `items` is not a list of objects with `tool.output_invalid`, and declares those same fragments as its output schema (`connections.OUTPUT_SCHEMA`, `additionalProperties: false`, no untyped leaf); a `connection.not_assigned` refusal is said by connection id with the same place, never by its name; no tool sets `tools` freely, `approval_off` or `safe_after_untrusted` |
| Request tools | `agents.request_publish`, `agents.request_test_run`: an `assistant_change` pending action confirming the operation, agent and revision; called again with its id, the confirmed call is made only for an approved, unused action of exactly that call, with `approved_action_id` (publish with `If-Match` = the approved revision, never retried). A test run's approval binds its `input`: its digest is the action description's `Request digest: sha256:<hex>` line, and a confirmed call with another input is refused. `agents.request_test_run@3` (oaf/assistant 0.21.2) takes no `thread_key`: M9 refuses one on an assistant's test run, which opens no thread. A confirming call with no `input` runs the input the card shows, read back from its `Input:` line only when their digest is the card's (a shortened line is refused). Until that call no run exists, which the `approved` and `waiting_for_approval` answers say; its `done` carries the `run_id` and names it in the `note`. `runs.get@4` takes `workflow_id`, and `wait_s` with `agent_id` or `workflow_id` instead of `run_id` waits for that draft's latest test run, or is refused with how to start one (oaf/assistant 0.14.0). A record with no answer is `status: unknown`, never a failure. A confirmed test run's `done` means the run started: its `note` says to read the result with `runs.get` before saying anything about it or asking to publish, and to put on a publish card only what that result showed (OpenAgenticFramework#750, oaf/assistant 0.7.0). The publish tools (schema version 2, oaf/assistant 0.9.0) enforce that order themselves: each reads the draft's latest test run (`listRuns` for the agent or workflow, newest first; a row with `test` true and no parent, up to 5 pages of 200) before it creates a card and again before the confirmed publish, and answers `test_not_passed` with `test_run` `{run_id, status, ended_at?}` and what to do, creating no card and using no approval, while that run has not ended or when it ended other than `succeeded`; a workflow with no test run is refused, and so is an agent with none (oaf/assistant 0.21.4, OpenAgenticFramework#68), except in a `build_workflow` or `change_workflow` conversation, where the agent is a step that must be published before the workflow's own test can run it (the mode is the run input's, which the platform writes); 5 pages with no draft test and more runs after them is refused as not read, never taken as none. A confirmed workflow publish refused with `workflow.quick_agent_invalid` (oaf/assistant 0.11.0, OpenAgenticFramework#769) is said by the step, the setting and the rule its details name (`node_id`, `setting`, `reason`; for `unsupported` every refused name and what the engine takes), from names only, with what the rule means and how to fix the step (replace it, test again, ask once more; for `unsupported`, remove only the refused settings and keep the engine's own; for `not_allowed`, replace it with an `agent.published` step of a published agent); `engine_not_found` says not to ask again; for `unsupported`, `unsupported` and `supported` are read whole as lists of names or not at all, and lists it cannot read are said as "the platform's refusal details could not be read" with the code, never filled in; a step, setting or rule it cannot say keeps the code-only text. They take no `reason`: the card's description is the revision and `Latest test run: <run_id>, <status>, ended <ended_at>.` (or `none.`), every value read from the platform. `workflows.request_publish@3` (oaf/assistant 0.12.0, OpenAgenticFramework#788), for a draft with an unattended trigger (`trigger.schedule`, `.watcher`, `.webhook`, `.email`), reads each `agent.published` step's agent and each agent it uses (`agents.get`, `child_agents`), each `logic.subworkflow` step's workflow (`workflows.get`, its steps read the same way), and each step tool's effect (`tools.describe`, the effect only) before a card, up to 4 levels deep: a call that is not `read` and lacks either `approval_off` or `safe_after_untrusted` (a triggered run is untrusted, so both are needed), an agent with `unpublished_changes`, an `output.message` step, a called workflow that is not published or has unpublished changes (the step runs its published version), an agent, tool effect or sub-workflow that cannot be read, or a chain deeper than 4, waits on every run; so does an agent whose `tools` or `child_agents` cannot be read, a tool whose effect cannot be read whatever its settings (M9 fails closed on it), and every `output.message` step whatever its tool. Each agent is read once per check and reported for every step that calls it; only a step's own agent's result is reused, never one computed below another agent. Then it answers `runs_will_wait` with `waits` (`step`, `tool`, `agent_id`, `fix`) and creates no card, even where the card would be approved at creation, until called with `runs_wait_accepted` equal to that answer's `accept_with` (a sha256 fingerprint of the workflow, its revision and the waits; anything else, or a changed draft, is asked again) after the person answered; that card's description then lists every waiting step. The fix for an agent's tool is a person's (on its AI & Tools tab, "Ask before running" off, "Safe after untrusted input" on, publish the agent); for a `tool.call` or `output.webhook` step it is the two settings on the step. `connections.request_setup`: a `form` action with `x-oaf-connection-kind` |
| Workflow tools (phase 4) | `workflows.create`, `.get`, `.lock`, `node_kinds.list`, `recipes.find` (OpenAgenticFramework#743: `listRecipes` with `q` and `limit`, answered unchanged, never marked untrusted; `q` takes any length and the tool cuts it at a word to the API's 200 characters, so a long request is never bounced back to the person, OpenAgenticFramework#56); the five editing tools (`add_node`, `remove_node`, `connect_nodes`, `disconnect`, `set_mapping`) re-read (`getWorkflow`), send the **whole changed graph** to `updateWorkflowDraft` with `If-Match`, retry once on `workflow.stale_draft`, then record; `add_node` and `set_mapping` refuse a `tool.call` step that reaches a site by its address (`rss.read`, `web.fetch`, or an `http.*` tool given a `url`), which would fail in every run (oaf-box#38), and an `output.webhook` step given a `url` (oaf-api#17; `workflows.set_mapping` drops the `url` of an old one when it writes its `connection_id` or `path`); `workflows.check_expression` always calls `checkExpression` and calls `previewExpression` only for a clean expression and an item named by reference (a sample, or a run's node), never with item data; `workflows.request_test_run` and `.request_publish` go through an `assistant_change` exactly as the agent ones (the test run's input bound by its digest line); `workflows.request_triggers` (OpenAgenticFramework#657) starts or stops a published workflow's triggers on a card bound to the published version (`request_digest`) and to one direction (its `operation_id`), and makes the call only with the version live now |
| Why a run failed | `runs.get` and `runs.events` add `why_failed` and a `note` for the two failures about an agent's output schema (oaf-box#17): `agent_output_schema_invalid` (the engine's `request.validation field=schema`: the schema was refused, no answer was produced, and `at_in_output_schema` is a place inside it) and `answer_did_not_match_output_schema` (`engine.output_invalid`). Any other failure keeps its own code and message |
| Untrusted | `tools.find`, `tools.describe`, `runs.get`, `runs.events`, `connections.list`, `workflows.check_expression` (a previewed item): results and lines `untrusted`, and `run.input.marked_untrusted` (`source: tool_result`) |

### Consumes

| From | Operations | Notes |
|---|---|---|
| M09 (`oaf-orchestrator`, via the API relay) | `getRun`, `listRunEvents`, `appendRunEvents`, `listRunInputs`, `beginOperation`, `completeOperation`, `getOperation`, `createPendingAction`, `getPendingAction`, `startRun` (with `parent_run_id`); phase 4: `getStepWork`, `reportStepResult` | every box call carries `fencing`; a stale one is `run_operation.stale_fencing` |
| M18 (`oaf-api`) | `createFile`, `uploadFileContent`, short-lived download links | files and artifacts only through the API (ADR 0006) |
| M10 (`oaf-runner`) | broker routes `/c/<route>/` (route base URLs as `OAF_ROUTE_<NAME>`), the API relay, the read-only trust root `/oaf/trust/`, package mounts `/oaf/packages/<identity>/` | P3-2e builds the mounts and `credential_free` routes |
| M05 (kernel) | `ToolRunner`, `ToolCall`, `ToolResult`, `verify_package`, `ExtensionManifest` | `oaf_kernel.packages` is the one verifier |
| M06 (`oaf-api`) | `writeKnowledgeChunks`, `completeKnowledgeSet` | ingestion only |
| M04 (kernel adapters, P1-23) | `embed` through the provider broker route | ingestion only |
| M03 (`oaf-api`) | `mintRunCredential` | a fresh minted token when a tool needs one (≤ 1 h) |
| M15 (kernel, `oaf-api`) | `ASSISTANT_TOOLS`; the public operations the tools wrap | under the run's on-behalf-of credential (R12, R20) |
| Kernel | contract types, fakes (`FakeOrchestrator`, `FakeTools`, `FakeBroker`), the M05 in-box suite, `MaskingFilter` | pinned by tag |

## 5. Data and security rules

`oaf-box` owns **no tables and no schema**. It holds run data only for the life of the box, on a scratch
disk; anything kept is saved as an artifact through M18.

1. **Two tokens, nothing else.** The run token and fencing live in a tmpfs file (`/run/oaf/run_token`,
   mode `0400`), never in an environment variable. The broker token comes from `OAF_BROKER_TOKEN` (the
   provider-key setting, ADR 0019 rule 2). No tenant secret, provider key or connection secret is ever
   in the box, except a connection a tenant admin marked "enters the box", which M10 injects at start and
   which is refused on remote runners (ADR 0017).
2. **Never log, return, store or print a token or a secret.** `masking.install()` runs before any other
   code; every log line passes the kernel masking filter (ADR 0016 point 9).
3. **Reach only the relay and the broker.** Extension code reaches the outside only through its `/c/`
   route base URLs; there is no DNS, no `CONNECT`, no absolute-form request (ADR 0002 rule 11). A URL
   knowledge source is fetched only through its `credential_free` route (phase 3 Gaps 22).
4. **Signature at every box start.** `prepare_box` recomputes the identity digest and verifies a signature
   against the runner-supplied trust root before any package code runs; install is offline (`uv`, no
   index); a manifest that disagrees with the code fails the start (ADR 0002 rules 5–6).
5. **Listen on nothing.** No port, loopback included, in the executor, a built-in tool or the agent
   (ADR 0004 point 3). `oaf_box.broker_proxy.BrokerProxy` is library code that only the engine harness
   (oaf-engines) starts, in its own process. Nothing in this package starts one, and the executor
   gives its children `DirectAccess` (rule 11).
6. **The code container is hostile.** It has no tokens and, on Docker, no network. The executor treats
   every message from it and every file on the shared volume as untrusted: allowlisted messages only;
   files opened with `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)`, regular, one link, size-capped
   (ADR 0004 point 4).
7. **Non-root, fixed users.** UID 10001 (agent, executor, diagnostic), UID 10002 (code runner);
   read-only root; no capabilities; `no_new_privs`; default seccomp.
8. **Mark untrusted input.** `ToolResult.untrusted = True` for any tool with a connection or hosts; the
   executor and ingestion report `run.input.marked_untrusted` the first time outside content is read
   (M07 rule 7, C65). M9 also marks on its own; the box never relies on that.
9. **The ledger is M9's.** The idempotency key is derived by M9 from `(run, step, item)`; the box sends
   only `args_digest`. An unknown outcome is never retried blindly.
10. **The platform signing key lives only in the release workflow** (P3-1c); never in a file, image or
    log.
11. **No child holds the broker token where the agent's shell can read it** (oaf-engines#133). Every
    child that reaches the broker (a package tool with routes, a networked git command) runs inside a
    lease of the runner's `broker_access` (`oaf_box.broker_access`). Both runners refuse a broker
    token without one. In an engine box the lease comes from the harness's `BrokerProxy`. The child
    gets a token of its own and the proxy's loopback URL for each of its routes. The proxy accepts that
    token only for those routes and only until the call ends, forwards only to the broker origin it
    was built for, and swaps in the broker token. A push goes to the spec's `github_git` route and
    repository, never to the checkout's `origin`, which is refused when it says otherwise. The
    workflow executor uses `DirectAccess` (the token itself): it listens on nothing (rule 5), and no
    agent shell shares its PID namespace (ADR 0004). Left over: while a call runs, its lease token is
    readable in the child's environment, so the shell can reach that call's routes through the proxy
    until the call ends.

## 6. Non-functional requirements

| Item | Value | Source |
|---|---|---|
| Events per `appendRunEvents` call | ≤ 50 | phase 2 Task 1b |
| Event delivery while the API is down | retry with back-off up to 60 s, in order, once each | phase 2 Task 1b |
| Event payload | ≤ 64 KiB (`run.event_too_large`) | decisions (c); P2-3 |
| SIGTERM flush | within 5 s | phase 2 Task 1b |
| Diagnostic script | ≤ 50 actions; `sleep` ≤ 300 s | phase 2 Gaps G3 |
| Box defaults (CPU / memory / disk / run time) | 1 / 1,024 MB / 2,048 MB / 3,600 s; installation maximums 4 / 8,192 MB / 20,480 MB / 7 days | decisions (c); P2-2, P2-3 |
| Box start with packages | measured with 1, 3 and 5 packages, cold and cached; recorded in the P3-1b PR | ADR 0002 *What this does not settle* |
| Knowledge chunks | ~500 tokens, 50 overlap, on heading and paragraph bounds | phase 3 Task 4b |
| Code node timeout | default 30 s, installation maximum 300 s | phase 4 Gaps G9 |
| Code node limits | `RLIMIT_AS` 512 MiB, `RLIMIT_CPU` = timeout, `RLIMIT_FSIZE` 100 MiB, PIDs 128, `write_file` ≤ 100 MiB | ADR 0004 point 5; phase 4 Gaps G9 |
| Code node output | > 10 MB must be a file reference | ADR 0004 point 5; design 6.8 |
| By-reference threshold | default 10 MB, maximum 100 MB | decisions (c); P4-4 |
| Per-item subprocess start | p50 and p99 over 1,000 items recorded; p99 > 200 ms is a phase 4 finding | phase 4 Task 4c |
| Minted credential | ≤ 1 h, revoked at run end | design 6.3; M10 |
| Broker (context, owned by `oaf-runner`) | p95 ≤ 10 ms added on a cache hit, ≤ 40 ms on a miss | ADR 0019 rule 7 |
| Runtime licences | parsers and image packages on the allowlist (MIT, BSD, Apache-2.0 or similar); `scripts/licences.py` | phase 3 Task 4b |

## 7. Decisions that bind this repository

| Id | One line |
|---|---|
| [ADR 0002](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0002-extension-package-format.md) | Signed extension packages; identity is a content digest; verified and installed offline at every box start; built-ins in the same format; network only through `/c/` routes |
| [ADR 0004](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0004-code-node-language.md) | Code nodes: Python 3.12 in a second, token-less container; the code runner owns the socket; the executor listens on nothing |
| [ADR 0005](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0005-knowledge-retrieval.md) | Knowledge retrieval; ingestion parses in a box |
| [ADR 0006](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0006-object-storage.md) | Boxes reach files only through the API |
| [ADR 0013](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0013-durable-execution.md) | Effects once only through M9's operation ledger; fencing reaches the box (gate c) |
| [ADR 0016](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0016-vault-scheme.md) | Masking filter on every log handler (point 9) |
| [ADR 0017](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0017-remote-runner-protocol.md) | Remote runners get brokered and minted credentials only, never injected ones |
| [ADR 0018](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0018-bundle-manifest-and-signing.md) | One verifier for bundles and extensions; safe extraction rules |
| [ADR 0019](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0019-credential-broker.md) | Broker-only token; one network per run; the box holds no provider key |
| [ADR 0021](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/adr/0021-release-manifest-and-cross-repo-ci.md) | Images pinned by digest in `release.yaml`; nightly `kernel-contract.yml` until the Apps exist |
| R1, R3 | The broker token is issued by M1; M10 owns the route table |
| R11 | Box calls to M9 go to `oaf-orchestrator` through M12's gateway |
| R12, R14, R20 | The assistant's run is on-behalf-of one user; a confirmed action is performed by the run with `approved_action_id` |
| R13 | A run token also reaches its own thread's memory and its agent's knowledge search |
| R18 | No platform process fetches a tenant-supplied address except through `proxy_fetch`; the box fetches through broker routes |
| R19 | Undo is derived server-side; the box records only a reference to the forward call (`assistant.record_change`) |
| C65 | Every in-box reader reports `run.input.marked_untrusted` |
| Phase 2 Gaps G3, G4, G43 | Diagnostic task shape; API relay and tmpfs run token; the box agent is M10's, code here |
| Phase 3 Gaps 5, 11, 17, 22 | Built-ins signed by a platform root pinned by default; `imap_smtp` injection-only; which knowledge is untrusted; URL knowledge through a `credential_free` route |
| Phase 4 Gaps G1, G9, G18, G23 | Which nodes are box steps; code-node limits and packages; `data.set` / `data.map` separate; `output.webhook` / `output.message` through tools |
| Phase 6 Gaps G1, G5 | Git credentials minted and delivered brokered (the box holds none); never force-push |

Rulings: [docs/architecture/rulings.md](https://github.com/OpenAgenticFramework/OpenAgenticFramework/blob/main/docs/architecture/rulings.md). Phase gaps: the
*Gaps and open questions* section at the end of each phase plan.

## 8. Open questions touching this repository

1. **Where the assistant's tools live. Ruled (oaf-engines#5, option A):** the workflow tools live
   here, in `src/oaf_box/assistant_tools/workflows.py`, inside the signed `oaf/assistant` package and
   run by the same executor, so the byte-for-byte check covers them. `oaf-engines` keeps the engine
   wiring, the three sample workflow descriptions and the exit test.
2. **Which Dockerfile carries the built-ins.** Decided in P3-1c (oaf-box#3): `images/box/Dockerfile`,
   beside `images/diagnostic/`, with no root `Dockerfile`; P3-4b modifies that file.
3. **Two GitHub tool families.** P3-1c ships `github.get_issue`, `github.list_issues`,
   `github.create_issue`, `github.comment`, `github.find_by_marker` (kinds `github_oauth`,
   `github_token`) in `src/oaf_box/builtin/github.py`; P6-1e adds `github.issue.*` and
   `github.pull_request.*` (kind `github_app`) under `src/oaf_box/tools/github/`. Whether both stay is not
   stated.
4. **Workflow file name.** P2-1b creates `.github/workflows/image.yml`; P4-4c modifies `images.yml`.
5. **Phase 5 Gaps 5** (open decision): if the box route is chosen for Git and OCI publishing, P5-7b
   becomes a system run and about one more task lands here.
6. **Fork bomb on Kubernetes** (ADR 0004 point 5; phase 4 Gaps G10, phase 6 Gaps G22): accepted as a run
   failure; measured on Docker in phase 4 and on Kubernetes in phase 6. The executor must report
   *failed: process limit reached in a code node* when it can.
7. **M05 OQ 1, 6** (who installs extensions; removing a version): ruled for phase 3 (operator only; no
   removal). Nothing to build here, but `prepare_box` must keep refusing anything not pinned.
