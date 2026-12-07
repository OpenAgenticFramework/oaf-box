---
title: Home
nav_order: 1
---

# oaf-box

`oaf-box` is the code that runs **inside a box** in
[OpenAgenticFramework](https://openagenticframework.github.io/OpenAgenticFramework/). A box is the
short-lived, untrusted container the platform starts for each run, on one of its own machines or on a
remote runner. The code inside it does the run's actual work and reports back: the **box agent**
(talks to the platform for the run), the **step executor** (runs workflow steps), the **in-box tool
library** and the platform's **built-in tools**, knowledge ingestion, the assistant's platform tools and
the code runner for code nodes.

A box holds only two tokens, reaches only the platform's API relay and the credential broker, and
listens on no port.

## Where it sits (design)

```mermaid
flowchart LR
  runner["oaf-runner<br/>starts the box,<br/>broker and API relay"]
  remote["oaf-remote-runner<br/>(remote machines)"]
  subgraph net["one network per run"]
    box["oaf-box<br/>box agent, tools,<br/>step executor"]
    broker["broker and API relay"]
  end
  orch["oaf-orchestrator<br/>M9 runs, ledger"]
  api["oaf-api<br/>files, knowledge, vault"]
  out["outside services"]

  runner -- "starts" --> box
  remote -. "starts (remote runs)" .-> box
  box -- "run token, /v1 through the relay" --> broker
  box -- "broker token, /c/route/" --> broker
  broker --> orch
  broker --> api
  broker -- "secret added by the broker" --> out

  classDef me fill:#4f46e5,stroke:#312e81,color:#ffffff;
  class box me;
```

## Status

The box repository builds the agent runtime and the diagnostic and workflow images. It ships
built-in tools, the assistant tool library and the workflow step executor. The platform release
manifest pins the images by digest.

## Where to go next

- [How it works](how-it-works.md): the parts, the box start and event path, tool calls, the workflow
  box, the security rules.
- [In the platform](platform.md): modules, neighbours and phases.
- [Development](development.md): what is in the repository today.
- [Specification](SPEC.md): the full design slice.
- The platform: [overview](https://openagenticframework.github.io/OpenAgenticFramework/),
  [how the platform works](https://openagenticframework.github.io/OpenAgenticFramework/how-it-works.html),
  [all components](https://openagenticframework.github.io/OpenAgenticFramework/components.html).
