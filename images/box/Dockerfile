# The box image with the built-in tools: ghcr.io/openagenticframework/oaf-box (P3-1c).
#
# It carries oaf_box (the box agent and the in-box tool library) and the platform's signed tool
# package oaf/builtin, laid out as a package mount under /opt/oaf/builtin/<64 hex>/. The package is
# verified here, at image build, against the platform root fingerprint (ADR 0002 rule 9), and again
# by the library at every box start, which builds a fresh venv from the archive (ADR 0002 rule 5).
#
# The signed package is an input, not something this build makes: the release workflow builds and
# signs it with the platform root (the only holder of that key) into dist/builtin/, then builds this
# image from that directory. No key reaches this build; only the root's public fingerprint does.
#
#   docker build --ssh default -f images/box/Dockerfile \
#     --build-arg PLATFORM_ROOT_FINGERPRINT=sha256:<64 hex> .
#
# The same three rules as images/diagnostic/Dockerfile: no key in a layer (the private kernel is
# read through BuildKit's SSH mount), unprivileged on a read-only root (UID and GID 10001, nothing
# writable by that user), and bases pinned by digest.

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

# Knowledge ingestion runs in this image (`python -m oaf_box.ingestion.task`, oaf-box#5): its
# parsers (pypdf; Word, spreadsheets, CSV and HTML from the standard library) and the embedding
# adapter's SDK must be importable here, or a set would fail only once a run reached it.
RUN /opt/oaf/venv/bin/python -c "import oaf_box.ingestion.task, pypdf, openai"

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
LABEL org.opencontainers.image.title="oaf-box" \
      org.opencontainers.image.description="The OpenAgenticFramework box: the box agent, the tool library and the signed built-in tools" \
      org.opencontainers.image.source="https://github.com/OpenAgenticFramework/oaf-box" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.openagenticframework.platform-root-fingerprint="${PLATFORM_ROOT_FINGERPRINT}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/oaf/venv/bin:$PATH" \
    OAF_BUILTIN_DIR=/opt/oaf/builtin \
    OAF_PLATFORM_ROOT_FINGERPRINT="${PLATFORM_ROOT_FINGERPRINT}"

RUN groupadd --gid 10001 oaf \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin oaf

# Owned by root and not writable by the box user: the box cannot change its own code or the
# package it verifies.
COPY --from=build --chown=root:root /opt/oaf/venv /opt/oaf/venv
COPY --from=build --chown=root:root /opt/oaf/builtin /opt/oaf/builtin

USER 10001:10001
WORKDIR /opt/oaf

# Every start verifies the built-ins against the root the image was built for and refuses to
# start (exit 70) if they do not verify; only then does it exec the command, the box agent by
# default. ``<image> oaf-box-diagnostic --self-test`` prints ``ok`` from the agent itself.
ENTRYPOINT ["oaf-box-entry"]
CMD ["oaf-box-diagnostic"]
