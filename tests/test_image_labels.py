# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Every image a workflow here pushes names the commit it was built from.

glue's ``scripts/propose_release.py`` writes release.yaml's ``commit`` from the image's
``org.opencontainers.image.revision`` label and refuses an image without one, so an unlabelled
digest can never be pinned (OpenAgenticFramework#830). oaf-api and oaf-ui set the same three labels
through ``docker/metadata-action``: revision is the commit, source the repository URL, version the
ref name. The release workflow's version is the release's own (``$VERSION``, the images' tag).

Read structurally, per job: the job's ``env:`` names which variables are registry images
(``ghcr.io/...``); every ``docker build`` tagged ``-t "$<such variable>:..."`` must carry the
labels, and every such tagged reference must be asked its revision label before the job's first
``docker push``. The property is over every job that pushes, not over a list of job names.

What it does not see: a build with no ``-t`` of its own (image.yml's ``build()`` helper takes its
tag from the caller, and its callers tag the local ``oaf-box-ci``, which is never pushed).
"""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
REVISION = "org.opencontainers.image.revision"
CHECK = re.compile(
    r"rev=\$\(docker image inspect --format "
    r"""'\{\{ index \.Config\.Labels "org\.opencontainers\.image\.revision" \}\}' """
    r'"(?P<ref>[^"]+)"\)\n'
)
COMPARED = 'test "$rev" = "$GITHUB_SHA"'
TAGGED = re.compile(r'-t "(?P<ref>\$(?P<var>[A-Z_]+):[^"]+)"')


def jobs(text: str) -> dict[str, str]:
    """Job name -> its text, from the top-level ``jobs:`` mapping. Fails on a file without one."""
    body = re.split(r"(?m)^jobs:\n", text)
    assert len(body) == 2, "no top-level jobs: mapping"
    parts = re.split(r"(?m)^  ([a-z][a-z0-9_-]*):\n", body[1])
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def registry_vars(job: str) -> set[str]:
    """The job-level ``env:`` variables whose value is a ghcr.io image."""
    m = re.search(r"(?m)^    env:\n((?:      .*\n)+)", job)
    assert m, "a pushing job declares its images in env:"
    return set(re.findall(r"(?m)^      ([A-Z_]+): ghcr\.io/\S+$", m.group(1)))


def commands(job: str, verb: str) -> list[str]:
    """Each shell command in ``job`` containing ``verb``, continuation lines joined. Comment lines
    are dropped first, so prose that mentions a command is not one."""
    lines = [line for line in job.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n\s*", " ", "\n".join(lines))
    return [line.strip() for line in joined.splitlines() if verb in line]


def pushing_jobs(workflow: str) -> dict[str, str]:
    text = (WORKFLOWS / workflow).read_text("utf-8")
    found = {n: j for n, j in jobs(text).items() if commands(j, "docker push ")}
    assert found, f"{workflow}: no job pushes an image, so this test checks nothing"
    return found


def registry_builds(job: str) -> list[tuple[str, str]]:
    """(tagged reference, build command) for each build tagged with a registry image variable."""
    images = registry_vars(job)
    out = []
    for build in commands(job, "docker build "):
        for tag in TAGGED.finditer(build):
            if tag.group("var") in images:
                out.append((tag.group("ref"), build))
    return out


@pytest.mark.parametrize(
    ("workflow", "version"),
    [("image.yml", "$GITHUB_REF_NAME"), ("release.yml", "$VERSION")],
)
def test_every_registry_build_carries_the_provenance_labels(workflow: str, version: str) -> None:
    for name, job in pushing_jobs(workflow).items():
        builds = registry_builds(job)
        assert builds, f"{workflow} {name}: pushes but builds nothing for the registry"
        for ref, build in builds:
            plain = build.replace('"', "")
            for label in (
                f"--label {REVISION}=$GITHUB_SHA",
                "--label org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY",
                f"--label org.opencontainers.image.version={version}",
            ):
                assert label in plain, f"{workflow} {name} {ref}: {label} missing"


@pytest.mark.parametrize("workflow", ["image.yml", "release.yml"])
def test_every_registry_image_is_asked_its_revision_before_the_push(workflow: str) -> None:
    for name, job in pushing_jobs(workflow).items():
        first_push = re.search(r"(?m)^\s*docker push ", job)
        assert first_push
        checked = set()
        for c in CHECK.finditer(job):
            # Read and then compared with the commit, both before the push.
            compared = job.find(COMPARED, c.end())
            if c.start() < first_push.start() and -1 < compared < first_push.start():
                checked.add(c.group("ref"))
        for ref, _ in registry_builds(job):
            assert ref in checked, (
                f"{workflow} {name}: {ref} is not asked its revision before the push"
            )
