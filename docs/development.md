---
title: Development
nav_order: 4
---

# Development

## Repository layout

`src/` holds the box runtime and tools. `images/` holds the Dockerfiles. Tests live in `tests/`.

## Local checks

Use Python 3.12 and uv. The lockfile fetches the organisation's own dependencies from GitHub over
https, so no GitHub account or SSH key is needed.

```bash
uv sync --frozen
uv run pytest -q -rs
```

## Releases and tags

There are no tags and no images yet. By design, the box images are pushed to the organisation's
container registry and pinned **by digest** in the platform's release manifest (`release.yaml` in the
glue repository;
[ADR 0021](https://openagenticframework.github.io/OpenAgenticFramework/architecture/adr/0021-release-manifest-and-cross-repo-ci.html)).
The built-in tools are a signed platform package (`oaf/builtin`), signed only by the release
workflow (`.github/workflows/release.yml`) with the platform root. Until maintainers create that
root, no release can be signed: the workflow refuses without it. Every pull request still builds and
checks the box image and the workflow image with a throwaway root made inside the job, so the path
is proven before the first release. The release pushes both images by digest
(`ghcr.io/openagenticframework/oaf-box` and `ghcr.io/openagenticframework/oaf-workflow`); the
digests are in the release run's log, job summary and `oaf-box-image-digests-<version>` artifact.

The release tag is the release's version, not the packages' (oaf-box#110). `oaf/builtin` and
`oaf/assistant` are each signed at their own manifest's version, which must already be in
`src/oaf_box/builtin/released.json` for exactly that content, or the workflow refuses to sign. So
before cutting a release, bump each changed package's version and run
`python -m oaf_box.builtin.released record` in the pull request that changes it (as for any
package change); the tag can then be any new semantic version. The signed packages are the
artifacts `oaf-builtin-<builtin version>` and `oaf-assistant-<assistant version>`.

A push to `main` publishes one image of its own: `ghcr.io/openagenticframework/oaf-workflow-ci`,
the workflow image built and tested under that run's throwaway root (oaf-box#34). It exists so
oaf-runner's real-container tests (`pytest tests/contract/test_workflow_box_real.py -m docker`) can
pull an image in CI, and it is pushed only after `tests/image` has passed against exactly that
image. **Do not deploy it and do not pin it in the release manifest**: its built-ins are signed by
a root that existed for the length of one job, so no installation pins that fingerprint. Its digest
is in the `box` job's summary and in the artifact `oaf-workflow-ci-digest-<sha>`.

Setting up the root (maintainers, once):

1. On an offline or trusted machine, generate an Ed25519 private key in PEM straight into a file
   only you can read, never to the terminal:
   `umask 077; openssl genpkey -algorithm ed25519 -out root.key`. Never commit it.
2. Print its public fingerprint (only the fingerprint is printed):
   `OAF_PLATFORM_ROOT_KEY="$(cat root.key)" uv run python -m oaf_box.builtin.build fingerprint`.
3. In the repository settings, create the environment `release`, store the contents of `root.key`
   as its secret `OAF_PLATFORM_ROOT_KEY`, and store the fingerprint as the variable
   `OAF_PLATFORM_ROOT_FINGERPRINT`. The same fingerprint goes into the glue `release.yaml` as
   `platform_root_fingerprint`.
4. Then delete `root.key` securely, or keep it offline in the maintainers' secure storage if a
   copy outside the repository secret is wanted. It is not needed on any machine that builds.

The release refuses before writing anything when the secret is missing, is not an Ed25519 key, or is
not the root the variable names; the image build refuses a package that does not verify against the
variable.


## Design rules

These hold for every change in this repository. A change that cannot keep one of them is a design question, not a patch.

1. **No secret ever enters a box** beyond the run token and the broker token. No provider key, no
   connection secret (except an admin's "enters the box" connection that M10 injects), no platform key.
2. **The run token lives in a tmpfs file** (`/run/oaf/run_token`, `0400`), never in an environment
   variable, a log or an event. `masking.install()` runs first.
3. **Reach only the API relay and the broker.** Tools call only their `OAF_ROUTE_<NAME>` base URLs; no
   real host name, no DNS, no socket of your own.
4. **Listen on nothing**, loopback included. The code runner owns the Unix socket; the executor connects.
5. **The code container is hostile**: no tokens, allowlisted messages, every shared-volume file opened
   without following symlinks and size-capped.
6. **Approval and the ledger are M9's.** Never decide approval, never pick an idempotency key, never
   retry an unknown outcome; follow `beginOperation`'s answer.
7. **Never evaluate an expression** in the box. Data nodes work on resolved settings only (an import
   guard test enforces it).
8. **Verify the signature at every box start** against the runner-supplied trust root; install offline.
9. **Return tool failures as results**, never raise them; mark outside results `untrusted` and report
   `run.input.marked_untrusted`.
10. **Stop at once on `run_operation.stale_fencing`**: a box of a superseded claim must send nothing more.
11. **Images**: non-root fixed UIDs (10001, 10002), read-only root, no capabilities, pushed by digest.
