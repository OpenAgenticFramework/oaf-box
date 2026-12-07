# The diagnostic box image: ghcr.io/openagenticframework/oaf-box-diagnostic (P2-1b).
#
# One diagnostic run lives in a container from this image (M09 *The diagnostic task*): the box
# agent reads /run/oaf, runs the run's script through the API relay and the broker, and exits. It
# carries oaf_box and its runtime dependencies and nothing else: no build toolchain, no git, no ssh
# client and no credential.
#
# Three rules this file keeps (repo rules "Never" and 11):
#
#  1. **No key in a layer, a file or a log.** oaf-kernel is private, so the install reads its
#     deploy key through BuildKit's SSH mount: the key exists for the length of one RUN and is
#     never written to the filesystem. Build with ``docker build --ssh default``.
#  2. **The box runs unprivileged on a read-only root**: UID and GID 10001, nothing in the image
#     writable by that user, and no bytecode written at run time. The runner mounts the only
#     writable paths as tmpfs (/run/oaf, /tmp).
#  3. **The image checks itself**: ``docker run --rm --read-only <image> --self-test`` prints
#     ``ok`` when the package imports, every script kind parses, and the process is not root, holds
#     no capability and cannot write ``/``.
#
# Both bases are pinned by digest (the multi-platform index), the same digests oaf-engines' box
# image uses: a tag moves, the builds run on a shared self-hosted runner with a warm cache, and the
# digest this build produces is what the glue release pins. Bump them deliberately.

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=0 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/oaf/venv \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /src

# git and ssh fetch the private kernel during the build only; neither reaches the runtime stage.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client \
 && rm -rf /var/lib/apt/lists/*

# github's host key is the one thing the install needs from outside; the deploy key arrives
# through the SSH mount below and is never part of this or any other layer.
# github.com's pinned host keys (OpenAgenticFramework#712), never a key learnt from the network.
COPY .github/github_known_hosts /root/.ssh/known_hosts
RUN chmod 0700 /root/.ssh && printf 'Host github.com\n  StrictHostKeyChecking yes\n' >> /root/.ssh/config

# The lock first, so a change to oaf_box's own code does not re-resolve every dependency.
COPY pyproject.toml uv.lock ./
RUN --mount=type=ssh uv sync --frozen --no-dev --no-install-project --no-editable

COPY src ./src
# ``--no-editable``: the default install points at /src, which this stage leaves behind.
RUN --mount=type=ssh uv sync --frozen --no-dev --no-editable


FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime

LABEL org.opencontainers.image.title="oaf-box diagnostic" \
      org.opencontainers.image.description="The OpenAgenticFramework diagnostic box: runs a diagnostic run's script" \
      org.opencontainers.image.source="https://github.com/OpenAgenticFramework/oaf-box" \
      org.opencontainers.image.licenses="Apache-2.0"

# No bytecode and no buffering: the root is read-only at run time, and a box's output is read live.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/oaf/venv/bin:$PATH"

# A fixed UID and GID, so the runner can own /run/oaf's files to the box user by number.
RUN groupadd --gid 10001 oaf \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin oaf

# Owned by root and not writable by the box user: the box cannot change its own code.
COPY --from=build --chown=root:root /opt/oaf/venv /opt/oaf/venv

USER 10001:10001
WORKDIR /opt/oaf

ENTRYPOINT ["oaf-box-diagnostic"]
