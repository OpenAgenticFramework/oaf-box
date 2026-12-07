# The workflow box image: ghcr.io/openagenticframework/oaf-workflow (P4-4c; ADR 0004).
#
# One image, two containers of a workflow box, started by M10 with different users and commands:
#
#   executor container   --user 10001:10001  oaf-executor     (the step executor and the built-ins;
#                                                              the only one given the run and
#                                                              broker tokens)
#   code container       --user 10002:10002  oaf-coderunner   (runs code nodes; --network none on
#                        --pids-limit 128                      Docker; no token)
#
# Both share one scratch volume at /scratch, where the code runner creates run/code.sock and the
# executor connects to it (the executor listens on nothing). The image starts as neither user's
# root: both are fixed, non-root, on a read-only root, with no capabilities.
#
# It is the box image (images/box/Dockerfile) plus the code runner's user, the curated packages and
# the two entry points, so the built-ins are verified the same way: at build against
# PLATFORM_ROOT_FINGERPRINT, and again at every start by oaf-box-entry.
#
#   docker build --ssh default -f images/workflow/Dockerfile \
#     --build-arg PLATFORM_ROOT_FINGERPRINT=sha256:<64 hex> [--build-arg BUILTIN_DIR=<dir>] .

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=0 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/oaf/venv \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /src

RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client \
 && rm -rf /var/lib/apt/lists/*

# github.com's pinned host keys (OpenAgenticFramework#712), never a key learnt from the network.
COPY .github/github_known_hosts /root/.ssh/known_hosts
RUN chmod 0700 /root/.ssh && printf 'Host github.com\n  StrictHostKeyChecking yes\n' >> /root/.ssh/config

COPY pyproject.toml uv.lock ./
RUN --mount=type=ssh uv sync --frozen --no-dev --no-install-project --no-editable

COPY src ./src
RUN --mount=type=ssh uv sync --frozen --no-dev --no-editable

# The code node's curated packages (P4S-20), by hash, without resolving anything: the list pins
# every dependency, and pydantic and its own are the versions uv.lock already installed.
COPY images/workflow/packages.txt /tmp/packages.txt
RUN uv pip install --python /opt/oaf/venv/bin/python --require-hashes --no-deps \
      -r /tmp/packages.txt \
 && rm /tmp/packages.txt

# The signed package, as the release workflow wrote it: one mount directory per identity.
# BUILTIN_DIR lets a CI run build from its own per-run directory; the release uses the default.
ARG BUILTIN_DIR=dist/builtin
COPY ${BUILTIN_DIR} /opt/oaf/builtin

# Refuse to build an image whose built-ins do not verify against the platform root. An empty
# fingerprint is refused too: there is no default root.
ARG PLATFORM_ROOT_FINGERPRINT
RUN test -n "$PLATFORM_ROOT_FINGERPRINT" \
 && /opt/oaf/venv/bin/python -m oaf_box.builtin.build verify \
      --dir /opt/oaf/builtin --root-fingerprint "$PLATFORM_ROOT_FINGERPRINT"


FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime

ARG PLATFORM_ROOT_FINGERPRINT
LABEL org.opencontainers.image.title="oaf-workflow" \
      org.opencontainers.image.description="The OpenAgenticFramework workflow box: the step executor, the built-in tools and the code runner" \
      org.opencontainers.image.source="https://github.com/OpenAgenticFramework/oaf-box" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.openagenticframework.platform-root-fingerprint="${PLATFORM_ROOT_FINGERPRINT}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/oaf/venv/bin:$PATH" \
    OAF_BUILTIN_DIR=/opt/oaf/builtin \
    OAF_PLATFORM_ROOT_FINGERPRINT="${PLATFORM_ROOT_FINGERPRINT}"

# The two fixed users (P4S-20). The code user is not in the executor's group and the executor is
# not in the code user's: the scratch volume's group (10001) is how the executor reads what the
# code runner leaves there.
RUN groupadd --gid 10001 oaf \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin oaf \
 && groupadd --gid 10002 code \
 && useradd --uid 10002 --gid 10002 --no-create-home --shell /usr/sbin/nologin code \
 && mkdir -p /scratch \
 && chown 10002:10001 /scratch \
 && chmod 0750 /scratch

COPY --from=build --chown=root:root /opt/oaf/venv /opt/oaf/venv
COPY --from=build --chown=root:root /opt/oaf/builtin /opt/oaf/builtin

USER 10001:10001
WORKDIR /opt/oaf

ENTRYPOINT ["oaf-box-entry"]
CMD ["oaf-executor"]
