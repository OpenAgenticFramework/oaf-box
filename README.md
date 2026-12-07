# oaf-box

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

What runs inside a box in
[OpenAgenticFramework](https://openagenticframework.github.io/OpenAgenticFramework/). A box is the
short-lived, untrusted container the platform starts for each run. This repository will hold the code
inside it: the box agent that reports the run to the platform, the in-box tool library and built-in
tools, knowledge ingestion, the assistant's platform tools, the workflow step executor and the code
runner. A box holds only two tokens, reaches only the API relay and the credential broker, and listens
on no port.

## Where it fits

```mermaid
flowchart LR
  runner["oaf-runner"] -- "starts" --> box["oaf-box"]
  box -- "API relay" --> orch["oaf-orchestrator / oaf-api"]
  box -- "broker routes" --> out["outside services"]
```

## Status

The box repository builds the agent runtime and the diagnostic and workflow images. It ships
built-in tools, the assistant tool library and the workflow step executor. The platform release
manifest pins the images by digest.

**Testing the platform?** You do not build this repository. Install the whole platform from a
release with the [install guide](https://openagenticframework.github.io/OpenAgenticFramework/operations/install.html), and report problems on the
[main repository](https://github.com/OpenAgenticFramework/OpenAgenticFramework/issues) if you are not sure which component is at fault.

## Quick start

Use the [platform install guide](https://openagenticframework.github.io/OpenAgenticFramework/operations/install.html)
to run this component with the platform. See the [development guide](docs/development.md) for
local checks.

## Documentation

- This component: <https://openagenticframework.github.io/oaf-box/>
- The platform: <https://openagenticframework.github.io/OpenAgenticFramework/>
- The design slice for this repository: [docs/SPEC.md](docs/SPEC.md)

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

Apache License 2.0. Copyright (c) 2026 AInvirion LLC.
