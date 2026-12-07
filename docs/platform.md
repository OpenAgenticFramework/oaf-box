---
title: In the platform
nav_order: 3
---

# In the platform

> **Design, not built.** The first code is planned for phase 2.

## Modules it implements

`oaf-box` holds code for several modules; each part's contract stays with its module.

| Module | Part in this repository | Phase |
|---|---|---|
| [M10 runner](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M10-runner.html) | The box agent (M10 owns it; the code lives here); the isolation probes for the runner check | 2 |
| [M09 orchestrator](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M09-orchestrator.html) | The diagnostic task's box side (2); the step executor and code runner (4) | 2, 4 |
| [M05 tools](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M05-tools.html) | The in-box tool library, built-in tools, `oaf-ext`, the MCP client tool (3); GitHub App tools (6) | 3, 6 |
| [M06 agents](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M06-agents.html) | Knowledge ingestion, as a system run in a box | 3 |
| [M15 meta-assistant](https://openagenticframework.github.io/OpenAgenticFramework/architecture/contracts/M15-meta-assistant.html) | The assistant's platform tools | 3 |

It does not implement an engine ([oaf-engines](https://openagenticframework.github.io/oaf-engines/)),
the broker or the box backends ([oaf-runner](https://openagenticframework.github.io/oaf-runner/)), or
the run engine and ledger ([oaf-orchestrator](https://openagenticframework.github.io/oaf-orchestrator/)).

## Who it talks to

| Direction | Component | Through |
|---|---|---|
| Started by | [oaf-runner](https://openagenticframework.github.io/oaf-runner/), or [oaf-remote-runner](https://openagenticframework.github.io/oaf-remote-runner/) on a remote machine | A fresh container per run, with the tokens mounted and the broker and relay addresses set |
| Calls | [oaf-orchestrator](https://openagenticframework.github.io/oaf-orchestrator/) (M9) | HTTP to the public API through the runner's API relay, with the run token and fencing: run events, the operation ledger, step work |
| Calls | [oaf-api](https://openagenticframework.github.io/oaf-api/) | HTTP through the relay: files (M18), knowledge chunks (M06), minted credentials (M03) |
| Calls | outside services | HTTP to broker routes `/c/<route>/` with the broker token; the broker adds the secret |
| Uses | [oaf-kernel](https://openagenticframework.github.io/oaf-kernel/) | Library import, pinned by tag: contract types, fakes, the package verifier, the masking filter |
| Used by | [oaf-engines](https://openagenticframework.github.io/oaf-engines/) | Library and built-in package, built into the engine images |

```mermaid
flowchart LR
  runner["oaf-runner / oaf-remote-runner"] -- "starts" --> box["oaf-box"]
  box -- "relay /v1" --> orch["oaf-orchestrator"]
  box -- "relay /v1" --> api["oaf-api"]
  box -- "broker /c/route/" --> out["outside services"]
  kernel["oaf-kernel"] -. "library" .-> box
  box -. "library" .-> engines["oaf-engines"]
  classDef me fill:#4f46e5,stroke:#312e81,color:#ffffff;
  class box me;
```

## Place in the roadmap

| Phase | Work here |
|---|---|
| 1 Foundation | None |
| 2 Run engine | Box agent and diagnostic image (on the critical path for the diagnostic task and compose) |
| 3 Agents | Tool library first; then built-in tools and `oaf-ext`, MCP client tool, knowledge ingestion, assistant tools |
| 4 Workflows | Step executor, then the code runner and the workflow image |
| 5 Outside doors | None (phase 5 runs the existing box images) |
| 6 Software factory | GitHub App tools |

See the [platform roadmap](https://openagenticframework.github.io/OpenAgenticFramework/) and the
[component list](https://openagenticframework.github.io/OpenAgenticFramework/components.html).
